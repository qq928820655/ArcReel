"""MimoAudioBackend：chat completions 协议合成，base64 WAV 落在 ``message.audio.data``。"""

from __future__ import annotations

import base64
from pathlib import Path

import httpx
import pytest

from lib.backends.audio_backends import AudioCapability, AudioSynthesisRequest
from lib.backends.audio_backends.mimo import MimoAudioBackend
from tests.http_capture import capture_http, only_request, request_json

_CHAT_URL = "https://api.xiaomimimo.com/v1/chat/completions"


def _ok(audio: bytes) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "audio": {"data": base64.b64encode(audio).decode(), "format": "wav"},
                    },
                }
            ]
        },
    )


async def test_synthesize_decodes_base64_audio_to_file(tmp_path: Path):
    with capture_http() as router:
        route = router.post(_CHAT_URL).mock(return_value=_ok(b"RIFFwavbytes"))
        # 用户填 host 不带 /v1 也应补齐
        b = MimoAudioBackend(api_key="sk", base_url="https://api.xiaomimimo.com", model="mimo-v2.5-tts")
        out = tmp_path / "o.wav"
        result = await b.synthesize(AudioSynthesisRequest(text="你好世界", output_path=out, voice="冰糖"))

    submitted = only_request(route)
    assert submitted.headers["Authorization"] == "Bearer sk"
    body = request_json(submitted)
    assert body["model"] == "mimo-v2.5-tts"
    # 合成文本固定放 assistant（官方协议要求），不是 user
    assert body["messages"] == [{"role": "assistant", "content": "你好世界"}]
    assert body["audio"] == {"format": "wav", "voice": "冰糖"}
    assert out.read_bytes() == b"RIFFwavbytes"
    assert result.provider == "mimo"
    assert result.model == "mimo-v2.5-tts"
    assert result.text == "你好世界"


async def test_missing_audio_data_raises_without_file(tmp_path: Path):
    with capture_http() as router:
        router.post(_CHAT_URL).mock(
            return_value=httpx.Response(200, json={"choices": [{"message": {"role": "assistant"}}]})
        )
        b = MimoAudioBackend(api_key="sk", base_url="https://api.xiaomimimo.com/v1")
        out = tmp_path / "e.wav"
        with pytest.raises(RuntimeError, match=r"audio\.data"):
            await b.synthesize(AudioSynthesisRequest(text="x", output_path=out, voice="冰糖"))
    assert not out.exists()


async def test_invalid_base64_raises_without_file(tmp_path: Path):
    with capture_http() as router:
        router.post(_CHAT_URL).mock(
            return_value=httpx.Response(
                200, json={"choices": [{"message": {"audio": {"data": "!!!not-base64!!!"}}}]}
            )
        )
        b = MimoAudioBackend(api_key="sk", base_url="https://api.xiaomimimo.com/v1")
        out = tmp_path / "e.wav"
        with pytest.raises(RuntimeError, match="base64"):
            await b.synthesize(AudioSynthesisRequest(text="x", output_path=out, voice="冰糖"))
    assert not out.exists()


async def test_voice_design_puts_description_in_user_message_without_voice(tmp_path: Path):
    with capture_http() as router:
        route = router.post(_CHAT_URL).mock(return_value=_ok(b"RIFFdesign"))
        b = MimoAudioBackend(api_key="sk", base_url="https://api.xiaomimimo.com/v1", model="mimo-v2.5-tts-voicedesign")
        out = tmp_path / "d.wav"
        await b.synthesize(
            AudioSynthesisRequest(text="你好", output_path=out, voice="", voice_description="低沉温和的中年男声")
        )

    body = request_json(only_request(route))
    assert body["model"] == "mimo-v2.5-tts-voicedesign"
    assert body["messages"] == [
        {"role": "user", "content": "低沉温和的中年男声"},
        {"role": "assistant", "content": "你好"},
    ]
    # 声音设计不带 audio.voice
    assert body["audio"] == {"format": "wav"}
    assert out.read_bytes() == b"RIFFdesign"


async def test_voice_design_without_description_raises(tmp_path: Path):
    b = MimoAudioBackend(api_key="sk", base_url="https://api.xiaomimimo.com/v1", model="mimo-v2.5-tts-voicedesign")
    with pytest.raises(RuntimeError, match="音色描述"):
        await b.synthesize(AudioSynthesisRequest(text="你好", output_path=tmp_path / "x.wav", voice=""))


def test_voice_design_model_declares_capability():
    b = MimoAudioBackend(api_key="sk", model="mimo-v2.5-tts-voicedesign")
    assert AudioCapability.VOICE_DESIGN in b.capabilities
    preset = MimoAudioBackend(api_key="sk", model="mimo-v2.5-tts")
    assert AudioCapability.VOICE_DESIGN not in preset.capabilities


def test_declares_voice_catalog_without_speed():
    b = MimoAudioBackend(api_key="sk", provider_name="my-relay")
    assert b.name == "my-relay"
    # chat completions 协议无语速参数，不应声明 SPEECH_SPEED
    assert AudioCapability.SPEECH_SPEED not in b.capabilities
    ids = [v.id for v in b.list_voices()]
    assert "mimo_default" in ids
    assert "冰糖" in ids
    assert len(ids) == len(set(ids))


async def test_custom_endpoint_routes_to_relay_and_bills_provider(tmp_path: Path):
    from types import SimpleNamespace

    from lib.custom_provider.endpoints import ENDPOINT_REGISTRY

    provider = SimpleNamespace(provider_id="custom-3", api_key="sk", base_url="https://api.xiaomimimo.com/v1")
    backend = ENDPOINT_REGISTRY["mimo-tts"].build_backend(provider, "mimo-v2.5-tts")
    with capture_http() as router:
        route = router.post(_CHAT_URL).mock(return_value=_ok(b"RIFF"))
        result = await backend.synthesize(
            AudioSynthesisRequest(text="hi", output_path=tmp_path / "o.wav", voice="茉莉")
        )

    body = request_json(only_request(route))
    assert body["audio"]["voice"] == "茉莉"
    assert result.provider == "custom-3"
    assert backend.name == "custom-3"
