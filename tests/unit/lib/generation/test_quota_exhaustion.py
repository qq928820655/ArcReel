"""额度不足判定：状态码与关键词的边界。"""

from __future__ import annotations

import httpx
import pytest

from lib.generation.quota_exhaustion import (
    classify_network_unreachable,
    classify_quota_exhaustion,
    classify_rate_limited,
    is_rate_limited,
)


def _http_error(
    status: int, body: str = "", *, url: str = "https://api.example.com/v1/submit"
) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", url)
    response = httpx.Response(status, request=request, text=body)
    return httpx.HTTPStatusError(f"{status}", request=request, response=response)


# ---------------------------------------------------------------------------
# 402
# ---------------------------------------------------------------------------


def test_402_is_quota_exhausted_without_keywords():
    assert classify_quota_exhaustion(_http_error(402, "")) is True


def test_402_in_cause_chain_is_detected():
    inner = _http_error(402, "")
    outer = RuntimeError("submit failed")
    outer.__cause__ = inner
    assert classify_quota_exhaustion(outer) is True


# ---------------------------------------------------------------------------
# 关键词
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        '{"error": {"message": "余额不足，请充值"}}',
        '{"error": {"message": "额度不足"}}',
        '{"error": {"message": "金额不足"}}',
        '{"error": {"message": "账户没有余额"}}',
        '{"error": {"code": "insufficient_quota"}}',
        '{"error": {"message": "You exceeded your current quota, please check your plan"}}',
        '{"error": {"message": "Insufficient balance in your account"}}',
        '{"error": {"message": "account arrears"}}',
    ],
)
def test_keyword_hits_with_any_status(body):
    assert classify_quota_exhaustion(_http_error(400, body)) is True
    assert classify_quota_exhaustion(_http_error(403, body)) is True


def test_429_with_quota_keyword_counts():
    assert classify_quota_exhaustion(_http_error(429, '{"error": {"message": "insufficient_quota"}}')) is True


def test_bare_429_does_not_count():
    """普通限流不是额度耗尽：等一会还能用，切源是错的。"""
    assert classify_quota_exhaustion(_http_error(429, '{"error": {"message": "rate limit exceeded"}}')) is False
    assert classify_quota_exhaustion(_http_error(429, "")) is False


def test_google_style_quota_exceeded_is_not_treated_as_exhaustion():
    """Google 的 RESOURCE_EXHAUSTED / quota exceeded 是每分钟限流，不是余额用完。"""
    assert (
        classify_quota_exhaustion(_http_error(429, '{"error": {"message": "Quota exceeded for quota metric"}}'))
        is False
    )


def test_ark_daily_account_pool_exhaustion_counts():
    """火山方舟把「账号池今日额度用尽」也报成 429：日配额、明日重置，属于额度耗尽而非普通限流。"""
    body = (
        '{"error": {"code": "QuotaExhausted", "message": '
        '"没有可用账号：点点滴滴（今日已达上限 8/8，明日重置）、dy2（今日已达上限 6/6，明日重置）"}}'
    )
    assert classify_quota_exhaustion(_http_error(429, body)) is True


def test_ark_quota_exhausted_code_alone_counts():
    """只带 QuotaExhausted 代码、没有中文文案时同样算额度耗尽。"""
    assert classify_quota_exhaustion(_http_error(429, '{"error": {"code": "QuotaExhausted"}}')) is True


def test_bdola_account_pool_unavailable_counts():
    """b-dola 号池型中转：正文「号池无可用账号（…额度用完…）」是池内无号，不是普通限流。

    措辞是「号池无」而非「没有」，旧关键词只收后者会漏判，导致这一源永远不切。
    """
    body = (
        '{"error": {"code": "GenerationFailed", "message": '
        '"号池无可用账号（调度关闭/冷却/额度用完；本机尝试过: brandiegagnet02772）: 无号"}}'
    )
    assert classify_quota_exhaustion(_http_error(429, body)) is True


def test_dola_quota_not_deducted_is_not_exhaustion():
    """dola 的「生成额度未扣除」是普通失败的常规回执（明说本次不扣费），不是额度耗尽。

    若当作额度处理，dola 的每一次普通失败都会触发切源，属典型误判。
    """
    assert classify_quota_exhaustion("dola 回复：视频生成失败，生成额度未扣除。") is False


def test_dola_daily_video_limit_counts_as_exhaustion():
    """Dola 号池把「所有账号已达每日视频上限，请明天再试」报成 429：日配额耗尽而非普通限流。

    外层是 429，但措辞明说「每日视频上限」与「请明天再试」，等一会不会恢复，应当日剔除该源。
    """
    body = (
        '{"detail": "账号限流：所有已开启调度的账号均已达到 Dola 每日视频上限，请明天再试"}'
    )
    assert classify_quota_exhaustion(_http_error(429, body)) is True


def test_dola_daily_video_limit_is_not_rate_limited():
    """日配额耗尽让位给额度维度，避免同一次失败被限流 streak 重复计数。"""
    body = (
        '{"detail": "账号限流：所有已开启调度的账号均已达到 Dola 每日视频上限，请明天再试"}'
    )
    assert classify_rate_limited(_http_error(429, body)) is False


# ---------------------------------------------------------------------------
# 排除项
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        '{"error": {"message": "content policy violation"}}',
        '{"error": {"message": "invalid request: prompt too long"}}',
        '{"error": {"message": "authentication failed"}}',
        '{"error": {"message": "model not found"}}',
        "",
    ],
)
def test_other_4xx_is_not_exhaustion(body):
    assert classify_quota_exhaustion(_http_error(400, body)) is False
    assert classify_quota_exhaustion(_http_error(404, body)) is False


def test_5xx_keyword_is_ignored():
    """上游故障时正文里出现 quota 说的是配额服务挂了，不是用完了。"""
    assert classify_quota_exhaustion(_http_error(503, '{"error": {"message": "quota service unavailable"}}')) is False
    assert classify_quota_exhaustion(_http_error(500, "insufficient_quota check failed")) is False


def test_timeout_and_generic_errors_are_not_exhaustion():
    assert classify_quota_exhaustion(TimeoutError("timed out")) is False
    assert classify_quota_exhaustion(RuntimeError("boom")) is False


def test_content_policy_code_is_not_exhaustion():
    exc = _http_error(400, '{"error": {"code": "content_filter"}}')
    assert classify_quota_exhaustion(exc) is False


# ---------------------------------------------------------------------------
# 其他入口
# ---------------------------------------------------------------------------


def test_none_and_empty_string():
    assert classify_quota_exhaustion(None) is False
    assert classify_quota_exhaustion("") is False


def test_plain_string_uses_keywords():
    assert classify_quota_exhaustion("供应商返回：额度不足") is True
    assert classify_quota_exhaustion("connection reset") is False


def test_provider_reason_attribute_is_scanned():
    class _Rejected(httpx.HTTPStatusError):
        provider_reason = "insufficient_quota"

    request = httpx.Request("POST", "https://api.example.com")
    response = httpx.Response(400, request=request, text="")
    assert classify_quota_exhaustion(_Rejected("rejected", request=request, response=response)) is True


def test_is_rate_limited_checks_chain():
    assert is_rate_limited(_http_error(429, "")) is True
    outer = RuntimeError("wrapped")
    outer.__cause__ = _http_error(429, "")
    assert is_rate_limited(outer) is True
    assert is_rate_limited(_http_error(402, "")) is False


def test_cause_chain_cycle_does_not_hang():
    first = RuntimeError("a")
    second = RuntimeError("b")
    first.__cause__ = second
    second.__cause__ = first
    assert classify_quota_exhaustion(first) is False


# ---------------------------------------------------------------------------
# 限流
# ---------------------------------------------------------------------------


def test_bare_429_is_rate_limited():
    assert classify_rate_limited(_http_error(429, "")) is True


@pytest.mark.parametrize(
    "body",
    [
        "rate limit exceeded",
        "too many requests",
        "Rate_Limited",
        "疑似 IP 限流/风控",
        "请求过于频繁",
        "触发频控",
    ],
)
def test_rate_limit_keywords_with_any_status(body):
    assert classify_rate_limited(_http_error(400, body)) is True
    assert classify_rate_limited(RuntimeError(body)) is True


def test_daily_quota_is_not_rate_limited():
    # 日配额耗尽归额度维度，不算限流，避免同一次失败推进两套 streak。
    assert classify_rate_limited(RuntimeError("没有可用账号：今日已达上限 8/8，明日重置")) is False
    assert classify_rate_limited(RuntimeError("号池无可用账号")) is False
    assert classify_rate_limited(_http_error(429, "QuotaExhausted")) is False


def test_account_rate_limit_with_daily_cap_is_exhaustion_not_rate_limited():
    # 「账号限流」字样虽像限流，但正文「Dola 每日视频上限」是日配额耗尽：归额度维度，
    # 不算限流，避免同一次失败推进两套 streak、也避免把它当作等一会就能恢复的普通限流。
    msg = "账号限流：所有已开启调度的账号均已达到 Dola 每日视频上限，请明天再试"
    assert classify_quota_exhaustion(RuntimeError(msg)) is True
    assert classify_rate_limited(RuntimeError(msg)) is False


def test_rate_limit_excludes_5xx():
    assert classify_rate_limited(_http_error(500, "rate limit service down")) is False


def test_rate_limited_detected_through_cause_chain():
    outer = RuntimeError("submit failed")
    outer.__cause__ = _http_error(429, "")
    assert classify_rate_limited(outer) is True


def test_rate_limited_ignores_none_and_unrelated():
    assert classify_rate_limited(None) is False
    assert classify_rate_limited(_http_error(400, "content policy violation")) is False
    assert classify_rate_limited(RuntimeError("something else")) is False


# ---------------------------------------------------------------------------
# 网络不可达
# ---------------------------------------------------------------------------


def _connect_error() -> httpx.ConnectError:
    return httpx.ConnectError("connection refused", request=httpx.Request("POST", "https://api.example.com"))


@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError("refused", request=httpx.Request("POST", "https://api.example.com")),
        httpx.ConnectTimeout("timed out", request=httpx.Request("POST", "https://api.example.com")),
        httpx.PoolTimeout("pool exhausted"),
        httpx.ProxyError("proxy handshake failed"),
    ],
)
def test_connection_setup_failures_are_unreachable(error):
    assert classify_network_unreachable(error) is True


@pytest.mark.parametrize(
    "error",
    [
        # 请求可能已被供应商接收：切源会导致重复计费或孤儿任务，不算不可达。
        httpx.ReadTimeout("read timed out", request=httpx.Request("POST", "https://api.example.com")),
        httpx.WriteError("write failed", request=httpx.Request("POST", "https://api.example.com")),
        httpx.RemoteProtocolError("server disconnected"),
        _http_error(500, "boom"),
        _http_error(402, ""),
        RuntimeError("something else"),
    ],
)
def test_non_connection_errors_are_not_unreachable(error):
    assert classify_network_unreachable(error) is False


def test_unreachable_detected_through_cause_chain():
    outer = RuntimeError("submit failed")
    outer.__cause__ = _connect_error()
    assert classify_network_unreachable(outer) is True


def test_unreachable_ignores_none():
    assert classify_network_unreachable(None) is False


def test_unreachable_has_no_cycle_problem():
    first = RuntimeError("a")
    second = RuntimeError("b")
    first.__cause__ = second
    second.__cause__ = first
    assert classify_network_unreachable(first) is False


# ---------------------------------------------------------------------------
# 分时长额度（duration limit）
# ---------------------------------------------------------------------------


def test_duration_limit_parses_available_seconds():
    """「5s 可生成、10s 明日再试」→ 可用上限取最小的 5 秒。"""
    from lib.generation.quota_exhaustion import classify_duration_limited

    body = "5s 视频可生成，10s 视频额度不足，请明日再试"
    assert classify_duration_limited(body) == 5


def test_duration_limit_uses_min_of_listed_tiers():
    """文案同时列多个可用短档 → 上限取最小可用档，保守跳过更长档。"""
    from lib.generation.quota_exhaustion import classify_duration_limited

    assert classify_duration_limited("4 秒和 8 秒今日仍可，10 秒请明天再试") == 4


def test_duration_limit_requires_signal_word():
    """只提到秒数、没有「明日再试」类受限信号，不算分时长受限（避免误判普通超时）。"""
    from lib.generation.quota_exhaustion import classify_duration_limited

    assert classify_duration_limited("生成超时：10 秒未返回结果") is None


def test_duration_limit_requires_seconds():
    """命中受限信号但抓不到秒数 → 无法确定上限，返回 None 交回额度判定。"""
    from lib.generation.quota_exhaustion import classify_duration_limited

    assert classify_duration_limited("该时长今日额度不足，请明日再试") is None


def test_duration_limit_none_and_unrelated():
    from lib.generation.quota_exhaustion import classify_duration_limited

    assert classify_duration_limited(None) is None
    assert classify_duration_limited("普通网络错误") is None


def test_duration_limit_reads_cause_chain():
    from lib.generation.quota_exhaustion import classify_duration_limited

    inner = RuntimeError("10s 视频请明日再试")
    outer = RuntimeError("submit failed")
    outer.__cause__ = inner
    assert classify_duration_limited(outer) == 10
