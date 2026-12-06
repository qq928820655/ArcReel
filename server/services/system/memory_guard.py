"""常驻进程的内存回收兜底：RSS 偏高时归还空闲堆，逼近 OOM 时才主动 GC。

各重读接口（workflow-status、cost-estimate、asset-sheets 等）在批量生成 / 长会话期间
会被高频轮询，每次全量计算都有数百 MB 的瞬时峰值。glibc 默认不把释放后的堆归还 OS，
RSS 停在峰值附近并随多次计算棘轮上涨，最终把进程推向 OOM。接口自身的收尾 trim 覆盖不到
所有路径（并发交错、异常分支、第三方库分配），故再加一个周期性兜底。

两档处理，代价与触发条件刻意分开：

- **只 trim**：RSS 超过 ``TRIM_RSS_THRESHOLD_MB`` 就归还空闲堆。``malloc_trim`` 只触碰
  glibc 的空闲块，不停顿事件循环，可以频繁做。
- **trim + 全代 gc**：RSS 超过 ``COLLECT_RSS_THRESHOLD_MB`` 且连续 ``COLLECT_RISE_STREAK``
  次巡检都在上涨时才做。``gc.collect()`` 是进程级 stop-the-world，会把事件循环线程一并冻结
  数秒（视频任务运行时新对象持续进 gen2，单次可达数秒）；只在真正逼近 OOM 时才值得付这个代价。
  平台期与回落都不触发，避免在高位反复 STW。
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
#: 触发 malloc_trim 的 RSS 阈值（MB）。低于此值什么都不做；达到即归还空闲堆，代价很低。
TRIM_RSS_THRESHOLD_MB = 1024
#: 触发全代 gc 的 RSS 高位阈值（MB）。全代 gc 是进程级 stop-the-world，会把事件循环线程
#: 一并冻结数秒（视频任务运行时新对象持续进 gen2，单次可达数秒），因此只在 RSS 真正逼近
#: OOM 时才值得付这个代价。低于此值只 trim、不 gc：Python 自身分代回收仍在正常回收垃圾，
#: 周期性强制全代扫描收益远小于它对事件循环的冻结。
COLLECT_RSS_THRESHOLD_MB = 2560
#: RSS 需连续上涨的巡检次数才认定「持续上涨」并触发全代 gc；单次抖动或回落不算，
#: 避免内存在高位平台期反复触发 STW。
COLLECT_RISE_STREAK = 3


def _current_rss_mb() -> int:
    """当前进程 RSS（MB）；读不到时返回 0（视为低水位，不触发）。"""
    try:
        with open("/proc/self/statm", encoding="ascii") as handle:
            pages = int(handle.read().split()[1])
    except (OSError, ValueError, IndexError):
        return 0
    return pages * (os.sysconf("SC_PAGE_SIZE") // 1024) // 1024


async def _guard_loop(rss_mb: Callable[[], int]) -> None:
    rise_streak = 0
    prev_rss = rss_mb()
    while True:
        current = rss_mb()
        if current > prev_rss:
            rise_streak += 1
        else:
            rise_streak = 0
        prev_rss = current

        # 高位且持续上涨才做全代 gc（STW 代价只在逼近 OOM 时才值得）；否则只 trim。
        collect = current >= COLLECT_RSS_THRESHOLD_MB and rise_streak >= COLLECT_RISE_STREAK
        if current >= TRIM_RSS_THRESHOLD_MB:
            trimmed = await asyncio.to_thread(release_memory, collect=collect)
            if collect:
                logger.warning(
                    "内存高位兜底回收：RSS %dMB 连续 %d 次上涨，已 GC + malloc_trim",
                    current,
                    rise_streak,
                )
                rise_streak = 0
            elif trimmed:
                logger.debug("内存兜底回收：RSS 超过 %dMB，已 malloc_trim", TRIM_RSS_THRESHOLD_MB)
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


__all__ = [
    "CHECK_INTERVAL_SECONDS",
    "COLLECT_RISE_STREAK",
    "COLLECT_RSS_THRESHOLD_MB",
    "TRIM_RSS_THRESHOLD_MB",
    "start_memory_guard",
    "stop_memory_guard",
]
