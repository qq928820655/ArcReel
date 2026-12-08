"""多源优先级的服务层：把任务终态翻译成当前源的推进。

分层位置：本模块在 ``lib.config``（配置与解析）之上、``server`` 之下，由应用装配处把它作为
``outcome_listener`` 注入 ``GenerationWorker``——核心库不反向依赖它，worker 只认一个回调协议。

只在**已接入解析**的媒体类型上推进状态。图片与文本的多源配置可以保存、可以在界面里预览，但解析
尚未接进生成链路，此时推进它们的状态只会让界面显示的「当前源」与实际执行不一致。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lib.config.source_pool import MemberAvailability
from lib.config.source_priority import (
    MediaType,
    SourcePriorityStore,
    read_project_config,
    state_scope,
)
from lib.generation.quota_exhaustion import (
    classify_duration_limited,
    classify_network_unreachable,
    classify_quota_exhaustion,
    classify_rate_limited,
)
from lib.project.project_manager import get_project_manager

logger = logging.getLogger(__name__)

#: 解析已接入多源优先级的媒体类型。图片与文本待后续接入，见模块 docstring。
WIRED_MEDIA_TYPES: frozenset[str] = frozenset({"video"})

#: 切源后的回调：``(media_type, project_name)``，``project_name`` 为 ``None`` 表示全局作用域。
#: 由 server 装配处注入（清空排队任务的 provider 记录需要 ``TaskRepository``，而它会把
#: ``lib.custom_provider`` 拉进 ``lib.config`` 的依赖图，违反分层契约）。回调失败只记日志。
SourceSwitchedCallback = Callable[[MediaType, str | None], Awaitable[None]]

#: 可用态写库后的回调：``(provider_id, MemberAvailability)``。分配路径只读 worker 内存里的池视图、
#: 不查库，写库不刷新内存的话，已判为当天不可用的成员仍会被继续分配。由 server 装配处接到
#: worker 的 ``update_member_availability``；回调失败只记日志，不影响已落库的可用态。
AvailabilityChangedCallback = Callable[[str, "MemberAvailability"], None]

#: 任务类型 → 媒体类型。视频两条路线同属 video lane；tts 归 audio（不参与）。
_TASK_MEDIA_TYPE: dict[str, MediaType] = {
    "video": "video",
    "reference_video": "video",
    "image": "image",
    "image_edit": "image",
    "text": "text",
}


@dataclass(frozen=True)
class TaskOutcome:
    """一次任务终态里与多源优先级相关的部分。"""

    media_type: MediaType
    project_name: str
    provider_id: str
    succeeded: bool
    quota_exhausted: bool
    network_unreachable: bool
    rate_limited: bool
    #: 分时长额度上限：失败时该源还能生成的最大视频时长（秒），``None`` 表示无此限制。
    duration_limit_seconds: int | None = None


def task_outcome(
    task: dict[str, Any],
    *,
    succeeded: bool,
    exc: BaseException | None,
    provider_id: str,
) -> TaskOutcome | None:
    """从任务字典与结果拼出推进所需的输入；与多源无关的任务返回 ``None``。

    媒体类型优先看 ``media_type`` 列，缺失时按任务类型兜底（与 worker 的 lane 判定同口径）。
    """
    raw_media = task.get("media_type")
    media_type = _TASK_MEDIA_TYPE.get(raw_media) if isinstance(raw_media, str) else None
    if media_type is None:
        media_type = _TASK_MEDIA_TYPE.get(str(task.get("task_type") or ""))
    if media_type is None:
        return None
    project_name = task.get("project_name")
    if not isinstance(project_name, str) or not project_name:
        return None
    failed = not succeeded
    # 分时长额度：仅失败时判定。整源额度耗尽优先——那种情况整源当天被 quota_streak 剔除，
    # 不再记时长上限，避免「整源不可用」与「只能出短时长」两条信号互相打架。
    duration_limit = None if succeeded else classify_duration_limited(exc)
    return TaskOutcome(
        media_type=media_type,
        project_name=project_name,
        provider_id=provider_id,
        succeeded=succeeded,
        # 三类失败分开判定、分开计数：额度耗尽、网络不可达、限流互不干扰。限流与额度互斥
        # （classify_rate_limited 内部先排除额度），同一次失败不会同时推进两套 streak。
        quota_exhausted=failed and classify_quota_exhaustion(exc),
        network_unreachable=failed and classify_network_unreachable(exc),
        rate_limited=failed and classify_rate_limited(exc),
        duration_limit_seconds=duration_limit,
    )


class SourcePriorityService:
    """任务终态 → 当前源推进。作为 ``GenerationWorker.outcome_listener`` 注入。"""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        on_source_switched: SourceSwitchedCallback | None = None,
        on_availability_changed: AvailabilityChangedCallback | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._on_source_switched = on_source_switched
        self._on_availability_changed = on_availability_changed

    async def __call__(
        self,
        task: dict[str, Any],
        *,
        succeeded: bool,
        exc: BaseException | None,
        provider_id: str,
    ) -> None:
        outcome = task_outcome(task, succeeded=succeeded, exc=exc, provider_id=provider_id)
        if outcome is None or outcome.media_type not in WIRED_MEDIA_TYPES:
            return
        # 供应商可用态独立于多源优先级配置：额度/网络/限流是账户级事实，汇总源展开也读它。先记一次，
        # 与是否配置了多源无关（失败时按阈值标记当天不可用，成功清零）。分时长额度同样记进可用态。
        if (
            outcome.succeeded
            or outcome.quota_exhausted
            or outcome.network_unreachable
            or outcome.rate_limited
            or outcome.duration_limit_seconds is not None
        ):
            try:
                await self._record_provider_availability(outcome)
            except Exception:
                logger.warning(
                    "供应商可用态记录失败 provider=%s media=%s",
                    outcome.provider_id,
                    outcome.media_type,
                    exc_info=True,
                )
        if not outcome.succeeded and not (outcome.quota_exhausted or outcome.network_unreachable):
            # 与多源列表切换无关的失败不推进（限流只影响池成员可用态，不换列表当前源）；
            # 成功仍要清零 streak，故只有「失败且额度/网络都不是」提前返回。
            return
        try:
            await self._apply(outcome)
        except Exception:
            logger.warning(
                "多源优先级状态推进失败 project=%s media=%s",
                outcome.project_name,
                outcome.media_type,
                exc_info=True,
            )

    async def _record_provider_availability(self, outcome: TaskOutcome) -> None:
        """把一次任务终态并入供应商可用态表：成功清零，额度/网络按阈值累计，分时长额度记上限。

        只对真实供应商记录；池虚拟 id（``pool-<id>``）不是真实账户，跳过。
        """
        from lib.config.source_pool import advance_member_state, is_source_pool_provider
        from lib.db.repositories.source_pool_repo import SourcePoolRepository

        if is_source_pool_provider(outcome.provider_id):
            return
        async with self._session_factory() as session:
            repo = SourcePoolRepository(session)
            row = await repo.get_availability(provider_id=outcome.provider_id, media_type=outcome.media_type)
            prev_quota = row.quota_streak if row is not None else 0
            prev_network = row.network_streak if row is not None else 0
            prev_rate = row.rate_limit_streak if row is not None else 0
            prev_duration = row.duration_limit_seconds if row is not None else None
            # 手动「今日停用」不随任务终态变化：用户在途任务结束前亲手关掉某源，这次成功/失败不应把它
            # 悄悄放回池里。只有每日重置或用户点「恢复」才清除该标记。
            prev_manually_disabled = row.manually_disabled if row is not None else False
            new_quota, new_network, new_rate = advance_member_state(
                quota_streak=prev_quota,
                network_streak=prev_network,
                rate_limit_streak=prev_rate,
                quota_exhausted=outcome.quota_exhausted,
                network_unreachable=outcome.network_unreachable,
                rate_limited=outcome.rate_limited,
                succeeded=outcome.succeeded,
            )
            # 分时长额度：成功或整源额度耗尽时清空（整源已由 quota_streak 剔除，留着时长上限没有意义）；
            # 仅「分时长受限」失败写入上限。其它失败（网络/限流/内容）不动这一列，保留既有上限。
            if outcome.succeeded or outcome.quota_exhausted:
                new_duration: int | None = None
            elif outcome.duration_limit_seconds is not None:
                new_duration = outcome.duration_limit_seconds
            else:
                new_duration = prev_duration
            if (
                new_quota == prev_quota
                and new_network == prev_network
                and new_rate == prev_rate
                and new_duration == prev_duration
                and row is not None
            ):
                return
            await repo.upsert_availability(
                provider_id=outcome.provider_id,
                media_type=outcome.media_type,
                quota_streak=new_quota,
                network_streak=new_network,
                rate_limit_streak=new_rate,
                duration_limit_seconds=new_duration,
                manually_disabled=prev_manually_disabled,
                last_reset_on=row.last_reset_on if row is not None else None,
            )
            await session.commit()
        # 落库成功后把新值同步进 worker 内存池视图：分配路径只读内存、不查库，缺这一步，DB 里已判
        # 不可用的成员仍会被继续分配。放 commit 之后——只有真正落库的变更才刷新内存。
        if self._on_availability_changed is not None:
            try:
                self._on_availability_changed(
                    outcome.provider_id,
                    MemberAvailability(
                        quota_streak=new_quota,
                        network_streak=new_network,
                        rate_limit_streak=new_rate,
                        duration_limit_seconds=new_duration,
                        manually_disabled=prev_manually_disabled,
                    ),
                )
            except Exception:
                logger.warning(
                    "可用态写库后刷新 worker 内存失败 provider=%s", outcome.provider_id, exc_info=True
                )

    async def _apply(self, outcome: TaskOutcome) -> None:
        project = await _load_project(outcome.project_name)
        project_config = read_project_config(project, outcome.media_type)
        scope, project_name = state_scope(outcome.project_name)

        async with self._session_factory() as session:
            store = SourcePriorityStore(session)
            if project_config.is_active:
                config = project_config
            else:
                config = (await store.read_global_configs())[outcome.media_type]
                scope, project_name = state_scope(None)
            if not config.is_active:
                return
            previous_index = (
                await store.read_state(scope=scope, project_name=project_name, media_type=outcome.media_type)
            ).active_index
            new_index, _quota, _network = await store.apply_outcome(
                scope=scope,
                project_name=project_name,
                media_type=outcome.media_type,
                entry_count=len(config.entries),
                quota_exhausted=outcome.quota_exhausted,
                network_unreachable=outcome.network_unreachable,
                succeeded=outcome.succeeded,
            )
            await session.commit()
            if new_index != previous_index and self._on_source_switched is not None:
                # 当前源变了：排队中的任务记的还是入队时的旧 provider，不清掉就会继续按旧源排队。
                # 项目层配置只清本项目；回落到全局配置时清所有项目（同一份全局列表驱动它们）。
                try:
                    await self._on_source_switched(
                        outcome.media_type, None if scope == "global" else outcome.project_name
                    )
                except Exception:
                    logger.warning(
                        "多源优先级切源回调失败 media=%s scope=%s",
                        outcome.media_type,
                        scope,
                        exc_info=True,
                    )


async def _load_project(project_name: str) -> dict | None:
    """读项目快照；读不了按没有项目配置处理（回退全局）。"""
    import asyncio

    def _read() -> dict | None:
        try:
            return get_project_manager().load_project(project_name)
        except (OSError, ValueError):
            return None

    return await asyncio.to_thread(_read)
