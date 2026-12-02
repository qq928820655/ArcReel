"""内存回收兜底循环：RSS 高时 trim，低时不动。"""

from __future__ import annotations

import asyncio

import pytest

from server.services.system import memory_guard


@pytest.mark.asyncio
async def test_guard_trims_when_rss_above_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _cancel_sleep(_s: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(memory_guard.asyncio, "sleep", _cancel_sleep)

    released = {"n": 0}

    async def _fake_to_thread(fn):
        released["n"] += 1
        return fn()

    monkeypatch.setattr(memory_guard.asyncio, "to_thread", _fake_to_thread)

    rss = {"mb": memory_guard.TRIM_RSS_THRESHOLD_MB + 500}
    with pytest.raises(asyncio.CancelledError):
        await memory_guard._guard_loop(lambda: rss["mb"])
    assert released["n"] == 1


@pytest.mark.asyncio
async def test_guard_skips_trim_below_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _cancel_sleep(_s: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(memory_guard.asyncio, "sleep", _cancel_sleep)

    released = {"n": 0}

    async def _fake_to_thread(fn):
        released["n"] += 1
        return fn()

    monkeypatch.setattr(memory_guard.asyncio, "to_thread", _fake_to_thread)

    with pytest.raises(asyncio.CancelledError):
        await memory_guard._guard_loop(lambda: 100)
    assert released["n"] == 0
