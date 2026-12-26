"""产物时新性判定。

在不写盘的前提下回答「磁盘上这份产物是否仍等于规范状态应有的那份」，
以及由此派生的剧集身份解析与可用性分类。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Protocol, cast

from lib.artifacts.artifact_manifest import (
    ArtifactBasis,
    ArtifactComparison,
    ArtifactKey,
    ArtifactKind,
    ArtifactManifest,
    ArtifactManifestEntry,
    ArtifactManifestError,
    ArtifactObservation,
    ArtifactStatus,
    ProjectArtifactManifestAdapter,
)
from lib.artifacts.artifact_planner import SharedVersionMetadata, TargetStatePlanner, episode_scope_for_key
from lib.artifacts.typed_media_basis_cache import (
    TypedMediaBasisCache,
    eligible_typed_media_item,
    shared_typed_media_basis_cache,
    video_basis_base_key,
    video_basis_candidate_paths,
    video_basis_image_tokens,
)
from lib.project.project_migration_failure import ProjectMigrationError
from lib.project.project_schema import (
    CURRENT_PROJECT_SCHEMA_VERSION,
    parse_project_schema_version,
    project_schema_is_current,
)

_TYPED_BASIS_CACHE_MISS = object()
"""跨签名目标依据缓存未命中的哨兵（区别于缓存里合法存下的 ``None``）。"""


def reset_typed_media_basis_cache_for_tests() -> None:
    """清空跨项目签名的视频目标依据缓存（测试隔离用）。"""

    shared_typed_media_basis_cache().clear()


def read_artifact_content_digest(
    adapter: ProjectArtifactManifestAdapter,
    artifact_path: str,
    *,
    chunk_observer: Callable[[bytes], None] | None = None,
) -> str:
    """Hash one safely admitted formal path without requiring an active Manifest."""

    observation = adapter.inspect_artifact_content(artifact_path, chunk_observer=chunk_observer)
    if observation.blocker is not None:
        raise ArtifactManifestError(observation.blocker.detail)
    if not observation.present:
        raise ValueError(f"formal artifact input is no longer registered: {observation.artifact_path}")
    if observation.content_digest is None:
        raise ArtifactManifestError(f"formal artifact input has no content digest: {observation.artifact_path}")
    return observation.content_digest


def read_artifact_content_snapshot(
    adapter: ProjectArtifactManifestAdapter,
    artifact_path: str,
) -> tuple[bytes, str]:
    """Read one safely admitted artifact and its digest from one descriptor."""

    observation = adapter.inspect_artifact_snapshot(artifact_path)
    if observation.blocker is not None:
        raise ArtifactManifestError(observation.blocker.detail)
    if not observation.present:
        raise ValueError(f"formal artifact input is no longer registered: {observation.artifact_path}")
    if observation.content_bytes is None or observation.content_digest is None:
        raise ArtifactManifestError(f"formal artifact input has no content snapshot: {observation.artifact_path}")
    return observation.content_bytes, observation.content_digest


def decode_script_content_snapshot(content: bytes, artifact_path: str) -> dict[str, Any]:
    """Decode the exact script bytes used to establish a formal input claim."""

    from lib.script.reference_video.duration_migration import migrate_script_unit_durations

    try:
        script = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"episode script is not valid UTF-8 JSON: {artifact_path}") from exc
    if not isinstance(script, dict):
        raise ValueError(f"episode script must contain an object: {artifact_path}")
    migrate_script_unit_durations(script)
    return script


class ArtifactComparer(Protocol):
    """一件产物的可用性判定入口：完整时新性比对与只看登记的轻量判定共用。"""

    def compare(self, key: ArtifactKey, *, artifact_path: str) -> ArtifactComparison: ...


class RegisteredArtifactResolver:
    """只按「清单已登记且文件在场」判定产物，不重建规范状态。

    与 ``ArtifactCurrencyResolver`` 的差别是不回答「是否比当前内容旧」：清单一次读入
    内存，每件产物只做一次路径准入检查（在场探针只读一个字节），不哈希产物内容、
    不构造目标态规划。
    因此它只会返回 current / missing / blocked，登记在案的过期产物一律按 current 报告。
    适用于项目列表这类只需要「有几件可用」的广度视图；工作台的决策仍走完整比对。
    """

    def __init__(self, project_dir: Path, project: Mapping[str, Any]) -> None:
        if not project_schema_is_current(project):
            raise ProjectMigrationError("Artifact Manifest is not activated for this project schema")
        self._adapter = ProjectArtifactManifestAdapter(Path(project_dir).resolve(strict=True))
        self._entries = self._adapter.snapshot_entries()

    def compare(self, key: ArtifactKey, *, artifact_path: str) -> ArtifactComparison:
        observation = self._adapter.inspect_artifact(artifact_path)
        if observation.blocker is not None:
            return ArtifactComparison(
                status=ArtifactStatus.BLOCKED,
                artifact_path=observation.artifact_path,
                blocker=observation.blocker,
            )
        if not observation.present:
            return ArtifactComparison(status=ArtifactStatus.MISSING, artifact_path=observation.artifact_path)
        entry = self._entries.get(key)
        if entry is None or entry.artifact_path != observation.artifact_path:
            return ArtifactComparison(status=ArtifactStatus.MISSING, artifact_path=observation.artifact_path)
        return ArtifactComparison(status=ArtifactStatus.CURRENT, artifact_path=observation.artifact_path)


class ArtifactComparisonCache:
    """进程级、按项目签名失效的产物比对结果缓存。

    产物比对是详情页最贵的重复：摘要投影、制作状态、资产图状态、费用估算各自构造 resolver，
    对同一批正式文件各做一遍比对（单次逐件比对在真实项目上达数秒到十几秒）。它们比对的是同一
    份「这份产物现在是什么状态」，只是各请求互不知情。此缓存把 ``(产物键, 正式路径) -> 比对
    结果`` 复用起来，签名变化即整体失效。

    只存比对结果（frozen dataclass，含状态与 blocker），约几十 KB/项目；不存 resolver——它内部
    的视频基线可达数百 MB。构造时绑定一份签名，读写都校验，避免把旧签名的结果当作新结果返回。
    """

    def __init__(self, signature: tuple[tuple[str, int, int], ...]) -> None:
        self._signature = signature
        self._entries: dict[tuple[ArtifactKey, str], ArtifactComparison] = {}

    @property
    def signature(self) -> tuple[tuple[str, int, int], ...]:
        return self._signature

    def get(self, key: ArtifactKey, artifact_path: str) -> ArtifactComparison | None:
        return self._entries.get((key, artifact_path))

    def put(self, key: ArtifactKey, artifact_path: str, comparison: ArtifactComparison) -> None:
        self._entries[(key, artifact_path)] = comparison


class ArtifactCurrencyResolver:
    """Side-effect-free runtime comparison against canonical target state.

    A resolver is request-scoped: it reads the Manifest once on construction and
    answers every comparison from that snapshot, so a Manifest replaced mid-request
    does not change this request's answers.
    """

    def __init__(
        self,
        project_dir: Path,
        *,
        comparison_cache: ArtifactComparisonCache | None = None,
        typed_basis_cache: TypedMediaBasisCache | None = None,
    ) -> None:
        self._project_dir = Path(project_dir).resolve()
        # 跨项目签名的视频目标依据缓存：按单件视频自身输入指纹命中，与上面的整项目签名缓存互补。
        # 显式传 typed_basis_cache=None 的调用方可通过 use_shared_typed_basis_cache=False 关闭。
        self._typed_basis_cache = shared_typed_media_basis_cache() if typed_basis_cache is None else typed_basis_cache
        self._project_sha256: str | None = None
        # 可选的跨请求共享比对缓存：命中即跳过该件产物的全部比对（观察、基线重建、清单比对）。
        # 未注入时保持原有「每次请求各自比对」的行为。
        self._comparison_cache = comparison_cache
        self._shared_versions = SharedVersionMetadata()
        root_planner = TargetStatePlanner(project_dir, shared_versions=self._shared_versions)
        if not project_schema_is_current(root_planner.project):
            raise ProjectMigrationError("Artifact Manifest is not activated for this project schema")
        # One Manifest snapshot serves every admission and comparison of this
        # resolver, read even when a workflow phase has no artifacts to compare: a
        # corrupt active manifest is a blocker, never an empty target state or
        # permission to fall back to filesystem existence.
        self.manifest_snapshot = root_planner.adapter.read_snapshot()
        root_planner.manifest_snapshot = self.manifest_snapshot
        self._observations: dict[str, ArtifactObservation] = {}
        root_planner.shared_observations = self._observations
        self._project_bytes = root_planner.project_bytes
        self._planners: dict[int | None, TargetStatePlanner] = {None: root_planner}
        self._adapter = root_planner.adapter
        self._manifest = ArtifactManifest(self._adapter)

    def _planner_for(self, key: ArtifactKey) -> TargetStatePlanner:
        scope = episode_scope_for_key(key)
        planner = self._planners.get(scope)
        if planner is None:
            planner = TargetStatePlanner(
                self._project_dir,
                episode_scope=scope,
                project_bytes=self._project_bytes,
                shared_versions=self._shared_versions,
                manifest_snapshot=self.manifest_snapshot,
                shared_observations=self._observations,
            )
            self._planners[scope] = planner
        return planner

    def compare(self, key: ArtifactKey, *, artifact_path: str) -> ArtifactComparison:
        if self._comparison_cache is not None:
            cached = self._comparison_cache.get(key, artifact_path)
            if cached is not None:
                return cached
        # Admission precedes basis reconstruction.  An unclaimed or unsafe
        # formal path is not an input to the planner, so malformed orphan files
        # cannot block the workflow that is responsible for replacing them.
        #
        # A formal file is opened once per request: admission, the final
        # comparison and the planners' media proof share one observation.  A
        # proof that has to reread the file replaces it with what it saw, so the
        # final comparison does not trust the admission-time observation.
        entries = self.manifest_snapshot.entries
        admission = self._manifest.compare_observed_entry(
            key, observation=self._observe(artifact_path), expected=None, entries=entries
        )
        if admission.status in {ArtifactStatus.MISSING, ArtifactStatus.BLOCKED}:
            if self._comparison_cache is not None:
                self._comparison_cache.put(key, artifact_path, admission)
            return admission
        expected = self._resolve_typed_video_expected(key, artifact_path)
        if expected is _TYPED_BASIS_CACHE_MISS:
            expected = self._planner_for(key).resolve_key(key)
        comparison = self._manifest.compare_observed_entry(
            key, observation=self._observe(artifact_path), expected=expected, entries=entries
        )
        if self._comparison_cache is not None:
            self._comparison_cache.put(key, artifact_path, comparison)
        return comparison

    def _resolve_typed_video_expected(
        self, key: ArtifactKey, artifact_path: str
    ) -> ArtifactManifestEntry | object | None:
        """查跨签名视频目标依据缓存；命中返回目标条目（含 ``None``），未命中或不适用返回哨兵。

        只替代 ``resolve_key`` 里重建目标依据的那一步：正式文件准入、观察与最终清单比对在
        ``compare`` 中每次照常执行。期望条目由当前脚本条目与媒体内容证明算出，与清单其它条目无关。
        """
        if key.kind is not ArtifactKind.EPISODE_VIDEO:
            return _TYPED_BASIS_CACHE_MISS
        episode_number = cast(int, key.components[0])
        resource_id = cast(str, key.components[1])
        planner = self._planner_for(key)
        planner.load_episodes()
        items_info = planner.episode_script_items(episode_number)
        if items_info is None:
            return _TYPED_BASIS_CACHE_MISS
        items, id_field = items_info
        resource_type = "reference_videos" if planner.episode_kind(episode_number) == "video_units" else "videos"
        versions = planner.load_typed_media_versions()
        eligible = eligible_typed_media_item(
            project=planner.project,
            script_items=items,
            id_field=id_field,
            resource_id=resource_id,
            artifact_path=artifact_path,
            versions=versions,
            resource_type=resource_type,
        )
        if eligible is None:
            return _TYPED_BASIS_CACHE_MISS
        item, record = eligible
        artifact_digest = planner.registered_media_digest_for(key, artifact_path)
        project_key = str(self._project_dir)
        # project_bytes 在同一次 resolver 内共享且规划期不变，sha256 只在首次用到时算一次。
        if self._project_sha256 is None:
            self._project_sha256 = hashlib.sha256(planner.project_bytes_snapshot).hexdigest()
        base_key = video_basis_base_key(
            project_sha256=self._project_sha256,
            item=item,
            record=record,
            artifact_digest=artifact_digest,
        )
        if base_key is not None:
            # 快路径：基础指纹一致时直接复用缓存记录的候选图片路径列表，省掉正文提及解析。
            cached_paths = self._typed_basis_cache.get_cached_image_paths(project_key, key, base_key)
            if cached_paths is not None and len(cached_paths) >= 2:
                tokens = video_basis_image_tokens(self._project_dir, cached_paths)
                hit, cached_entry = self._typed_basis_cache.get_matching(
                    project_key,
                    key,
                    base_key,
                    image_paths=cached_paths,
                    image_tokens=tokens,
                )
                if hit:
                    return cached_entry

        catalog = planner.reference_catalog_snapshot()
        image_paths = (
            video_basis_candidate_paths(
                project_dir=self._project_dir, project=planner.project, item=item, catalog=catalog
            )
            if base_key is not None
            else None
        )
        snapshot = self._snapshot_for_paths(image_paths)
        expected = planner.resolve_key(key)
        # 规划结束后重取图片指纹：与规划前一致才写入，避免把规划中途文件变动的结果存成稳定结论。
        if base_key is not None and image_paths is not None and snapshot is not None:
            after = self._snapshot_for_paths(image_paths)
            if after is not None and after == snapshot:
                self._typed_basis_cache.put(
                    project_key,
                    key,
                    base_key,
                    image_paths=image_paths,
                    image_tokens=snapshot,
                    entry=expected,
                )
        return expected

    def _snapshot_for_paths(self, image_paths: tuple[str | None, ...] | None) -> tuple[tuple[object, ...], ...] | None:
        if image_paths is None or len(image_paths) < 2:
            return None
        return video_basis_image_tokens(self._project_dir, image_paths)

    def resolve_basis(self, key: ArtifactKey) -> ArtifactBasis | None:
        """Canonical basis of *key* from this resolver's planners; ``None`` when none is derivable."""

        return self._planner_for(key).resolve_basis(key)

    def _observe(self, artifact_path: str) -> ArtifactObservation:
        observation = self._observations.get(artifact_path)
        if observation is None:
            observation = self._observations[artifact_path] = self._adapter.inspect_artifact(artifact_path)
        return observation

    def resolve_usable_entry(self, key: ArtifactKey, *, artifact_path: str) -> ArtifactManifestEntry | None:
        """Return the exact registered entry selected through canonical admission."""

        comparison = self.compare(key, artifact_path=artifact_path)
        if comparison.status is ArtifactStatus.BLOCKED:
            assert comparison.blocker is not None
            raise ArtifactManifestError(comparison.blocker.detail)
        if comparison.status not in {ArtifactStatus.CURRENT, ArtifactStatus.STALE}:
            return None
        entry = self.manifest_snapshot.entries.get(key)
        if entry is None or entry.artifact_path != comparison.artifact_path:
            return None
        return entry

    def compare_frozen_entry(self, key: ArtifactKey, entry: ArtifactManifestEntry) -> ArtifactComparison:
        """Compare the current formal claim with one provider-selected entry."""

        return self._manifest.compare_entry(
            key, artifact_path=entry.artifact_path, expected=entry, entries=self.manifest_snapshot.entries
        )

    def artifact_content_digest(self, artifact_path: str) -> str:
        """Hash one safely admitted formal path for provider-input identity."""

        return read_artifact_content_digest(self._adapter, artifact_path)


def active_artifact_currency_resolver(
    project_dir: Path,
    project: Mapping[str, Any],
    *,
    comparison_cache: ArtifactComparisonCache | None = None,
) -> ArtifactCurrencyResolver:
    """Return the resolver, refusing a project short of the current schema.

    The Manifest is the only reading rule for produced artifacts. A project that
    never reached the current schema has no backfilled claims to read, so it is
    refused with the migration verdict instead of being served from filesystem
    existence.

    ``comparison_cache`` 传入共享比对缓存时，同一签名下已比对过的产物直接复用结果，
    避免资产图状态与摘要/状态各比一遍。
    """

    if not project_schema_is_current(project):
        raise ProjectMigrationError(
            f"project schema v{parse_project_schema_version(project)} did not reach v{CURRENT_PROJECT_SCHEMA_VERSION}",
            file="project.json",
        )
    return ArtifactCurrencyResolver(project_dir, comparison_cache=comparison_cache)


def resolve_artifact_episode(
    *,
    project: Mapping[str, object],
    script: dict[str, Any],
    script_filename: str,
) -> int:
    """Resolve the Manifest episode identity of one bound script.

    A positive identity bound in ``project.json`` is required: the canonical
    filename is valid evidence when the script omits its redundant top-level
    field, but an unbound or unreadable identity is refused rather than guessed.
    """

    from lib.project.project_manager import ProjectManager, resolve_episode_script_binding

    episode = ProjectManager.resolve_episode_from_script(script, script_filename)
    if episode < 1:
        raise ValueError("script episode must be a positive integer")
    if (
        resolve_episode_script_binding(
            project,
            episode,
            script_filename,
            require_indexed=True,
        )
        is None
    ):
        raise ValueError(f"script {script_filename} is not bound to episode {episode} in project.json")
    return episode


def artifact_is_usable(
    resolver: ArtifactCurrencyResolver,
    key: ArtifactKey,
    artifact_path: object,
) -> bool:
    """Classify selection eligibility without treating stale artifacts as missing.

    Only Manifest current/stale entries are usable; a blocked comparison fails
    loud so a damaged sidecar cannot trigger paid regeneration.
    """

    if not isinstance(artifact_path, str) or not artifact_path:
        return False
    comparison = resolver.compare(key, artifact_path=artifact_path)
    if comparison.status is ArtifactStatus.BLOCKED:
        assert comparison.blocker is not None
        raise ArtifactManifestError(comparison.blocker.detail)
    return comparison.status in {ArtifactStatus.CURRENT, ArtifactStatus.STALE}


def resolve_current_artifact_basis(project_dir: Path, key: ArtifactKey) -> ArtifactBasis | None:
    """Resolve canonical evidence for a formal write before its bytes are selected."""

    return TargetStatePlanner(project_dir, episode_scope=episode_scope_for_key(key)).resolve_basis(key)


def resolve_current_artifact_target(
    project_dir: Path,
    key: ArtifactKey,
    *,
    pending_entries: Mapping[ArtifactKey, ArtifactManifestEntry | None] | None = None,
) -> ArtifactManifestEntry | None:
    """Resolve one formal post-commit target without repairing any other key."""

    return TargetStatePlanner(
        project_dir, episode_scope=episode_scope_for_key(key), pending_entries=pending_entries
    ).resolve_key(key)
