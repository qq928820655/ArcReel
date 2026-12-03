"""MimoAudioBackend — 小米 MiMo 语音合成后端（``POST {host}/v1/chat/completions``）。

MiMo 的 TTS 不走 OpenAI 的 ``/v1/audio/speech``（该路径返回 404），而是复用 chat
completions 协议：合成文本放在 ``assistant`` 消息里，可选的风格描述放在 ``user`` 消息里，
音色通过请求体的 ``audio.voice`` 指定；响应把 base64 编码的 WAV 音频放在
``choices[0].message.audio.data``。schema 依据 MiMo V2.5 官方调用方式
（参考 https://github.com/ppy-web/tts-mimo）。
"""

from __future__ import annotations

import base64
import logging
from pathlib import Path

from lib.backends.artifact_download_guard import artifact_http_client
from lib.backends.audio_backends.base import (
    AudioCapability,
    AudioSynthesisRequest,
    AudioSynthesisResult,
    VoiceOption,
)
from lib.backends.backend_runtime import should_retry_submit, submit_post
from lib.backends.providers import PROVIDER_MIMO
from lib.backends.transport_layer import TransportLayer
from lib.infra.async_thread import run_noninterruptible_sync
from lib.infra.retry import with_retry_async

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "mimo-v2.5-tts"

#: MiMo 预置音色（``audio.voice``）。``mimo_default`` 由部署集群决定实际音色；
#: 其余为具体音色名。label 直接用音色名，不编造性别/语言信息。
_VOICE_CATALOG: tuple[VoiceOption, ...] = tuple(
    VoiceOption(id=voice_id, label=voice_id)
    for voice_id in (
        "mimo_default",
        "冰糖",
        "茉莉",
        "苏打",
        "白桦",
        "Mia",
        "Chloe",
        "Milo",
        "Dean",
    )
)


def _decode_audio(payload: object) -> bytes:
    """取出 ``choices[0].message.audio.data`` 并按 base64 解码为 WAV 字节。"""
    body = payload if isinstance(payload, dict) else {}
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices:
        raise RuntimeError("MiMo 语音合成响应缺少 choices")
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    message = message if isinstance(message, dict) else {}
    audio = message.get("audio")
    audio = audio if isinstance(audio, dict) else {}
    data = audio.get("data")
    if not isinstance(data, str) or not data:
        raise RuntimeError("MiMo 语音合成响应缺少 message.audio.data")
    try:
        return base64.b64decode(data)
    except (ValueError, TypeError) as exc:
        raise RuntimeError("MiMo 语音合成响应的 message.audio.data 不是合法 base64") from exc


class MimoAudioBackend:
    """小米 MiMo 语音合成后端（chat completions 协议）。"""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        base_url: str | None = None,
        provider_name: str = PROVIDER_MIMO,
        http_timeout: float = 120.0,
        transport_layer: TransportLayer | None = None,
    ) -> None:
        self._api_key = (api_key or "").strip()
        # base_url 期望含 /v1；容忍用户填 host 或带 /v1 后缀，端点拼 /chat/completions
        base = (base_url or "").rstrip("/")
        if base and not base.endswith("/v1"):
            base = f"{base}/v1"
        self._base_url = base
        self._model = model or DEFAULT_MODEL
        # 自定义供应商挂接时用真实 provider 记账
        self._provider_name = provider_name
        self._http_timeout = http_timeout
        self._transport_layer = transport_layer

    @property
    def name(self) -> str:
        return self._provider_name

    @property
    def model(self) -> str:
        return self._model

    @property
    def capabilities(self) -> set[AudioCapability]:
        # chat completions 协议没有语速参数，不声明 SPEECH_SPEED。
        return {AudioCapability.TEXT_TO_SPEECH}

    def list_voices(self) -> list[VoiceOption]:
        return list(_VOICE_CATALOG)

    async def synthesize(self, request: AudioSynthesisRequest) -> AudioSynthesisResult:
        # 计费调用与写盘分离：重试只包 API 调用，写盘失败绝不回头重跑会再次计费的合成请求。
        audio = await self._request_speech(request)
        await run_noninterruptible_sync(request.output_path.write_bytes, audio)
        logger.info("MiMo 语音合成完成: %s", request.output_path)
        return AudioSynthesisResult(
            provider=self._provider_name,
            model=self._model,
            text=request.text,
            output_path=request.output_path,
        )

    @with_retry_async(retry_if=should_retry_submit)
    async def _request_speech(self, request: AudioSynthesisRequest) -> bytes:
        # voicedesign / voiceclone 需要额外的音色描述或参考音频，通用 AudioSynthesisRequest
        # 无法表达这些输入；这两个模型走本后端会得到缺字段的坏请求，直接给出明确错误。
        if self._model != DEFAULT_MODEL:
            raise RuntimeError(
                f"MiMo 模型 {self._model} 需要音色描述或参考音频，"
                "通用语音合成请求不支持；请使用预置音色模型 mimo-v2.5-tts。"
            )
        # 合成文本固定放 assistant；风格描述放 user。本项目暂无风格描述输入，只发合成文本。
        payload = {
            "model": self._model,
            "messages": [{"role": "assistant", "content": request.text}],
            "audio": {"format": "wav", "voice": request.voice},
        }
        logger.info(
            "调用 %s 语音合成 API model=%s voice=%s chars=%d",
            self.name,
            self._model,
            request.voice,
            len(request.text),
        )
        headers = {"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"}
        async with artifact_http_client(timeout=self._http_timeout, transport_layer=self._transport_layer) as client:
            resp = await submit_post(
                lambda: client.post(f"{self._base_url}/chat/completions", json=payload, headers=headers),
                provider=self._provider_name,
                include_provider_reason=False,
            )
        return await run_noninterruptible_sync(lambda: _decode_audio(resp.json()))
