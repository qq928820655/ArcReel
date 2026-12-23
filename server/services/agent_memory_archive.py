"""用户记忆（系统规则）的独立归档：把 ``projects/users/<id>/memory/`` 打包成 ZIP 再导回。

项目记忆随项目归档走（见 ``server.services.project.project_archive``），这里只负责用户记忆——
它不属于任何项目，迁移时需要在项目之外单独带走。归档只装合法的顶层 ``*.md``（与记忆列表、
读写同一把尺子），子目录、隐藏文件与符号链接一律不进包。

导入按 ``conflict_policy`` 处理同名文件：
- ``overwrite``：同名覆盖；
- ``skip``：同名跳过，保留现有内容；
- ``rename``：同名另存为 ``name (n).md``，不覆盖也不丢弃。

返回体带每个文件的落点，前端据此提示「导入了几条、跳过了几条、重命名了哪几条」。
"""

from __future__ import annotations

import io
import json
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from lib.agent.agent_memory_store import MAX_FILE_BYTES, is_valid_memory_filename
from lib.infra.api_errors import BadRequestError
from lib.infra.path_safety import safe_join

#: 用户记忆归档的清单文件名，随 ZIP 一起分发，记录格式版本与导出时间。
MANIFEST_NAME = "arcreel-memory-export.json"
MEMORY_ARCHIVE_FORMAT_VERSION = 1
#: 归档内记忆文件所在的目录名。文件都平铺在这个目录下，文件名即记忆文件名。
FILES_DIRNAME = "memory"

@dataclass
class MemoryImportOutcome:
    """一次导入的落点统计：写入、跳过、重命名与各自的文件名。"""

    written: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    renamed: list[dict[str, str]] = field(default_factory=list)


def _valid_files(memory_dir: Path) -> list[Path]:
    """记忆目录里可归档的顶层文件：合法名、是文件、非符号链接，按名称排序。"""
    if not memory_dir.is_dir() or memory_dir.is_symlink():
        return []
    try:
        entries = sorted(memory_dir.iterdir(), key=lambda item: item.name)
    except OSError:
        return []
    return [
        path
        for path in entries
        if is_valid_memory_filename(path.name) and path.is_file() and not path.is_symlink()
    ]


def export_memory(memory_dir: Path) -> tuple[bytes, str]:
    """把用户记忆目录打包成 ZIP，返回 (zip 字节, 建议下载名)。

    没有记忆时也产出只含清单的空包——导出成功但内容为空，比直接报错更好理解。
    """
    files = _valid_files(memory_dir)
    manifest = {
        "format_version": MEMORY_ARCHIVE_FORMAT_VERSION,
        "exported_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "file_count": len(files),
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(MANIFEST_NAME, json.dumps(manifest, ensure_ascii=False, indent=2))
        for path in files:
            archive.write(path, arcname=f"{FILES_DIRNAME}/{path.name}")
    download_name = f"agent-memory-{datetime.now().strftime('%Y%m%d-%H%M%S')}.zip"
    return buffer.getvalue(), download_name


def _extract_memory_members(data: bytes) -> dict[str, bytes]:
    """从 ZIP 里取出 ``memory/`` 下的合法顶层 ``*.md``，返回 {文件名: 字节}。

    只认目录顶层的合法文件名，忽略清单、子目录、隐藏文件与任何越界路径；单个文件超过
    ``MAX_FILE_BYTES`` 时整体拒绝——导入端与写入端同一把尺子，超限文件不该被悄悄截断。
    """
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise BadRequestError("memory_archive_not_a_zip") from exc

    members: dict[str, bytes] = {}
    with archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            parts = tuple(part for part in info.filename.replace("\\", "/").split("/") if part)
            if len(parts) != 2 or parts[0] != FILES_DIRNAME:
                continue
            name = parts[1]
            if not is_valid_memory_filename(name):
                continue
            if info.file_size > MAX_FILE_BYTES:
                raise BadRequestError("memory_file_too_large", filename=name, limit_kib=MAX_FILE_BYTES // 1024)
            with archive.open(info) as handle:
                members[name] = handle.read()
    return members


def _unique_name(name: str, taken: set[str]) -> str:
    """在 ``name (n).md`` 形态里找一个没被占用的名字；大小写折叠后也不冲突。"""
    stem = name[:-3] if name.endswith(".md") else name
    folded = {item.lower() for item in taken}
    n = 1
    while True:
        candidate = f"{stem} ({n}).md"
        if candidate.lower() not in folded:
            return candidate
        n += 1


def import_memory(memory_dir: Path, data: bytes, *, conflict_policy: str) -> MemoryImportOutcome:
    """把 ZIP 里的用户记忆导入目录，按 ``conflict_policy`` 处理同名文件。"""
    if conflict_policy not in ("overwrite", "skip", "rename"):
        raise BadRequestError("memory_import_conflict_policy_invalid", value=conflict_policy)

    members = _extract_memory_members(data)
    outcome = MemoryImportOutcome()
    if not members:
        return outcome

    memory_dir.mkdir(parents=True, exist_ok=True)
    existing = {path.name for path in _valid_files(memory_dir)}

    for name, content in members.items():
        target_name = name
        if name in existing:
            if conflict_policy == "skip":
                outcome.skipped.append(name)
                continue
            if conflict_policy == "rename":
                target_name = _unique_name(name, existing)
                outcome.renamed.append({"from": name, "to": target_name})
        target = safe_join(memory_dir, target_name)
        # 原子写：同目录临时文件 + rename，避免半截文件被 Agent 读到
        tmp = target.with_name(f".{target.name}.tmp")
        tmp.write_bytes(content)
        tmp.replace(target)
        existing.add(target_name)
        outcome.written.append(target_name)

    return outcome
