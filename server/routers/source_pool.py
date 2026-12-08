"""视频汇总源 API：CRUD 汇总源与其成员。

汇总源对外以虚拟 provider ``pool-<id>`` 出现，可像普通供应商一样被默认视频模型、i2v/r2v 桶与多源优先级
列表引用；具体成员由 worker 认领任务时按容量分配（见 ADR 0123）。

成员只允许指向已配置的视频模型：写入时逐个校验「供应商存在、模型存在、启用、媒体类型为 video」，避免
存进一个永远不会被分配的空引用。写入后 reload worker 的容量与池表，让分配立即看到新配置。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from lib.catalog import query as catalog
from lib.config.registry import PROVIDER_REGISTRY
from lib.config.source_pool import make_pool_provider_id
from lib.custom_provider import is_custom_provider, parse_provider_id
from lib.db import get_async_session
from lib.db.base import dt_to_iso
from lib.db.models.source_pool import VideoSourcePool
from lib.db.repositories.custom_provider_repo import CustomProviderRepository
from lib.db.repositories.source_pool_repo import SourcePoolRepository
from lib.infra.api_errors import BadRequestError, NotFoundError

router = APIRouter(tags=["视频汇总源"])


class PoolMemberPayload(BaseModel):
    provider_id: str
    model_id: str


class PoolPayload(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    # 统一模型名：候选下拉与默认模型页展示用；空则回退池名。虚拟 model_id 固定 aggregate。
    model_name: str | None = Field(default=None, max_length=128)
    # 能力参考成员：空则取 position=0 的首个成员。
    capability_provider_id: str | None = None
    capability_model_id: str | None = None
    # 池自己的能力覆盖（稀疏）：参考成员只提供原值，用户可在其上整维覆盖。
    capability_overrides: dict[str, object] | None = None
    enabled: bool = True
    members: list[PoolMemberPayload] = Field(default_factory=list)


class PoolMemberView(BaseModel):
    position: int
    provider_id: str
    model_id: str


class PoolView(BaseModel):
    id: int
    provider_id: str
    name: str
    model_name: str | None
    capability_provider_id: str | None
    capability_model_id: str | None
    capability_overrides: dict[str, object] | None
    enabled: bool
    members: list[PoolMemberView]


async def _reload_worker_pools(request: Request) -> None:
    """池配置写入后刷新 worker 的内存池表，让分配立即看到新成员。

    worker 的 ``PoolTable`` 只在 ``reload_limits`` 时装载（``_expand_pool_task`` 只读内存、不查库），
    增删改池后不 reload，被删的成员会继续留在内存里被分配。与 ``custom_providers`` / ``providers``
    的失效入口同口径：清 backend 缓存 + reload worker。
    """
    from server.services.tasks.generation_context import invalidate_backend_cache

    invalidate_backend_cache()
    worker = getattr(request.app.state, "generation_worker", None)
    if worker:
        await worker.reload_limits()


async def _validate_member(session: AsyncSession, provider_id: str, model_id: str) -> None:
    """成员必须指向已配置、启用、媒体类型为 video 的模型；否则 400。"""
    if not provider_id or not model_id:
        raise BadRequestError("pool_member_invalid")
    if is_custom_provider(provider_id):
        try:
            db_pid = parse_provider_id(provider_id)
        except ValueError as exc:
            raise BadRequestError("pool_member_invalid") from exc
        model = await CustomProviderRepository(session).get_model_by_ids(db_pid, model_id)
        if model is None or not model.is_enabled:
            raise BadRequestError("pool_member_not_found", provider=provider_id, model=model_id)
        # 自定义模型的媒体类型由端点定义决定，目录查询会返回其 media_type。
        info = catalog.get_model(provider_id, model_id)
        if info is not None and info.media_type != "video":
            raise BadRequestError("pool_member_not_video", provider=provider_id, model=model_id)
        return
    if provider_id not in PROVIDER_REGISTRY:
        raise BadRequestError("pool_member_unknown_provider", provider=provider_id)
    info = catalog.get_model(provider_id, model_id)
    if info is None:
        raise BadRequestError("pool_member_not_found", provider=provider_id, model=model_id)
    if info.media_type != "video":
        raise BadRequestError("pool_member_not_video", provider=provider_id, model=model_id)


async def _view(
    repo: SourcePoolRepository,
    pool: VideoSourcePool,
) -> PoolView:
    members = await repo.list_members(pool.id)
    return PoolView(
        id=pool.id,
        provider_id=make_pool_provider_id(pool.id),
        name=pool.name,
        model_name=pool.model_name,
        capability_provider_id=pool.capability_provider_id,
        capability_model_id=pool.capability_model_id,
        capability_overrides=pool.capability_overrides if isinstance(pool.capability_overrides, dict) else None,
        enabled=pool.enabled,
        members=[PoolMemberView(position=m.position, provider_id=m.provider_id, model_id=m.model_id) for m in members],
    )


async def _validate_capability_member(session: AsyncSession, body: PoolPayload) -> None:
    """能力参考成员若显式给出，须是已配置的视频模型（与成员同一校验），否则 400。"""
    if body.capability_provider_id is None and body.capability_model_id is None:
        return
    if not body.capability_provider_id or not body.capability_model_id:
        raise BadRequestError("pool_capability_member_invalid")
    await _validate_member(session, body.capability_provider_id, body.capability_model_id)


@router.get("/system/source-pools")
async def list_source_pools(session: AsyncSession = Depends(get_async_session)) -> list[PoolView]:
    repo = SourcePoolRepository(session)
    pools = await repo.list_pools()
    return [await _view(repo, p) for p in pools]


@router.post("/system/source-pools")
async def create_source_pool(
    body: PoolPayload, request: Request, session: AsyncSession = Depends(get_async_session)
) -> PoolView:
    for member in body.members:
        await _validate_member(session, member.provider_id, member.model_id)
    await _validate_capability_member(session, body)
    repo = SourcePoolRepository(session)
    pool = await repo.create_pool(
        name=body.name,
        model_name=body.model_name,
        capability_provider_id=body.capability_provider_id,
        capability_model_id=body.capability_model_id,
        capability_overrides=body.capability_overrides,
        enabled=body.enabled,
    )
    await repo.replace_members(pool.id, [(m.provider_id, m.model_id) for m in body.members])
    await session.commit()
    await _reload_worker_pools(request)
    return await _view(repo, pool)


@router.put("/system/source-pools/{pool_id}")
async def update_source_pool(
    pool_id: int, body: PoolPayload, request: Request, session: AsyncSession = Depends(get_async_session)
) -> PoolView:
    for member in body.members:
        await _validate_member(session, member.provider_id, member.model_id)
    await _validate_capability_member(session, body)
    repo = SourcePoolRepository(session)
    pool = await repo.get_pool(pool_id)
    if pool is None:
        raise NotFoundError("source_pool_not_found", pool_id=pool_id)
    pool.name = body.name
    pool.model_name = body.model_name
    pool.capability_provider_id = body.capability_provider_id
    pool.capability_model_id = body.capability_model_id
    pool.capability_overrides = body.capability_overrides
    pool.enabled = body.enabled
    await repo.replace_members(pool_id, [(m.provider_id, m.model_id) for m in body.members])
    await session.commit()
    await _reload_worker_pools(request)
    return await _view(repo, pool)


@router.delete("/system/source-pools/{pool_id}")
async def delete_source_pool(
    pool_id: int, request: Request, session: AsyncSession = Depends(get_async_session)
) -> dict[str, bool]:
    repo = SourcePoolRepository(session)
    pool = await repo.get_pool(pool_id)
    if pool is None:
        raise NotFoundError("source_pool_not_found", pool_id=pool_id)
    await repo.delete_pool(pool_id)
    await session.commit()
    await _reload_worker_pools(request)
    return {"deleted": True}


class PoolCapabilityView(BaseModel):
    """池的「这个来源支持的参数」视图：与原值、池覆盖、生效值。形状对齐前端 ProviderModelCapabilities。"""

    media_type: str = "video"
    editable: list[str]
    displayed: list[str]
    base: dict[str, object]
    overrides: dict[str, object]
    effective: dict[str, object]


@router.get("/system/source-pools/{pool_id}/capabilities", response_model=PoolCapabilityView)
async def get_source_pool_capabilities(
    pool_id: int, session: AsyncSession = Depends(get_async_session)
) -> PoolCapabilityView:
    """池自己的能力视图：``base`` 是参考成员解析出的原值，``overrides`` 是池的整维覆盖，
    ``effective`` 是叠加后的生效值。前端据此渲染能力编辑器，语义与自定义供应商模型一致。"""
    from lib.config.resolver import ConfigResolver
    from lib.custom_provider.capability_view import (
        CHANNEL_FACT_OVERRIDE_KEYS,
        OVERRIDE_KEY_ORDER,
        overridable_keys,
    )
    from lib.db import async_session_factory

    def _order(keys: set[str] | frozenset[str]) -> list[str]:
        return [key for key in OVERRIDE_KEY_ORDER if key in keys]

    repo = SourcePoolRepository(session)
    pool = await repo.get_pool(pool_id)
    if pool is None:
        raise NotFoundError("source_pool_not_found", pool_id=pool_id)
    spec = await repo.capability_spec(pool_id)
    if spec is None:
        raise BadRequestError("source_pool_no_members")
    (ref_provider_id, ref_model_id), raw_overrides = spec

    # 参考成员解析出的能力即池的原值（不含池覆盖，故直接解析参考成员身份，不走池身份）。
    resolver = ConfigResolver(async_session_factory, _bound_session=session)
    caps = await resolver.video_capabilities_for_model(ref_provider_id, ref_model_id, None, generation_type="i2v")
    base: dict[str, object] = {
        "durations": list(caps.get("supported_durations") or []),
        "resolutions": caps.get("resolutions"),
        "duration_constraints": caps.get("duration_constraints"),
    }
    for key in CHANNEL_FACT_OVERRIDE_KEYS:
        if key in caps:
            base[key] = caps[key]
    # 音轨形态按两条执行路径各自取参考成员的值（同一模型两条路径可以不同）。
    # 参考成员没有音轨信号时按「假定有声、开关可控」显示，与自定义供应商能力视图同口径。
    base["audio_track"] = (
        await resolver.video_audio_track(ref_provider_id, ref_model_id, generation_type="i2v")
    ) or "controllable"
    base["reference_route_audio_track"] = (
        await resolver.video_audio_track(ref_provider_id, ref_model_id, generation_type="r2v")
    ) or "controllable"

    editable = _order(overridable_keys("video"))
    overrides = dict(raw_overrides)
    return PoolCapabilityView(
        media_type="video",
        editable=editable,
        displayed=_order({*editable, *base}),
        base=base,
        overrides=overrides,
        effective={**base, **overrides},
    )


class PoolTaskView(BaseModel):
    """一条经汇总源分配的任务在监控页的投影：池 → 真实成员 → 调用聚合。"""

    task_id: str
    project_name: str
    task_type: str
    resource_id: str
    source_pool_id: int
    pool_name: str | None = None
    # 实际执行的供应商（池展开后的真实成员）与其模型。
    provider_id: str | None = None
    model_id: str | None = None
    status: str
    error_message: str | None = None
    queued_at: str
    started_at: str | None = None
    finished_at: str | None = None
    # 该任务在供应商侧的实际调用：次数、成功、失败、最近一次调用结束时刻。
    call_count: int = 0
    success_count: int = 0
    failed_count: int = 0
    last_call_finished_at: str | None = None


class PoolTaskPage(BaseModel):
    items: list[PoolTaskView]
    total: int
    page: int
    page_size: int


@router.get("/system/source-pools/monitor", response_model=PoolTaskPage)
async def monitor_source_pool_tasks(
    session: AsyncSession = Depends(get_async_session),
    pool_id: int | None = Query(None, description="只看某个池；缺省看全部池"),
    status: str | None = Query(None, description="任务状态 (queued/running/succeeded/failed/cancelled)"),
    project_name: str | None = Query(None, description="项目名筛选"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
) -> PoolTaskPage:
    """汇总源监控：列出经池分配的任务，带池名、真实成员与调用情况。

    数据来自 ``tasks.source_pool_id``（池展开时补记的归属）与 ``api_calls``（按 ``task_id`` 聚合）。
    回答「哪个任务分到了哪个池、落到哪个真实源、调了几次、成没成、耗时多少」。
    """
    repo = SourcePoolRepository(session)
    result = await repo.list_pool_tasks(
        pool_id=pool_id, status=status, project_name=project_name, page=page, page_size=page_size
    )
    return PoolTaskPage(
        items=[_pool_task_view(item) for item in result["items"]],
        total=result["total"],
        page=result["page"],
        page_size=result["page_size"],
    )


class PoolMemberAvailabilityView(BaseModel):
    """池成员的当天可用态：三个 streak 与「是否已被判为不可用」。

    不可用是额度/网络/限流任一达到各自阈值的结果；``unavailable_reason`` 给出命中的维度，
    供前端在监控页标出「为什么这个成员今天没被分配」并决定是否手动恢复。
    """

    provider_id: str
    quota_streak: int
    network_streak: int
    rate_limit_streak: int
    available: bool
    unavailable_reason: str | None = None
    # 是否被用户手动「今日停用」。与自动检测的不可用并列，前端据此显示不同的操作（恢复）。
    manually_disabled: bool = False


def _availability_reason(quota_streak: int, network_streak: int, rate_limit_streak: int) -> str | None:
    """命中的不可用维度（额度优先于限流优先于网络），未命中返回 None。"""
    from lib.config.source_pool import (
        NETWORK_STREAK_THRESHOLD,
        QUOTA_STREAK_THRESHOLD,
        RATE_LIMIT_STREAK_THRESHOLD,
    )

    if quota_streak >= QUOTA_STREAK_THRESHOLD:
        return "quota"
    if rate_limit_streak >= RATE_LIMIT_STREAK_THRESHOLD:
        return "rate_limit"
    if network_streak >= NETWORK_STREAK_THRESHOLD:
        return "network"
    return None


@router.get("/system/source-pools/{pool_id}/availability", response_model=list[PoolMemberAvailabilityView])
async def get_pool_availability(
    pool_id: int, session: AsyncSession = Depends(get_async_session)
) -> list[PoolMemberAvailabilityView]:
    """列出该池每个成员当天的可用态。读 ``provider_availability_state``（媒体类型固定 video）。"""
    from lib.config.source_pool import is_member_unavailable

    repo = SourcePoolRepository(session)
    pool = await repo.get_pool(pool_id)
    if pool is None:
        raise NotFoundError("source_pool_not_found", pool_id=pool_id)
    members = await repo.list_members(pool_id)
    rows = {row.provider_id: row for row in await repo.list_availability("video")}
    views: list[PoolMemberAvailabilityView] = []
    for member in members:
        row = rows.get(member.provider_id)
        quota = row.quota_streak if row is not None else 0
        network = row.network_streak if row is not None else 0
        rate = row.rate_limit_streak if row is not None else 0
        manual = row.manually_disabled if row is not None else False
        views.append(
            PoolMemberAvailabilityView(
                provider_id=member.provider_id,
                quota_streak=quota,
                network_streak=network,
                rate_limit_streak=rate,
                available=not is_member_unavailable(
                    quota_streak=quota,
                    network_streak=network,
                    rate_limit_streak=rate,
                    manually_disabled=manual,
                ),
                unavailable_reason="manual" if manual else _availability_reason(quota, network, rate),
                manually_disabled=manual,
            )
        )
    return views


@router.post("/system/source-pools/{pool_id}/availability/{provider_id}/reset")
async def reset_pool_member_availability(
    pool_id: int,
    provider_id: str,
    request: Request,
    session: AsyncSession = Depends(get_async_session),
) -> dict[str, bool]:
    """手动把某成员的当天可用态清零（额度/网络/限流 streak 全归零），让被限流或额度标记的源
    立即重新参与分配——限流解除后不必等到次日重置。清库后 reload worker 内存池表使生效。"""
    repo = SourcePoolRepository(session)
    pool = await repo.get_pool(pool_id)
    if pool is None:
        raise NotFoundError("source_pool_not_found", pool_id=pool_id)
    cleared = await repo.clear_availability(provider_id=provider_id, media_type="video")
    await session.commit()
    await _reload_worker_pools(request)
    return {"reset": cleared}


@router.post("/system/source-pools/{pool_id}/availability/{provider_id}/disable")
async def disable_pool_member_availability(
    pool_id: int,
    provider_id: str,
    request: Request,
    session: AsyncSession = Depends(get_async_session),
) -> dict[str, bool]:
    """手动「今日停用」某成员：自动检测未达阈值、但用户发现实际限流时，亲手把它标为当天不再分配。

    与每日重置同一套当天语义——北京零点自动清除标记，次日恢复分配；也可随时点「恢复」提前解禁。
    停用后 reload worker 内存池表，下一次分配立即跳过它。
    """
    from lib.config.source_priority import beijing_today

    repo = SourcePoolRepository(session)
    pool = await repo.get_pool(pool_id)
    if pool is None:
        raise NotFoundError("source_pool_not_found", pool_id=pool_id)
    await repo.set_manually_disabled(
        provider_id=provider_id, media_type="video", disabled=True, today=beijing_today()
    )
    await session.commit()
    await _reload_worker_pools(request)
    return {"disabled": True}


def _pool_task_view(item: dict) -> PoolTaskView:
    return PoolTaskView(
        task_id=item["task_id"],
        project_name=item["project_name"],
        task_type=item["task_type"],
        resource_id=item["resource_id"],
        source_pool_id=item["source_pool_id"],
        pool_name=item["pool_name"],
        provider_id=item["provider_id"],
        model_id=item["model_id"],
        status=item["status"],
        error_message=item["error_message"],
        queued_at=dt_to_iso(item["queued_at"]) or "",
        started_at=dt_to_iso(item["started_at"]),
        finished_at=dt_to_iso(item["finished_at"]),
        call_count=item["call_count"],
        success_count=item["success_count"],
        failed_count=item["failed_count"],
        last_call_finished_at=dt_to_iso(item["last_call_finished_at"]),
    )
