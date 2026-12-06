"""进程级内存卫生：把已释放但未归还操作系统的堆内存及时交还。

CPython 的对象一旦没有活引用就会被回收，但 pymalloc 的 arena 与 glibc 的空闲
chunk 默认留在进程 RSS 里不归还 OS。长时间连续执行重任务（如成片渲染）的常驻
进程因此会呈现"只用不还"的高水位。``release_memory`` 先补一次分代 GC（回收循环
引用垃圾，ORM 对象/异常 traceback 常见），再调 glibc ``malloc_trim(0)`` 把空闲
堆归还 OS。

无副作用、可安全重复调用：glibc 不可用（非 glibc 平台）时静默跳过 trim，仅做 GC。

``gc.freeze`` 说明（``freeze_long_lived``）：全代 ``gc.collect()`` 是 stop-the-world
的——扫描期间整个进程的对象分配都被冻结，实测在真实大堆（几十万长生命周期对象）
上单次可达数百毫秒乃至秒级，叠加高频 trim 会把事件循环反复冻住，表现为「事件循环
停滞 N 秒」。启动稳定后把当时已存在的长生命周期对象（模块、配置、注册表等）一次性
``gc.freeze`` 移入永久代，后续全代扫描只遍历新增的临时对象，collect 与 trim 的停顿
随之降到毫秒级。
"""

from __future__ import annotations

import ctypes
import gc
import logging
import sys

logger = logging.getLogger(__name__)

# 默认分代阈值太激进（2000/10/10）：常驻进程里新生代很快触发全代扫描，而全代扫描在
# 大堆上就是一次 stop-the-world 冻结。把第 2 代阈值放大，让全代 GC 稀疏化，配合
# freeze_long_lived 把每次全代扫描的成本也压下去。
_GEN0_THRESHOLD = 5000
_GEN1_THRESHOLD = 20
_GEN2_THRESHOLD = 50

# 解析一次，进程内复用；非 glibc（如 musl / macOS）时为 None。
_malloc_trim = None
_resolved = False


def _resolve_malloc_trim():
    global _malloc_trim, _resolved
    if _resolved:
        return _malloc_trim
    _resolved = True
    if not sys.platform.startswith("linux"):
        return None
    try:
        libc = ctypes.CDLL("libc.so.6")
        _malloc_trim = libc.malloc_trim
    except (OSError, AttributeError):
        _malloc_trim = None
    return _malloc_trim


def release_memory(*, trim: bool = True, collect: bool = True) -> bool:
    """回收循环引用垃圾并归还空闲堆。返回是否执行了 ``malloc_trim``。

    ``trim=False`` 时只做 GC（便于测试或非 glibc 平台的显式降级）。
    ``collect=False`` 时跳过 ``gc.collect()``、只做 ``malloc_trim``：用于调用方只想归还
    空闲堆、不想付全代 GC 的 stop-the-world 代价（如每任务收尾的常规内存卫生）。
    """
    if collect:
        gc.collect()
    if not trim:
        return False
    fn = _resolve_malloc_trim()
    if fn is None:
        return False
    try:
        # 参数 0 表示从堆顶尽量释放所有空闲块。
        fn(0)
        return True
    except Exception:
        logger.debug("malloc_trim 调用失败，跳过", exc_info=True)
        return False


def freeze_long_lived() -> int:
    """把当前已存在的对象移入 GC 永久代，返回冻结对象数。

    在启动稳定后调用一次：此后全代 ``gc.collect()`` 不再扫描这些长生命周期对象
    （模块、配置、供应商注册表、启动期加载的项目元数据等），stop-the-world 的
    扫描范围随之只剩运行期新增的临时对象。实测在几十万长生命周期对象的堆上，
    全代 collect 从数百毫秒降到毫秒级，事件循环不再被周期性冻结。

    只影响 GC 的扫描范围，不改变对象的可达性与回收语义：被冻结的对象若之后变为
    不可达仍可正常回收，只是不参与后续分代计数。重复调用会把「当前新增的存活对象」
    再冻结一次，通常只在启动末尾调一次即可。非 CPython 实现或旧版本没有 ``gc.freeze``
    时静默跳过，返回 0。
    """
    freeze = getattr(gc, "freeze", None)
    if freeze is None:
        return 0
    try:
        freeze()
    except Exception:
        logger.debug("gc.freeze 调用失败，跳过", exc_info=True)
        return 0
    count = getattr(gc, "get_freeze_count", lambda: 0)()
    logger.info("GC 永久代已冻结 %d 个长生命周期对象，全代扫描只遍历运行期新增对象", count)
    return count


def tune_gc_thresholds() -> None:
    """放宽分代阈值，让全代 GC 更稀疏（配合 freeze 降低 stop-the-world 频率）。

    默认阈值（2000/10/10）在常驻重负载进程里会让全代扫描过于频繁。放宽后全代扫描
    次数下降，单次成本又因 ``freeze_long_lived`` 而很低，事件循环的周期性停顿随之
    收敛到毫秒级。
    """
    try:
        gc.set_threshold(_GEN0_THRESHOLD, _GEN1_THRESHOLD, _GEN2_THRESHOLD)
    except Exception:
        logger.debug("gc.set_threshold 调用失败，保持默认阈值", exc_info=True)


__all__ = ["freeze_long_lived", "release_memory", "tune_gc_thresholds"]
