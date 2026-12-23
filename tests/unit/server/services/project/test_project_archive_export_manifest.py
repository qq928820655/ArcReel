"""导出文件清单：条目分类、内联字节、项目记忆旁路与仅当前版本裁剪。"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
from pathlib import Path

import pytest

from lib.agent.agent_memory_paths import project_memory_dir
from lib.project.project_manager import ProjectManager
from server.services.project.project_archive import (
    EXPORT_FILE_MODE_INLINE,
    EXPORT_FILE_MODE_PROTECTED,
    EXPORT_FILE_MODE_PUBLIC,
    ExportFileEntry,
    ProjectArchiveService,
)


def _write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _create_project(pm: ProjectManager, *, name: str = "demo") -> Path:
    pm.create_project(name)
    pm.create_project_metadata(name, "Demo", "水墨风格，淡彩", "narration")
    project = pm.load_project(name)
    project["style_image"] = "style_reference.png"
    project["characters"] = {"Hero": {"description": "Lead", "character_sheet": "characters/Hero.png"}}
    project["episodes"] = [{"episode": 1, "title": "第一集", "script_file": "scripts/episode_1.json"}]
    pm.save_project(name, project)

    project_dir = pm.get_project_path(name)
    _write_text(project_dir / "source" / "chapter.txt", "source")
    _write_text(project_dir / "drafts" / "episode_1" / "script_plan_segments.md", "draft")
    _write_bytes(project_dir / "style_reference.png", b"png")
    _write_bytes(project_dir / "characters" / "Hero.png", b"png")
    _write_bytes(project_dir / "storyboards" / "scene_E1S01.png", b"png")
    _write_bytes(project_dir / "videos" / "scene_E1S01.mp4", b"mp4")
    _write_bytes(project_dir / "output" / "final.mp4", b"mp4")
    _write_json(
        project_dir / "scripts" / "episode_1.json",
        {
            "episode": 1,
            "title": "第一集",
            "content_mode": "narration",
            "novel": {"title": "Demo", "chapter": "第一章"},
            "segments": [
                {
                    "segment_id": "E1S01",
                    "duration_seconds": 4,
                    "novel_text": "原文",
                    "characters_in_segment": ["Hero"],
                    "scenes": [],
                    "props": [],
                    "image_prompt": "img",
                    "video_prompt": "vid",
                    "generated_assets": {
                        "storyboard_image": "storyboards/scene_E1S01.png",
                        "video_clip": "videos/scene_E1S01.mp4",
                        "video_uri": None,
                        "status": "completed",
                    },
                }
            ],
        },
    )
    return project_dir


def _entry(entries: list[ExportFileEntry], path: str) -> ExportFileEntry:
    matches = [entry for entry in entries if entry.path == path]
    assert len(matches) == 1, path
    return matches[0]


def _inline_bytes(entry: ExportFileEntry) -> bytes:
    assert entry.content_base64 is not None
    decoded = base64.b64decode(entry.content_base64)
    return gzip.decompress(decoded) if entry.content_encoding == "gzip" else decoded


class TestExportFileManifest:
    def test_structure_files_are_inlined_and_media_split_by_public_whitelist(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        _create_project(pm)

        manifest = ProjectArchiveService(pm).prepare_export_file_manifest("demo", scope="full")
        entries = list(manifest.entries)
        by_path = {entry.path: entry for entry in entries}

        for path in (
            "project.json",
            "scripts/episode_1.json",
            "source/chapter.txt",
            "drafts/episode_1/script_plan_segments.md",
        ):
            entry = by_path[path]
            assert entry.mode == EXPORT_FILE_MODE_INLINE
            content = _inline_bytes(entry)
            assert entry.size == len(content)
            assert entry.sha256 == hashlib.sha256(content).hexdigest()
        # 结构文件内联的是修复后的快照字节：project.json 可能被导出修复改写，其余按原文保留
        assert json.loads(_inline_bytes(by_path["project.json"]))["title"] == "Demo"
        assert _inline_bytes(by_path["source/chapter.txt"]) == b"source"

        assert by_path["style_reference.png"].mode == EXPORT_FILE_MODE_PUBLIC
        assert by_path["characters/Hero.png"].mode == EXPORT_FILE_MODE_PUBLIC
        assert by_path["storyboards/scene_E1S01.png"].mode == EXPORT_FILE_MODE_PUBLIC
        assert by_path["videos/scene_E1S01.mp4"].mode == EXPORT_FILE_MODE_PUBLIC
        assert by_path["output/final.mp4"].mode == EXPORT_FILE_MODE_PROTECTED
        # 目录不成为条目，条目路径与归档内相对路径一致
        assert not any(entry.path.endswith("/") for entry in entries)
        assert all(entry.source_path is None for entry in entries)

    def test_project_memory_ships_under_sidecar_path_with_source_path(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        project_dir = _create_project(pm)
        memory_dir = project_memory_dir(project_dir)
        _write_text(memory_dir / "MEMORY.md", "- [风格](style.md)\n")
        _write_text(memory_dir / "style.md", "水墨淡彩\n")
        _write_text(memory_dir / ".draft.md", "hidden")

        manifest = ProjectArchiveService(pm).prepare_export_file_manifest("demo", scope="full")
        entries = list(manifest.entries)
        memory_entry = _entry(entries, "arcreel-memory/MEMORY.md")
        assert memory_entry.mode == EXPORT_FILE_MODE_INLINE
        assert memory_entry.source_path == ".arcreel/memory/MEMORY.md"
        assert _inline_bytes(memory_entry) == "- [风格](style.md)\n".encode()
        assert any(entry.path == "arcreel-memory/style.md" for entry in entries)
        assert not any(entry.path == "arcreel-memory/.draft.md" for entry in entries)

    def test_current_scope_inlines_trimmed_versions_and_drops_unretained_snapshots(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        project_dir = _create_project(pm)
        _write_bytes(project_dir / "versions" / "storyboards" / "E1S01_v1.png", b"v1")
        _write_bytes(project_dir / "versions" / "storyboards" / "E1S01_v2.png", b"v2")
        _write_json(
            project_dir / "versions" / "versions.json",
            {
                "storyboards": {
                    "E1S01": {
                        "current_version": 2,
                        "versions": [
                            {"version": 1, "file": "versions/storyboards/E1S01_v1.png", "prompt": "p1"},
                            {"version": 2, "file": "versions/storyboards/E1S01_v2.png", "prompt": "p2"},
                        ],
                    }
                }
            },
        )

        manifest = ProjectArchiveService(pm).prepare_export_file_manifest("demo", scope="current")
        entries = list(manifest.entries)
        versions_entry = _entry(entries, "versions/versions.json")
        assert versions_entry.mode == EXPORT_FILE_MODE_INLINE
        assert json.loads(_inline_bytes(versions_entry)) == {}
        paths = {entry.path for entry in entries}
        assert "versions/storyboards/E1S01_v1.png" not in paths
        assert "versions/storyboards/E1S01_v2.png" not in paths

    def test_media_missing_from_source_is_inlined_from_snapshot_bytes(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        project_dir = _create_project(pm)
        _write_bytes(project_dir / "versions" / "videos" / "E1S01_v1.mp4", b"clip-v1")
        _write_json(
            project_dir / "versions" / "versions.json",
            {
                "videos": {
                    "E1S01": {
                        "current_version": 1,
                        "versions": [{"version": 1, "file": "versions/videos/E1S01_v1.mp4", "prompt": "p1"}],
                    }
                }
            },
        )
        # 正式文件在源项目里缺失：导出修复从版本快照物化，清单不能指向不存在的源路径
        (project_dir / "videos" / "scene_E1S01.mp4").unlink()

        manifest = ProjectArchiveService(pm).prepare_export_file_manifest("demo", scope="full")
        entry = _entry(list(manifest.entries), "videos/scene_E1S01.mp4")
        assert entry.mode == EXPORT_FILE_MODE_INLINE
        assert _inline_bytes(entry) == b"clip-v1"

    def test_large_media_mismatch_falls_back_to_version_snapshot_download(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        project_dir = _create_project(pm)
        payload = b"x" * (8 * 1024 * 1024 + 1)
        _write_bytes(project_dir / "versions" / "videos" / "E1S01_v1.mp4", payload)
        _write_json(
            project_dir / "versions" / "versions.json",
            {
                "videos": {
                    "E1S01": {
                        "current_version": 1,
                        "versions": [{"version": 1, "file": "versions/videos/E1S01_v1.mp4", "prompt": "p1"}],
                    }
                }
            },
        )
        (project_dir / "videos" / "scene_E1S01.mp4").unlink()

        manifest = ProjectArchiveService(pm).prepare_export_file_manifest("demo", scope="full")
        entry = _entry(list(manifest.entries), "videos/scene_E1S01.mp4")
        assert entry.mode == EXPORT_FILE_MODE_PUBLIC
        assert entry.source_path == "versions/videos/E1S01_v1.mp4"
        assert entry.size == len(payload)
        assert entry.sha256 == hashlib.sha256(payload).hexdigest()
        assert entry.content_base64 is None

    def test_snapshot_is_cleaned_up_after_manifest(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        _create_project(pm)
        service = ProjectArchiveService(pm)

        manifest = service.prepare_export_file_manifest("demo", scope="full")

        assert manifest.entries
        assert not list(tmp_path.rglob("arcreel-export-*"))


@pytest.mark.parametrize(
    ("relative", "expected"),
    [
        ("storyboards/scene_E1S01.png", True),
        ("videos/scene_E1S01.mp4", True),
        ("versions/storyboards/scene_v1.png", True),
        ("style_reference.png", True),
        ("output/final.mp4", False),
        ("characters/Hero.png", True),
        ("audio/segment.wav", True),
        ("reference_videos/unit.mp4", True),
        ("characters/refs/Hero.png", True),
    ],
)
def test_manifest_media_classification_matches_public_whitelist(tmp_path, relative, expected):
    pm = ProjectManager(tmp_path / "projects")
    project_dir = _create_project(pm)
    target = project_dir / relative
    if not target.exists():
        _write_bytes(target, b"media")

    manifest = ProjectArchiveService(pm).prepare_export_file_manifest("demo", scope="full")
    entry = _entry(list(manifest.entries), relative)
    assert entry.mode == (EXPORT_FILE_MODE_PUBLIC if expected else EXPORT_FILE_MODE_PROTECTED)
