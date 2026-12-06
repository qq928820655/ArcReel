"""lib.infra.memory 的释放逻辑：GC 总执行，trim 按平台能力尽力而为。"""

from __future__ import annotations

import gc

import pytest

from lib.infra import memory


def test_release_memory_collects_garbage(monkeypatch: pytest.MonkeyPatch) -> None:
    """release_memory 必须触发一次分代 GC（循环引用垃圾的回收入口）。"""
    called = {"n": 0}
    real_collect = gc.collect

    def _spy() -> int:
        called["n"] += 1
        return real_collect()

    monkeypatch.setattr(memory.gc, "collect", _spy)
    memory.release_memory(trim=False)
    assert called["n"] == 1


def test_release_memory_trim_false_skips_trim(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(memory, "_resolve_malloc_trim", lambda: None)
    assert memory.release_memory(trim=False) is False


def test_release_memory_calls_trim_when_available(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def _fake_trim(arg: int) -> int:
        calls.append(arg)
        return 1

    monkeypatch.setattr(memory, "_resolve_malloc_trim", lambda: _fake_trim)
    assert memory.release_memory() is True
    assert calls == [0]


def test_release_memory_survives_trim_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(_arg: int) -> int:
        raise RuntimeError("no trim")

    monkeypatch.setattr(memory, "_resolve_malloc_trim", lambda: _boom)
    assert memory.release_memory() is False


def test_freeze_long_lived_moves_objects_to_permanent_generation() -> None:
    """freeze 后全代 collect 不再扫描这些对象，返回冻结计数。"""
    before = gc.get_freeze_count()
    # 造一批长生命周期对象
    keep = [{"i": i} for i in range(1000)]
    count = memory.freeze_long_lived()
    assert count >= before
    # 冻结后这些对象仍在（可达），freeze 计数包含它们
    assert gc.get_freeze_count() >= 1000
    assert keep  # 保活，避免被优化


def test_freeze_long_lived_without_gc_freeze(monkeypatch: pytest.MonkeyPatch) -> None:
    """旧实现没有 gc.freeze 时静默跳过，返回 0。"""
    monkeypatch.delattr(gc, "freeze", raising=False)
    assert memory.freeze_long_lived() == 0


def test_freeze_long_lived_survives_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom() -> None:
        raise RuntimeError("freeze failed")

    monkeypatch.setattr(gc, "freeze", _boom)
    assert memory.freeze_long_lived() == 0


def test_tune_gc_thresholds_sets_widened_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """放宽分代阈值，让全代 GC 更稀疏。"""
    seen: list[tuple[int, int, int]] = []
    monkeypatch.setattr(gc, "set_threshold", lambda *a: seen.append(a))
    memory.tune_gc_thresholds()
    assert seen == [(memory._GEN0_THRESHOLD, memory._GEN1_THRESHOLD, memory._GEN2_THRESHOLD)]
    # 放宽方向：新生代阈值必须大于 CPython 默认 700/2000 量级
    assert memory._GEN0_THRESHOLD > 2000


def test_tune_gc_thresholds_survives_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_a: int) -> None:
        raise RuntimeError("no threshold")

    monkeypatch.setattr(gc, "set_threshold", _boom)
    memory.tune_gc_thresholds()  # 不应抛出
