"""跨项目签名的视频目标依据缓存。

产物比对的 ``ArtifactComparisonCache`` 绑定全项目文件签名：任何一集、任何一张资产图改动都会把
整桶作废，下一次查询要把未受影响集的目标依据（``build_current_video_artifact_basis``）从零重建一遍。
实际上单件视频的目标依据只由本单元的剧本条目、选中版本记录、候选参考图/分镜图/尾帧的内容、以及正式
媒体文件当前登记的内容指纹决定，与其它集的文件无关。

本缓存按 ``(项目目录, ArtifactKey)`` 存放目标条目，值里附带输入指纹。命中条件是缓存时的指纹与当前
重算的指纹逐字节相等：重算指纹只读内存里已解析的字节与按 stat 缓存的内容摘要，不重建目标依据。
为保证安全，指纹在计算前后各取一次，仅当两者一致（规划期间输入未变）才写入；正式文件的准入观察与
最终清单比对不在缓存内，调用方每次照常执行。

仅覆盖 ``episode-video``，且限定在输入已完全枚举的分支：schema >= 16、非参考音频角色绑定、非手动
上传选中版本、非 ``needs_replan``。其余情况一律返回 ``None``，走原有全量规划路径。
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lib.artifacts.artifact_manifest import (
    ArtifactKey,
    ArtifactManifestEntry,
)
from lib.artifacts.version_manager import selected_manual_upload_snapshot
from lib.infra.content_digest import canonical_json_digest, sha256_file_with_size
from lib.material.work_files import absent_work_file_digest
from lib.project.project_schema import parse_project_schema_version
from lib.project.resource_paths import resource_relative_path
from lib.references.reference_catalog import ReferenceCatalog
from lib.script.reference_video.request_projection import (
    resolve_reference_assets,
    unit_reference_declarations,
)
from lib.script.storyboard_sequence import resolve_storyboard_image_ref
from lib.speech.character_voice import character_voice_binding

#: 全进程共享的缓存条目上限。每条存一个指纹元组与一个目标条目（约 1.5KB），16384 条约 25MB。
TYPED_MEDIA_BASIS_CACHE_CAPACITY = 16384

#: 无候选文件时用于区分「未声明」与「声明了但文件不在场」的哨兵标记。
_ABSENT_TOKEN = "absent"
_REMOTE_TOKEN_PREFIX = "remote:"


@dataclass(frozen=True, slots=True)
class _CachedTypedBasis:
    base_key: tuple[str, str, str, str]
    image_paths: tuple[str | None, ...]
    image_tokens: tuple[tuple[object, ...], ...]
    entry: ArtifactManifestEntry | None


class TypedMediaBasisCache:
    """线程安全、按条目数有界 LRU 的视频目标依据缓存。

    查找分两段：先比内存字节算出的 ``base_key``（项目、单元、版本记录、正式媒体摘要），一致时才用
    缓存里记下的候选图片路径列表去取图片内容摘要。候选路径展开是纯内存函数，输入（``project`` 与
    单元 ``item``）已含在 ``base_key`` 内，因此 ``base_key`` 相同时候选路径列表必然相同。
    """

    def __init__(self, capacity: int = TYPED_MEDIA_BASIS_CACHE_CAPACITY) -> None:
        self._capacity = capacity
        self._entries: OrderedDict[tuple[str, ArtifactKey], _CachedTypedBasis] = OrderedDict()
        self._lock = threading.Lock()

    def get_cached_image_paths(
        self, project_key: str, key: ArtifactKey, base_key: tuple[str, str, str, str]
    ) -> tuple[str | None, ...] | None:
        cache_key = (project_key, key)
        with self._lock:
            cached = self._entries.get(cache_key)
            if cached is None or cached.base_key != base_key:
                return None
            self._entries.move_to_end(cache_key)
            return cached.image_paths

    def get_matching(
        self,
        project_key: str,
        key: ArtifactKey,
        base_key: tuple[str, str, str, str],
        *,
        image_paths: tuple[str | None, ...],
        image_tokens: tuple[tuple[object, ...], ...],
    ) -> tuple[bool, ArtifactManifestEntry | None]:
        cache_key = (project_key, key)
        with self._lock:
            cached = self._entries.get(cache_key)
            if cached is None or cached.base_key != base_key or cached.image_paths != image_paths:
                return False, None
            if cached.image_tokens != image_tokens:
                return False, None
            self._entries.move_to_end(cache_key)
            return True, cached.entry

    def put(
        self,
        project_key: str,
        key: ArtifactKey,
        base_key: tuple[str, str, str, str],
        *,
        image_paths: tuple[str | None, ...],
        image_tokens: tuple[tuple[object, ...], ...],
        entry: ArtifactManifestEntry | None,
    ) -> None:
        cache_key = (project_key, key)
        with self._lock:
            self._entries[cache_key] = _CachedTypedBasis(base_key, image_paths, image_tokens, entry)
            self._entries.move_to_end(cache_key)
            while len(self._entries) > self._capacity:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


_SHARED_TYPED_MEDIA_BASIS_CACHE = TypedMediaBasisCache()


def shared_typed_media_basis_cache() -> TypedMediaBasisCache:
    """进程级共享的视频目标依据缓存：跨请求、跨项目签名保留，由各产物自身输入指纹担保失效。"""
    return _SHARED_TYPED_MEDIA_BASIS_CACHE


def reset_typed_media_basis_cache_for_tests() -> None:
    """测试隔离用：清空共享的视频目标依据缓存，不改变生产行为。"""
    _SHARED_TYPED_MEDIA_BASIS_CACHE.clear()


def _file_token(project_dir: Path, raw_path: str | Path | None) -> tuple[object, ...]:
    """单张候选图片的指纹：相对路径 + 内容摘要（不在场/远端取回记录也区分）。"""
    if raw_path is None:
        return (_ABSENT_TOKEN,)
    path = Path(raw_path)
    try:
        digest = sha256_file_with_size(path)[0]
        return (str(path), digest)
    except FileNotFoundError:
        try:
            relative = path.resolve(strict=False).relative_to(project_dir.resolve(strict=True)).as_posix()
        except (OSError, ValueError):
            return (_ABSENT_TOKEN,)
        remote_digest = absent_work_file_digest(project_dir, relative)
        if remote_digest is not None:
            return (_REMOTE_TOKEN_PREFIX + relative, remote_digest)
        return (_ABSENT_TOKEN,)
    except OSError:
        return ("unreadable", str(path))


def _storyboard_candidate_path(project_dir: Path, item: Mapping[str, Any]) -> str | Path | None:
    assets = item.get("generated_assets")
    if not isinstance(assets, Mapping):
        return None
    raw = assets.get("storyboard_image")
    return resolve_storyboard_image_ref(project_dir, raw)


def _end_frame_candidate_path(project_dir: Path, item: Mapping[str, Any]) -> str | None:
    raw = item.get("end_frame_image")
    if raw in (None, "") or not isinstance(raw, str):
        return None
    normalized = raw.strip().replace("\\", "/")
    relative = normalized if "/" in normalized else f"end_frames/{normalized}"
    return project_dir / relative


def video_basis_base_key(
    *,
    project_sha256: str,
    item: Mapping[str, Any],
    record: Mapping[str, Any] | None,
    artifact_digest: str | None,
) -> tuple[str, str, str, str] | None:
    """纯内存部分的基础指纹：项目、单元、版本记录与正式媒体内容摘要；不完整时返回 ``None``。"""
    if record is None or artifact_digest is None:
        return None
    try:
        item_digest = canonical_json_digest(item, allow_nan=False)
        record_digest = canonical_json_digest(record, allow_nan=False)
    except (TypeError, ValueError):
        return None
    return (
        project_sha256,
        item_digest,
        record_digest,
        artifact_digest,
    )


def video_basis_candidate_paths(
    *,
    project_dir: Path,
    project: Mapping[str, Any],
    item: Mapping[str, Any],
    catalog: ReferenceCatalog,
) -> tuple[str | None, ...] | None:
    """枚举 basis 构建会读取的全部候选图片路径（参考图、分镜图、尾帧），与 basis 构建同函数。"""
    try:
        declared = unit_reference_declarations(dict(project), dict(item), catalog=catalog)
        candidates = resolve_reference_assets(
            dict(project), project_dir, dict(item), declared=declared, catalog=catalog
        )
        return tuple(
            [str(asset.path) for asset in candidates]
            + [
                str(p) if (p := _storyboard_candidate_path(project_dir, item)) is not None else None,
                str(p) if (p := _end_frame_candidate_path(project_dir, item)) is not None else None,
            ]
        )
    except (KeyError, OSError, TypeError, ValueError):
        return None


def video_basis_image_tokens(project_dir: Path, paths: tuple[str | None, ...]) -> tuple[tuple[object, ...], ...]:
    """对候选图片路径列表取当前内容摘要元组。"""
    return tuple(_file_token(project_dir, p) for p in paths)


def eligible_typed_media_item(
    *,
    project: Mapping[str, Any],
    script_items: list[Any],
    id_field: str,
    resource_id: str,
    artifact_path: str,
    versions: Mapping[str, Any],
    resource_type: str,
) -> tuple[Mapping[str, Any], Mapping[str, Any]] | None:
    """筛出可按输入指纹缓存的视频单元，返回 ``(item, 选中版本记录)``；不可缓存返回 ``None``。

    与 ``_plan_typed_media`` / ``_plan_one_typed_media`` 的前置分支保持一致：非规范媒体路径、
    版本记录缺失、手动上传选中版本、``needs_replan``、旧 schema 与参考音频角色绑定都不走缓存，
    直接落回原规划代码，避免把原分支的行为细节复制错。
    """
    if resource_type not in {"videos", "reference_videos"}:
        return None
    if parse_project_schema_version(dict(project)) < 16:
        return None
    if character_voice_binding(project) == "reference_audio":
        return None
    if artifact_path != resource_relative_path(resource_type, resource_id):
        return None
    resource_bucket = versions.get(resource_type)
    resource = resource_bucket.get(resource_id) if isinstance(resource_bucket, Mapping) else None
    if not isinstance(resource, Mapping):
        return None
    if selected_manual_upload_snapshot(resource, resource_type) is not None:
        return None
    selected_version = resource.get("current_version")
    records = resource.get("versions")
    if type(selected_version) is not int or not isinstance(records, list):
        return None
    selected = [
        record for record in records if isinstance(record, Mapping) and record.get("version") == selected_version
    ]
    if len(selected) != 1:
        return None
    matched = [
        candidate
        for candidate in script_items
        if isinstance(candidate, dict) and str(candidate.get(id_field)) == resource_id
    ]
    if len(matched) != 1 or matched[0].get("needs_replan") is True:
        return None
    return matched[0], selected[0]


__all__ = [
    "TYPED_MEDIA_BASIS_CACHE_CAPACITY",
    "TypedMediaBasisCache",
    "eligible_typed_media_item",
    "shared_typed_media_basis_cache",
    "video_basis_base_key",
    "video_basis_candidate_paths",
    "video_basis_image_tokens",
]
