"""判定一次生成失败是否为「供应商额度/余额不足」。

用途只有一个：多源优先级在判定额度耗尽时把当前行下移。这类判定一旦误报，就会在供应商其实可用
的情况下把后续生成切到别的源，所以取向是**宁可漏判、不可误判**：

- HTTP 402 Payment Required 是唯一无歧义的状态码信号。
- 其余靠错误体/异常消息里的额度关键词，且状态码不能是 5xx（上游故障时正文里的 "quota" 说的是
  「配额检查服务挂了」，不是「你用完了」）。
- 裸 429 不计入：那是普通限流，等一会就能继续用，不是额度耗尽。
- 内容审核、超时、鉴权失败、确定性 4xx 都不计入。

关键词只在供应商返回的错误体与异常消息里找，不扫请求载荷——提示词里出现「余额」不该被当成额度不足。
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator

import httpx

#: 额度/余额不足的文案关键词，中英双语。判定前统一转小写。
QUOTA_EXHAUSTION_KEYWORDS: tuple[str, ...] = (
    # 中文
    "额度不足",
    "额度已用完",
    "额度已耗尽",
    "余额不足",
    "金额不足",
    "没有余额",
    "无余额",
    "欠费",
    "已欠费",
    # 英文（各家措辞不同，取覆盖面最广的几种）
    "insufficient_quota",
    "insufficient quota",
    "insufficient_balance",
    "insufficient balance",
    "insufficient funds",
    # OpenAI 额度耗尽的原话；Google 的 "quota exceeded" 是每分钟限流，刻意不收，避免误判
    "exceeded your current quota",
    "exceed your current quota",
    "out of credits",
    "credit balance is too low",
    "no balance",
    "payment required",
    "arrears",
    # 火山方舟（Ark）视频生成把「账号池今日额度用尽」也报成 429，body 形如
    # ``{"code": "QuotaExhausted", "message": "没有可用账号：…（今日已达上限 8/8，明日重置）…"}``。
    # 这是额度耗尽而非普通限流——「今日」与「明日重置」表明是日配额，等几分钟不会恢复。
    "quotaexhausted",
    "quota exhausted",
    "没有可用账号",
    # 号池型中转（b-dola 一类）账号池整体不可用时正文是「号池无可用账号（调度关闭/冷却/额度用完…）」，
    # 措辞是「号池无」而非「没有」，上面那条盖不住；池里没号等于这一源此刻用不了，继续排它只会
    # 每个任务都撞同一堵墙。只收这一句具体表述，不收泛化的「额度未扣除」——后者是 dola 对普通失败
    # 的常规回执（明说本次不扣费），当作额度会误判。
    "无可用账号",
    "今日已达上限",
    "明日重置",
    # Dola 号池型中转的日配额耗尽：正文「账号限流：所有已开启调度的账号均已达到 Dola
    # 每日视频上限，请明天再试」，外层是 429 但措辞明说日配额与明日再试，不是普通限流。
    # 取「每日视频上限」「请明天再试」两句：普通限流说「请稍后重试」，只有日配额才提「明天」。
    "每日视频上限",
    "请明天再试",
)

#: 上游故障类状态码：正文里的关键词不作为额度信号。
_UPSTREAM_FAILURE_STATUS = frozenset({500, 502, 503, 504})

#: 限额不足的显式状态码。
_PAYMENT_REQUIRED = 402
_RATE_LIMITED = 429


def _http_status(exc: BaseException) -> int | None:
    """异常携带的 HTTP 状态码：httpx 系挂在 ``response`` 上，google 系挂在异常自身。"""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return status
    for attr in ("code", "status_code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _response_text(exc: BaseException) -> str:
    """异常关联响应的正文；流式未读或没有响应时返回空串。"""
    response = getattr(exc, "response", None)
    if response is None:
        return ""
    try:
        text = response.text
    except Exception:  # 未读取的流式响应会抛任意 httpx 异常，这里只想要正文
        return ""
    return text if isinstance(text, str) else ""


def _cause_chain(exc: BaseException) -> Iterator[BaseException]:
    """从外到内的显式因果链（``raise ... from``），带环路保护。"""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__


def _flatten_text(value: object, *, depth: int = 0) -> Iterator[str]:
    """把错误体（可能是嵌套 JSON）摊平成字符串片段，供关键词匹配。"""
    if depth > 6:
        return
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _flatten_text(item, depth=depth + 1)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _flatten_text(item, depth=depth + 1)


def _haystack(exc: BaseException) -> str:
    """一个异常可供匹配的全部文本：消息、响应体原文、响应体里的 JSON 字段。"""
    parts: list[str] = [str(exc)]
    body = _response_text(exc)
    if body:
        parts.append(body)
        try:
            parsed = json.loads(body)
        except ValueError:
            pass
        else:
            parts.extend(_flatten_text(parsed))
    # 上游常把额度信息塞进异常的自定义属性（如 provider_reason）
    reason = getattr(exc, "provider_reason", None)
    if isinstance(reason, str):
        parts.append(reason)
    return "\n".join(parts).lower()


def _has_quota_keyword(exc: BaseException) -> bool:
    haystack = _haystack(exc)
    return any(keyword in haystack for keyword in QUOTA_EXHAUSTION_KEYWORDS)


def classify_quota_exhaustion(exc: BaseException | str | None) -> bool:
    """这次失败是否属于「供应商额度/余额不足」。

    判定顺序：402 直接成立；5xx 直接排除；其余状态码（含裸 429、无状态码）只在错误文本命中额度
    关键词时成立。传入字符串时只按关键词判定——那是记账层只拿得到原文的出口。
    """
    if exc is None:
        return False
    if isinstance(exc, str):
        haystack = exc.lower()
        return any(keyword in haystack for keyword in QUOTA_EXHAUSTION_KEYWORDS)

    for candidate in _cause_chain(exc):
        status = _http_status(candidate)
        if status == _PAYMENT_REQUIRED:
            return True
        if status in _UPSTREAM_FAILURE_STATUS:
            # 上游自身故障：正文里的关键词不作数，继续看更内层的因果
            continue
        if _has_quota_keyword(candidate):
            return True
    return False


def is_rate_limited(exc: BaseException) -> bool:
    """异常链上是否有 429：供诊断区分「限流」与「额度耗尽」，两者对多源优先级的处理不同。"""
    return any(_http_status(candidate) == _RATE_LIMITED for candidate in _cause_chain(exc))


#: 限流/风控的文案关键词，中英双语。与额度耗尽**刻意分开**：
#:
#: - 额度耗尽（``classify_quota_exhaustion``）说的是「这个账户今天/这阵子用不了了」，日配额耗尽属此类；
#: - 限流（本函数）说的是「此刻请求太密被挡/被风控」，等一会儿或换源能继续。
#:
#: 两者对池成员的处理不同：额度耗尽当天直接剔除，限流则用更宽的阈值——连续多次撞同一堵墙才判定
#: 该源此刻不可用，避免一次偶发限流就把排好的源踢出当天。
#:
#: 不含「每日上限」「号池无可用账号」——那是日配额耗尽，已由额度判定覆盖，重复收录会让同一次失败
#: 同时推进两个 streak。
RATE_LIMIT_KEYWORDS: tuple[str, ...] = (
    # 英文（各家措辞不同）
    "rate_limit",
    "rate limit",
    "ratelimit",
    "too many requests",
    "too many request",
    "rate_limited",
    # 中文
    "限流",
    "风控",
    "请求过于频繁",
    "请求太频繁",
    "操作太频繁",
    "访问过于频繁",
    "触发频控",
    "频率限制",
    "频控",
)


def _has_rate_limit_keyword(exc: BaseException) -> bool:
    haystack = _haystack(exc)
    return any(keyword in haystack for keyword in RATE_LIMIT_KEYWORDS)


def classify_rate_limited(exc: BaseException | str | None) -> bool:
    """这次失败是否属于「限流/风控」——此刻请求被挡，等一会或换源可继续。

    判定顺序与额度判定同向：
    - 429 直接成立（除非正文明确是日配额耗尽，那种已由额度判定覆盖，这里仍返回 False 让额度维度
      单独推进，避免同一次失败被两套 streak 各记一次）。
    - 5xx 直接排除（上游故障时正文里的 "rate limit" 说的是限流服务挂了）。
    - 其余状态码（含无状态码）只在错误文本命中限流关键词时成立。

    与额度耗尽互斥：先判额度，额度成立时不进本函数（调用方按顺序处理）。
    """
    if exc is None:
        return False
    # 日配额耗尽已由额度维度覆盖：它也可能带 429，此处让位，避免双重计数。
    if classify_quota_exhaustion(exc):
        return False
    if isinstance(exc, str):
        haystack = exc.lower()
        return any(keyword in haystack for keyword in RATE_LIMIT_KEYWORDS)

    for candidate in _cause_chain(exc):
        status = _http_status(candidate)
        if status in _UPSTREAM_FAILURE_STATUS:
            continue
        if status == _RATE_LIMITED:
            return True
        if _has_rate_limit_keyword(candidate):
            return True
    return False


#: 「提供商网络不可达」：连接建立阶段就失败、请求确定没送到供应商。
#:
#: 与 ``lib.backends.backend_runtime._NOT_SENT_TRANSPORT_ERRORS`` 同源、同口径——那里用它判「重试是否
#: 安全」（没送到就不会重复计费），这里用它判「是否该切到下一个源」。刻意只收连接建立失败：
#: 读超时 / 写错误 / 中途断连的请求可能已被供应商接收，切源会导致重复计费或孤儿任务。
_NETWORK_UNREACHABLE_ERRORS: tuple[type[BaseException], ...] = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.ProxyError,
)


def classify_network_unreachable(exc: BaseException | None) -> bool:
    """这次失败是否属于「提供商网络不可达」——连接根本没建立起来。

    沿显式因果链查找：只要链上有任一环节是连接建立类传输错误即成立。取向上与额度判定一致，
    宁可漏判不可误判——把供应商其实可用的情况误判成断网，会在用户不知情时换源。
    """
    if exc is None:
        return False
    return any(isinstance(candidate, _NETWORK_UNREACHABLE_ERRORS) for candidate in _cause_chain(exc))


#: 「分时长额度」的触发词：明确说「更长的暂时生成不了，明天再来」，而不是整号耗尽。
#: 必须同时出现时长数字才成立——只有这些词没有秒数，无法定出可用上限。
_DURATION_LIMIT_SIGNALS: tuple[str, ...] = (
    "明日再试",
    "明天再试",
    "明日重试",
    "明天重试",
    "暂时无法生成",
    "暂不支持生成",
)

#: 从文案里抓「N 秒」/「Ns」/「N 秒视频」。上限取命中的最小值：文案会同时列出可用的短时长与
#: 不可用的长时长（如「5s 可、10 秒明日再试」），可用的上限是其中最小的那个。
_DURATION_TOKEN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:s|S|秒)", re.IGNORECASE)


def classify_duration_limited(exc: BaseException | str | None) -> int | None:
    """这次失败是否属于「分时长额度耗尽」；是则返回该源当前可用的最大时长（秒，向下取整）。

    号池型视频源会按时长分档扣额度：短时长（如 5s）当天还有额度、更长时长（如 10s）要等次日。
    这类失败**不是整号不可用**——继续把短时长任务分给它是可以的，只是长时长要跳过。返回上限供
    分配侧按时长过滤；整号耗尽（没有可用账号等）不走这里，返回 ``None`` 交给额度判定。

    取向上与额度判定一致：必须命中「明日再试」一类的时长受限信号词、且文案里能抓到秒数，才
    认定为分时长受限。只提到「秒」而没有受限信号（如普通超时、时长不支持的硬性报错）不算。
    """
    if exc is None:
        return None
    if isinstance(exc, str):
        candidates = [exc.lower()]
    else:
        candidates = [_haystack(candidate) for candidate in _cause_chain(exc)]
    for haystack in candidates:
        if not any(signal in haystack for signal in _DURATION_LIMIT_SIGNALS):
            continue
        durations = [int(float(m)) for m in _DURATION_TOKEN_RE.findall(haystack) if float(m) > 0]
        if durations:
            return min(durations)
    return None
