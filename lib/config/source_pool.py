"""视频汇总源的纯逻辑：虚拟身份编解码、容量感知分配、成员可用态推进。

见 ``docs/adr/0123-video-source-pool-as-virtual-provider.md``。这里只放**不碰 DB、不碰 worker 状态**
的纯函数：身份格式、分配策略、streak 推进。成员装载、状态读写与 worker 集成各自在上层。

虚拟身份：``pool-<id>`` 作 provider，model 为用户自定的虚拟模型名（如 ``aggregate``）。对外就是一个
普通 ``provider/model``，因此能直接出现在默认模型、任务类型桶与多源优先级列表里。

可用态按 ``provider`` 记录而非按池成员：额度与网络是供应商账户侧的事实，a-dola 用完了，
任何引用它的池都该跳过它。任务终态只需知道实际执行的 provider_id，无需回查「这条任务来自哪个池」。
"""

from __future__ import annotations

from dataclasses import dataclass

#: 虚拟 provider id 前缀。与内置注册表键、``custom-`` 前缀都不同，避免与真实供应商混淆。
SOURCE_POOL_PREFIX = "pool-"

#: 汇总源的虚拟 model_id。对外身份是 ``pool-<id>/aggregate``，展示名由池的 ``model_name`` 决定。
POOL_MODEL_ID = "aggregate"

#: 池成员可用态与多源优先级共用同一套阈值语义（见 ADR 0121）。
QUOTA_STREAK_THRESHOLD = 2
NETWORK_STREAK_THRESHOLD = 5
#: 连续几次限流才把成员判为当天不可用。限流多是「此刻请求太密」，比额度更易偶发，故阈值取得更宽；
#: 连续多次仍撞同一堵墙才认定该源此刻不可用，避免一次突发限流就把排好的源踢出当天。
RATE_LIMIT_STREAK_THRESHOLD = 3


def make_pool_provider_id(pool_id: int) -> str:
    """``3`` → ``"pool-3"``。"""
    return f"{SOURCE_POOL_PREFIX}{pool_id}"


def is_source_pool_provider(provider_id: object) -> bool:
    """判断 provider_id 是否指向一个汇总源（``pool-<正整数>``）。"""
    if not isinstance(provider_id, str) or not provider_id.startswith(SOURCE_POOL_PREFIX):
        return False
    suffix = provider_id.removeprefix(SOURCE_POOL_PREFIX)
    return suffix.isdigit() and int(suffix) > 0


def parse_pool_provider_id(provider_id: str) -> int:
    """``"pool-3"`` → ``3``。格式不合法时抛 ``ValueError``。"""
    if not is_source_pool_provider(provider_id):
        raise ValueError(f"not a source pool provider id: {provider_id!r}")
    return int(provider_id.removeprefix(SOURCE_POOL_PREFIX))


@dataclass(frozen=True)
class PoolMember:
    """一个池成员：真实供应商模型 + 列表位置（平局裁决顺序）。"""

    position: int
    provider_id: str
    model_id: str

    @property
    def pair_key(self) -> str:
        return f"{self.provider_id}/{self.model_id}"


@dataclass(frozen=True)
class MemberAvailability:
    """成员当天的可用态。``unavailable`` 由阈值判定（见 :func:`is_member_unavailable`）。

    ``duration_limit_seconds`` 是分时长额度上限：非 ``None`` 时该成员只能生成 ≤ 该秒数的视频，
    更长的任务要跳过它（见 :func:`is_member_duration_limited`）。
    """

    quota_streak: int = 0
    network_streak: int = 0
    rate_limit_streak: int = 0
    duration_limit_seconds: int | None = None
    # 手动「今日停用」：用户亲手把该源标为当天不再分配，与 streak 达阈值同效，北京零点重置时清除。
    manually_disabled: bool = False


def is_member_duration_limited(availability: MemberAvailability, request_seconds: int | None) -> bool:
    """该成员是否因分时长额度不能承接这一时长的任务。

    ``request_seconds`` 为 ``None``（非视频或时长未知）时不按时长过滤；成员有上限且任务时长
    超过上限时返回 ``True``——这正是「5s 可、10s 明日再试」的源不该接 10s 任务、但仍能接 5s。
    """
    limit = availability.duration_limit_seconds
    if limit is None or request_seconds is None:
        return False
    return request_seconds > limit


def advance_member_state(
    *,
    quota_streak: int,
    network_streak: int,
    rate_limit_streak: int = 0,
    quota_exhausted: bool,
    network_unreachable: bool,
    rate_limited: bool = False,
    succeeded: bool,
    network_threshold: int = NETWORK_STREAK_THRESHOLD,
    rate_limit_threshold: int = RATE_LIMIT_STREAK_THRESHOLD,
) -> tuple[int, int, int]:
    """按一次任务结果推进成员的三个 streak，返回 ``(quota_streak, network_streak, rate_limit_streak)``。

    与 ``source_priority.advance`` 同一套规则，但**不换行**——池里没有「下一行」，只有「这个成员
    今天还能不能用」：

    - 成功：三个计数清零。
    - 额度不足 / 网络不可达 / 限流：各自 +1，分开计数。
    - 任一达到各自阈值即视为当天不可用：**streak 保持不降**（供 :func:`is_member_unavailable`
      判定），直到次日零点重置。这一点与 ``source_priority.advance`` 不同——那里达阈值是「换行」
      并清零，池里没有下一行，靠 streak 本身表达「不可用」，清零会让判定失效。
    - 其他失败：都不动。
    """
    if succeeded:
        return 0, 0, 0
    next_quota = quota_streak + 1 if quota_exhausted else quota_streak
    next_network = network_streak + 1 if network_unreachable else network_streak
    next_rate = rate_limit_streak + 1 if rate_limited else rate_limit_streak
    # 各计数钳到各自阈值并保持：达到即表达「当天不可用」，超过阈值没有额外语义，且次日重置会统一
    # 清零。用 min 而非 max——max 会让重复失败把 streak 推到阈值之上，is_member_unavailable 仍成立
    # 但数值失真；钳住后各维度互不影响（未触发维度保留真实值）。
    return (
        min(next_quota, QUOTA_STREAK_THRESHOLD),
        min(next_network, network_threshold),
        min(next_rate, rate_limit_threshold),
    )


def is_member_unavailable(
    *,
    quota_streak: int,
    network_streak: int,
    rate_limit_streak: int = 0,
    manually_disabled: bool = False,
    network_threshold: int = NETWORK_STREAK_THRESHOLD,
    rate_limit_threshold: int = RATE_LIMIT_STREAK_THRESHOLD,
) -> bool:
    """成员是否当天不可用：手动停用，或任一 streak 达到各自阈值。"""
    return (
        manually_disabled
        or quota_streak >= QUOTA_STREAK_THRESHOLD
        or network_streak >= network_threshold
        or rate_limit_streak >= rate_limit_threshold
    )


def pick_member(
    members: tuple[PoolMember, ...],
    *,
    availability: dict[str, MemberAvailability],
    occupied: dict[str, int],
    capacity: dict[str, int],
    network_threshold: int = NETWORK_STREAK_THRESHOLD,
    rate_limit_threshold: int = RATE_LIMIT_STREAK_THRESHOLD,
    request_seconds: int | None = None,
) -> PoolMember | None:
    """在成员里选一个可分配者：剔除当天不可用、分时长受限与占用已满的，取占用最少者；平局取 position 小者。

    ``occupied`` 以 ``provider_id`` 为键记录当前在跑数（同一 provider 可被多个池共享，占用是全局的）；
    ``capacity`` 同样按 ``provider_id`` 给出并发上限。``request_seconds`` 是待分配视频任务的时长，
    分时长额度耗尽的成员（``duration_limit_seconds`` 小于它）会被跳过——短任务仍能用该成员，长任务不能。
    纯内存计算，不做任何 I/O。

    返回 ``None`` 表示此刻没有可分配的成员（全满或全不可用/全时长受限），调用方据此让任务保持 queued。
    """
    best: PoolMember | None = None
    best_load = -1
    for member in sorted(members, key=lambda m: m.position):
        state = availability.get(member.provider_id)
        if state is not None and is_member_unavailable(
            quota_streak=state.quota_streak,
            network_streak=state.network_streak,
            rate_limit_streak=state.rate_limit_streak,
            manually_disabled=state.manually_disabled,
            network_threshold=network_threshold,
            rate_limit_threshold=rate_limit_threshold,
        ):
            continue
        if state is not None and is_member_duration_limited(state, request_seconds):
            # 该成员分时长额度耗尽：只能出更短的视频，长任务跳过它。
            continue
        cap = capacity.get(member.provider_id, 0)
        if cap <= 0:
            # 该成员指向的供应商不支持视频或已下线：跳过，不参与分配。
            continue
        load = occupied.get(member.provider_id, 0)
        if load >= cap:
            continue
        if best is None or load < best_load:
            best = member
            best_load = load
    return best


def has_any_available_member(
    members: tuple[PoolMember, ...],
    *,
    availability: dict[str, MemberAvailability],
    capacity: dict[str, int],
    network_threshold: int = NETWORK_STREAK_THRESHOLD,
    rate_limit_threshold: int = RATE_LIMIT_STREAK_THRESHOLD,
    request_seconds: int | None = None,
) -> bool:
    """池里是否还有「当天可用、时长够用且供应商支持视频」的成员——不看占用，只看是否全被额度/网络/限流/时长/下线排除。

    worker 用它区分两种「现在分配不出来」：还有可用成员只是都占满了（应等容量、保持 queued），
    还是全部成员当天都不可用（继续等没有意义）。纯内存。
    """
    for member in members:
        state = availability.get(member.provider_id)
        if state is not None and is_member_unavailable(
            quota_streak=state.quota_streak,
            network_streak=state.network_streak,
            rate_limit_streak=state.rate_limit_streak,
            manually_disabled=state.manually_disabled,
            network_threshold=network_threshold,
            rate_limit_threshold=rate_limit_threshold,
        ):
            continue
        if state is not None and is_member_duration_limited(state, request_seconds):
            continue
        if capacity.get(member.provider_id, 0) > 0:
            return True
    return False
