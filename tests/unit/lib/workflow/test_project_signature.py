"""项目签名：下载中的临时文件不参与产物时效判定。

视频下载会先落 ``.<hash>.task-output.mp4.part`` 再原子改名为正式名。若把这些点开头的
临时文件纳入签名，下载期间大小与 mtime 持续变化会让摘要缓存全程反复失效，详情接口每次
都退回数秒到数十秒的全量比对。这里锁定「临时文件不影响签名、正式文件影响签名」的语义。
"""

from __future__ import annotations

from pathlib import Path

from lib.workflow.workflow_state import _project_signature


def _names(signature: tuple[tuple[str, int, int], ...]) -> set[str]:
    return {relpath for relpath, _size, _mtime in signature}


def test_download_temp_file_is_excluded_from_signature(tmp_path: Path) -> None:
    (tmp_path / "reference_videos").mkdir()
    formal = tmp_path / "reference_videos" / "E1U1.mp4"
    formal.write_bytes(b"video")
    before = _project_signature(tmp_path)

    # 下载中的临时文件：点开头，带 .part 后缀
    temp = tmp_path / "reference_videos" / ".abc123.task-output.mp4.part"
    temp.write_bytes(b"partial")
    after = _project_signature(tmp_path)

    assert before == after
    assert not any(name.split("/")[-1].startswith(".") for name in _names(after))


def test_download_completed_temp_rename_target_still_counts(tmp_path: Path) -> None:
    """下载完成但尚未改名的点开头文件同样不计入；改名成正式名后才计入。"""
    (tmp_path / "reference_videos").mkdir()
    staged = tmp_path / "reference_videos" / ".abc123.task-output.mp4"
    staged.write_bytes(b"staged")
    assert _project_signature(tmp_path) == ()

    staged.rename(tmp_path / "reference_videos" / "E1U1.mp4")
    names = _names(_project_signature(tmp_path))
    assert "reference_videos/E1U1.mp4" in names


def test_formal_media_change_alters_signature(tmp_path: Path) -> None:
    """正式产物落盘会改变签名，缓存据此失效并重算。"""
    (tmp_path / "reference_videos").mkdir()
    before = _project_signature(tmp_path)
    (tmp_path / "reference_videos" / "E1U1.mp4").write_bytes(b"video")
    after = _project_signature(tmp_path)

    assert before != after
    assert "reference_videos/E1U1.mp4" in _names(after)


def test_artifact_manifest_file_is_tracked_despite_dot_prefix(tmp_path: Path) -> None:
    """``.arcreel_artifacts.json`` 是点开头，却是产物时效的关键输入，必须计入签名。

    跳过下载临时文件时按「点开头」一刀切会把它一并排除，导致删/改 manifest 条目后签名
    不变、missing/stale 判定拿到旧结果。
    """
    before = _project_signature(tmp_path)
    (tmp_path / ".arcreel_artifacts.json").write_text("{}", encoding="utf-8")
    after = _project_signature(tmp_path)

    assert before != after
    assert ".arcreel_artifacts.json" in _names(after)
