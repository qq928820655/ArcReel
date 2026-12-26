"""跨项目签名的视频目标依据缓存：命中不重建依据、输入变化必失效、与冷规划结果一致。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lib.artifacts import artifact_planner
from lib.artifacts import typed_media_basis_cache as tbc
from lib.artifacts.artifact_currency import ArtifactCurrencyResolver
from lib.artifacts.artifact_manifest import (
    ArtifactKey,
    ArtifactManifestEntry,
    ArtifactStatus,
    compose_video_artifact_basis,
)
from lib.artifacts.artifact_planner import reset_version_metadata_cache_for_tests
from lib.artifacts.artifact_registration import register_current_artifact
from lib.artifacts.version_manager import VersionManager
from lib.artifacts.video_artifact_facts import VideoArtifactCurrencyFacts
from lib.artifacts.video_visual_provenance import resolve_video_aspect_ratio
from lib.artifacts.visual_artifact_provenance import (
    build_reference_video_artifact_visual_basis,
    build_storyboard_video_artifact_visual_basis,
)
from lib.infra.content_digest import sha256_file_with_size
from lib.project.resource_paths import resource_relative_path
from lib.script.script_editor import resolve_items
from tests.integration.lib.episode_media_support import episodes_with_media
from tests.integration.lib.workflow.test_workflow_state import _make_project


@pytest.fixture(autouse=True)
def _clean_caches():
    tbc.reset_typed_media_basis_cache_for_tests()
    reset_version_metadata_cache_for_tests()
    yield
    tbc.reset_typed_media_basis_cache_for_tests()
    reset_version_metadata_cache_for_tests()


def _install_generated_video(project_path: Path, episode: int, resource_id: str) -> None:
    """把夹具的手动上传视频改写为一条完整的生成型版本记录并登记进清单。

    夹具自带版本走 ``manual_upload`` 来源，而跨签名缓存刻意只覆盖生成型视频（手动上传的目标依据
    很轻、不走重建）；这里补上生成版本必需的执行事实字段，再按规范规划结果登记清单。
    """
    script_path = project_path / "scripts" / f"episode_{episode}.json"
    script = json.loads(script_path.read_text(encoding="utf-8"))
    items, id_field, kind = resolve_items(script)
    item = next(entry for entry in items if str(entry.get(id_field)) == resource_id)
    resource_type = "reference_videos" if kind == "video_units" else "videos"
    video_rel = item["generated_assets"]["video_clip"]
    formal_path = project_path / video_rel
    digest_hex = sha256_file_with_size(formal_path)[0]

    storyboard_raw = (item.get("generated_assets") or {}).get("storyboard_image")
    if resource_type == "videos":
        visual = build_storyboard_video_artifact_visual_basis(
            resource_id=resource_id,
            visual_prompt=item.get("video_prompt"),
            storyboard_image=project_path / storyboard_raw if storyboard_raw else None,
            end_frame_image=None,
            aspect_ratio=resolve_video_aspect_ratio(json.loads((project_path / "project.json").read_text())),
        )
    else:
        visual = build_reference_video_artifact_visual_basis(
            unit=item,
            request_assets=(),
            style=None,
            aspect_ratio=resolve_video_aspect_ratio(json.loads((project_path / "project.json").read_text())),
        )
    project = json.loads((project_path / "project.json").read_text(encoding="utf-8"))
    from lib.speech.speech_composition import admit_script_unit

    admission = admit_script_unit(kind, item)
    if admission.allowed:
        from lib.speech.speech_artifact_provenance import build_video_speech_basis, project_character_voice_evidence

        speech_basis = build_video_speech_basis(
            admission.preparation,
            voices=project_character_voice_evidence(
                admission.preparation,
                characters=project.get("characters"),
                voice_style_speakers=(),
            ),
        )
    else:
        from lib.speech.speech_artifact_provenance import build_blocked_video_speech_basis

        speech_basis = build_blocked_video_speech_basis(admission.preparation)

    from lib.artifacts.media_artifact_currency import _current_duration_tier_basis

    duration_basis = _current_duration_tier_basis(project=project, item=item, duration_tiers=(4, 8))
    assert duration_basis is not None
    request_duration = 4
    facts = VideoArtifactCurrencyFacts(
        episode=episode,
        request_duration_seconds=request_duration,
        visual_basis=visual,
        speech_basis=speech_basis,
        duration_basis=duration_basis,
        video_basis=compose_video_artifact_basis(visual=visual, speech=speech_basis, duration=duration_basis),
        voice_style_speakers=(),
        duration_tiers=(4, 8),
        reference_image_limit=None,
        parent_version=0,
    )
    metadata = {
        "artifact_video_currency": facts.to_dict(),
        "execution_script_file": script_path.name,
        "execution_checkpoint_schema_version": 5,
        "execution_duration_seconds": request_duration,
        "execution_request_digest": digest_hex,
        "execution_provider_media": [],
    }
    versions = VersionManager(project_path)
    version_no = versions.add_version(
        resource_type, resource_id, "generated prompt", source_file=formal_path, **metadata
    )
    assert version_no >= 2
    reset_version_metadata_cache_for_tests()
    register_current_artifact(project_path, ArtifactKey.episode_video(episode, resource_id), artifact_path=video_rel)


@pytest.fixture
def project_two_videos(tmp_path: Path) -> Path:
    pm, project_path = _make_project(tmp_path, "narration")
    episodes_with_media(pm, project_path, 2)
    _install_generated_video(project_path, 1, "E1S01")
    _install_generated_video(project_path, 2, "E2S01")
    return project_path


def _video_key(episode: int) -> ArtifactKey:
    return ArtifactKey.episode_video(episode, f"E{episode}S01")


def _video_path(episode: int) -> str:
    return resource_relative_path("videos", f"E{episode}S01")


def _compare(episode: int, project_path: Path, *, use_cache: bool = True):
    resolver = ArtifactCurrencyResolver(
        project_path,
        typed_basis_cache=tbc.shared_typed_media_basis_cache() if use_cache else tbc.TypedMediaBasisCache(capacity=0),
    )
    return resolver.compare(_video_key(episode), artifact_path=_video_path(episode))


def _count_basis_builds(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    counter = {"builds": 0}
    orig_resolve_key = artifact_planner.TargetStatePlanner.resolve_key

    def counting_resolve_key(self, key):
        if key.kind.value == "episode-video":
            counter["builds"] += 1
        return orig_resolve_key(self, key)

    monkeypatch.setattr(artifact_planner.TargetStatePlanner, "resolve_key", counting_resolve_key)
    return counter


def test_generated_fixture_is_current_and_caches_basis(project_two_videos: Path, monkeypatch: pytest.MonkeyPatch):
    assert _compare(1, project_two_videos).status is ArtifactStatus.CURRENT
    assert _compare(2, project_two_videos).status is ArtifactStatus.CURRENT
    assert len(tbc.shared_typed_media_basis_cache()) == 2

    counts = _count_basis_builds(monkeypatch)
    second = _compare(1, project_two_videos)
    assert second.status is ArtifactStatus.CURRENT
    assert counts["builds"] == 0

    bypass = _compare(1, project_two_videos, use_cache=False)
    assert bypass == second


def test_other_episode_change_still_reuses_unaffected_episode(
    project_two_videos: Path, monkeypatch: pytest.MonkeyPatch
):
    assert _compare(1, project_two_videos).status is ArtifactStatus.CURRENT
    assert _compare(2, project_two_videos).status is ArtifactStatus.CURRENT

    # 改写第 2 集剧本的 video_prompt 并触碰 project.json 的 mtime：全项目签名随之改变，
    # 但第 1 集的目标依据输入（project 字节、第 1 集条目、图片与媒体）都没变，仍应命中缓存。
    script2_path = project_two_videos / "scripts" / "episode_2.json"
    script2 = json.loads(script2_path.read_text(encoding="utf-8"))
    script2["segments"][0]["video_prompt"] = "changed episode 2 prompt"
    script2_path.write_text(json.dumps(script2, ensure_ascii=False), encoding="utf-8")

    import os

    from lib.workflow.workflow_state import project_signature

    sig_before = project_signature(project_two_videos)
    project_json = project_two_videos / "project.json"
    st = project_json.stat()
    os.utime(project_json, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    assert project_signature(project_two_videos) != sig_before

    counts = _count_basis_builds(monkeypatch)
    result1 = _compare(1, project_two_videos)
    assert result1.status is ArtifactStatus.CURRENT
    assert counts["builds"] == 0


@pytest.mark.parametrize("change", ["item_prompt", "image_bytes", "formal_media"])
def test_input_change_invalidates_cross_signature_entry(
    project_two_videos: Path, monkeypatch: pytest.MonkeyPatch, change: str
):
    assert _compare(1, project_two_videos).status is ArtifactStatus.CURRENT
    reset_version_metadata_cache_for_tests()

    if change == "item_prompt":
        script_path = project_two_videos / "scripts" / "episode_1.json"
        script = json.loads(script_path.read_text(encoding="utf-8"))
        script["segments"][0]["video_prompt"] = "changed episode 1 prompt"
        script_path.write_text(json.dumps(script, ensure_ascii=False), encoding="utf-8")
    elif change == "image_bytes":
        image_path = project_two_videos / "storyboards" / "scene_E1S01.png"
        assert image_path.is_file()
        image_path.write_bytes(image_path.read_bytes() + b"tampered")
    else:
        media = project_two_videos / _video_path(1)
        media.write_bytes(media.read_bytes() + b"tampered-media")

    with_cache = _compare(1, project_two_videos)
    without_cache = _compare(1, project_two_videos, use_cache=False)
    assert with_cache == without_cache
    assert with_cache.status is not ArtifactStatus.CURRENT


def test_version_record_change_invalidates_cross_signature_entry(
    project_two_videos: Path, monkeypatch: pytest.MonkeyPatch
):
    assert _compare(1, project_two_videos).status is ArtifactStatus.CURRENT
    versions_path = project_two_videos / "versions" / "versions.json"
    versions = json.loads(versions_path.read_text(encoding="utf-8"))
    resource = versions["videos"]["E1S01"]
    for record in resource["versions"]:
        if record.get("version") == resource["current_version"]:
            record["artifact_video_currency"]["request_duration_seconds"] = 8
    versions_path.write_text(json.dumps(versions), encoding="utf-8")
    reset_version_metadata_cache_for_tests()

    with_cache = _compare(1, project_two_videos)
    without_cache = _compare(1, project_two_videos, use_cache=False)
    assert with_cache == without_cache
    assert with_cache.status is not ArtifactStatus.CURRENT


def test_reference_audio_voice_binding_bypasses_cache(project_two_videos: Path):
    """参考音频角色绑定未纳入缓存范围：直接落回原路径，不写跨签名缓存。"""
    project_path = project_two_videos / "project.json"
    project = json.loads(project_path.read_text(encoding="utf-8"))
    project["character_voice_binding"] = "reference_audio"
    project_path.write_text(json.dumps(project, ensure_ascii=False), encoding="utf-8")

    _compare(1, project_two_videos)
    assert len(tbc.shared_typed_media_basis_cache()) == 0


def test_lru_cache_capacity_and_key_isolation():
    cache = tbc.TypedMediaBasisCache(capacity=2)
    k1 = _video_key(1)
    k2 = _video_key(2)
    k3 = _video_key(3)
    entry = ArtifactManifestEntry(artifact_path="videos/E1S01.mp4", basis_digest="sha256-v1:" + "a" * 64)
    tokens = (("absent",), ("absent",))
    paths: tuple[str | None, ...] = (None, None)
    cache.put("/p", k1, ("a", "b", "c", "d"), image_paths=paths, image_tokens=tokens, entry=entry)
    cache.put("/p", k2, ("b", "b", "c", "d"), image_paths=paths, image_tokens=tokens, entry=None)

    # 读 k1 使 k2 成为最久未用
    assert cache.get_matching("/p", k1, ("a", "b", "c", "d"), image_paths=paths, image_tokens=tokens) == (True, entry)
    assert cache.get_matching("/p", k1, ("x", "b", "c", "d"), image_paths=paths, image_tokens=tokens) == (False, None)
    cache.put("/p", k3, ("c", "b", "c", "d"), image_paths=paths, image_tokens=tokens, entry=None)
    assert cache.get_matching("/p", k2, ("b", "b", "c", "d"), image_paths=paths, image_tokens=tokens) == (False, None)
    assert cache.get_matching("/p", k1, ("a", "b", "c", "d"), image_paths=paths, image_tokens=tokens) == (True, entry)
    # 不同项目目录互不串用
    assert cache.get_matching("/other", k1, ("a", "b", "c", "d"), image_paths=paths, image_tokens=tokens) == (
        False,
        None,
    )
