"""内存回收兜底循环：低水位不动，中位只 trim，高位持续上涨才全代 gc。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from server.services.system import memory_guard


class _FakeAsyncio:
    """替换 ``memory_guard.asyncio``：不碰全局 asyncio 模块，避免干扰 pytest-asyncio。

    ``sleep`` 按迭代次数计数，跑满 ``stop_after`` 次后抛 CancelledError 结束循环；
    ``to_thread`` 记录每次 ``collect`` 参数并直接返回 True（不真跑 gc/trim）。
    """

    def __init__(self, stop_after: int, calls: dict[str, list]) -> None:
        self._stop_after = stop_after
        self._calls = calls
        self._slept = 0

    async def sleep(self, _s: float) -> None:
        self._slept += 1
        if self._slept >= self._stop_after:
            raise asyncio.CancelledError

    async def to_thread(self, fn, **kwargs):
        self._calls["n"] += 1
        self._calls["collect"].append(kwargs.get("collect"))
        return True


def _patch_loop(monkeypatch: pytest.MonkeyPatch, rss_values: list[int]) -> dict[str, object]:
    """让 _guard_loop 按给定 RSS 序列逐次巡检，记录每次 release_memory 的 collect 参数。

    序列用尽后重复最后一个值；循环在跑完 len(rss_values) 次 sleep 后结束。
    """
    calls: dict[str, list] = {"collect": [], "n": 0}
    seq = iter(rss_values)
    last = {"mb": rss_values[-1]}

    def _next_rss() -> int:
        try:
            last["mb"] = next(seq)
        except StopIteration:
            pass
        return last["mb"]

    fake = _FakeAsyncio(len(rss_values) - 1, calls)
    monkeypatch.setattr(memory_guard, "asyncio", SimpleNamespace(sleep=fake.sleep, to_thread=fake.to_thread))
    return {"calls": calls, "rss": _next_rss}


@pytest.mark.asyncio
async def test_guard_trims_but_skips_gc_at_mid_rss(monkeypatch: pytest.MonkeyPatch) -> None:
    """中位（>=trim 但 <collect）只 trim，不触发全代 gc。"""
    harness = _patch_loop(monkeypatch, [memory_guard.TRIM_RSS_THRESHOLD_MB + 500])
    with pytest.raises(asyncio.CancelledError):
        await memory_guard._guard_loop(harness["rss"])
    assert harness["calls"]["n"] == 1
    assert harness["calls"]["collect"] == [False]


@pytest.mark.asyncio
async def test_guard_skips_trim_below_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = _patch_loop(monkeypatch, [100])
    with pytest.raises(asyncio.CancelledError):
        await memory_guard._guard_loop(harness["rss"])
    assert harness["calls"]["n"] == 0


@pytest.mark.asyncio
async def test_guard_collects_after_sustained_rise(monkeypatch: pytest.MonkeyPatch) -> None:
    """高位且连续上涨达阈值次数才触发全代 gc，触发前只 trim。"""
    base = memory_guard.COLLECT_RSS_THRESHOLD_MB
    rss_values = [base - 100] + [base + i * 10 for i in range(1, memory_guard.COLLECT_RISE_STREAK + 1)]
    harness = _patch_loop(monkeypatch, rss_values)
    with pytest.raises(asyncio.CancelledError):
        await memory_guard._guard_loop(harness["rss"])
    assert True in harness["calls"]["collect"]
    first_true = harness["calls"]["collect"].index(True)
    assert harness["calls"]["collect"][:first_true] == [False] * first_true


@pytest.mark.asyncio
async def test_guard_no_collect_when_high_but_flat(monkeypatch: pytest.MonkeyPatch) -> None:
    """高位平台期（不涨）不触发全代 gc，避免反复 STW。"""
    high = memory_guard.COLLECT_RSS_THRESHOLD_MB + 200
    harness = _patch_loop(monkeypatch, [high, high, high, high])
    with pytest.raises(asyncio.CancelledError):
        await memory_guard._guard_loop(harness["rss"])
    assert True not in harness["calls"]["collect"]
