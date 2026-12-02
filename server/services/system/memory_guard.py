"""常驻进程的内存回收兜底：RSS 偏高时主动 GC + malloc_trim 归还空闲堆。

各重读接口（workflow-status、cost-estimate、asset-sheets 等）在批量生成 / 长会话期间
会被高频轮询，每次全量计算都有数百 MB 的瞬时峰值。glibc 默认不把释放后的堆归还 OS，
RSS 停在峰值附近并随多次计算棘轮上涨，最终把进程推向 OOM。接口自身的收尾 trim 覆盖不到
所有路径（并发交错、异常分支、第三方库分配），故再加一个周期性兜底：RSS 超过阈值时
调 :func:`lib.infra.memory.release_memory`。低水位时不动，避免无谓的 GC 停顿。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Callable

from lib.infra.memory import release_memory

logger = logging.getLogger(__name__)

#: 巡检间隔：足够频繁以在 RSS 爬升早期介入，又不至于频繁 GC 干扰。
CHECK_INTERVAL_SECONDS = 20.0
#: 触发回收的 RSS 阈值（MB）。低于此值不 trim，减少无谓停顿；高于则立即归还空闲堆。
TRIM_RSS_THRESHOLD_MB = 1024


def _current_rss_mb() -> int:
    """当前进程 RSS（MB）；读不到时返回 0（视为低水位，不触发）。"""
    try:
        with open("/proc/self/statm", encoding="ascii") as handle:
            pages = int(handle.read().split()[1])
    except (OSError, ValueError, IndexError):
        return 0
    return pages * (os.sysconf("SC_PAGE_SIZE") // 1024) // 1024


async def _guard_loop(rss_mb: Callable[[], int]) -> None:
    while True:
        if rss_mb() >= TRIM_RSS_THRESHOLD_MB:
            trimmed = await asyncio.to_thread(release_memory)
            if trimmed:
                logger.info("内存兜底回收：RSS 超过 %dMB，已 GC + malloc_trim", TRIM_RSS_THRESHOLD_MB)
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)


def start_memory_guard(
    rss_mb: Callable[[], int] = _current_rss_mb,
) -> asyncio.Task[None]:
    """启动内存回收兜底循环；随应用关停取消。"""
    return asyncio.get_running_loop().create_task(_guard_loop(rss_mb), name="memory-guard")


async def stop_memory_guard(task: asyncio.Task[None]) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


__all__ = ["CHECK_INTERVAL_SECONDS", "TRIM_RSS_THRESHOLD_MB", "start_memory_guard", "stop_memory_guard"]
