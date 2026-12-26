"""项目详情响应的进程级缓存：按项目文件签名与请求语言复用已渲染的 JSON 与 gzip 字节。

详情端点（``GET /projects/{name}``）一次响应要读全部剧本、合并摘要投影、算资产指纹并序列化
数 MB JSON；项目无变化期间前端仍会随 SSE 事件与页面切换反复拉取。签名不变时响应内容只由
语言决定，因此按 ``(项目路径, 语言, 签名)`` 缓存渲染结果，命中直接返回字节，不再读盘与重算。

缓存值与现有 ``WorkflowStateService`` 摘要缓存同口径：签名担保正确性（覆盖项目元数据、
剧本、媒体与产物清单），TTL 只用于回收长期不访问的内存；容量按字节与条目数双重设限，
超出按最近最少使用淘汰，避免多项目多语言下常驻数 GB。
"""

from __future__ import annotations

import gzip
import hashlib
import json
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi.encoders import jsonable_encoder

#: 项目文件签名：``(相对路径, 大小, mtime_ns)`` 元组，与 ``lib.workflow.workflow_state.project_signature`` 同口径。
ProjectSignature = tuple[tuple[str, int, int], ...]

#: 缓存存活时长：仅作兜底回收，正确性由签名担保（与摘要缓存同值）。
DETAIL_CACHE_TTL_SECONDS = 600.0

#: 单份详情的未压缩 JSON 与 gzip 字节合计上限约 8.75MB（7.5MB 响应实测），按 64MB 封顶。
DETAIL_CACHE_MAX_BYTES = 64 * 1024 * 1024
DETAIL_CACHE_MAX_ENTRIES = 16


@dataclass(frozen=True)
class ProjectDetailResponse:
    """一份已渲染的详情响应：原文、gzip 字节与两种编码各自的强 ETag。

    ETag 按实际字节内容哈希并区分编码：identity 与 gzip 是不同表示（字节不同），共用同一
    强 ETag 会违反强校验器的语义，也会让带 If-None-Match 的未压缩请求误命中 304。
    """

    body: bytes
    gzip_body: bytes
    etag: str
    gzip_etag: str

    def etag_for(self, *, gzip_encoding: bool) -> str:
        return self.gzip_etag if gzip_encoding else self.etag


@dataclass(frozen=True)
class _CacheEntry:
    signature: ProjectSignature
    response: ProjectDetailResponse
    stored_at: float
    cost: int


_cache: OrderedDict[tuple[str, str], _CacheEntry] = OrderedDict()
_cache_bytes = 0
_lock = threading.Lock()


def render_project_detail(payload: Any) -> ProjectDetailResponse:
    """把详情负载渲染为与 FastAPI 默认 JSONResponse 同字节的 JSON，并预算好 gzip 与 ETag。

    调用方放在工作线程里执行：``jsonable_encoder`` 与数 MB 的 ``json.dumps`` / gzip 都是纯
    CPU，留在事件循环会阻塞其它请求。
    """
    body = json.dumps(
        jsonable_encoder(payload),
        ensure_ascii=False,
        allow_nan=False,
        indent=None,
        separators=(",", ":"),
    ).encode("utf-8")
    gzip_body = gzip.compress(body, compresslevel=6, mtime=0)
    etag = f'"{hashlib.sha256(body).hexdigest()}"'
    gzip_etag = f'"{hashlib.sha256(gzip_body).hexdigest()}"'
    return ProjectDetailResponse(body=body, gzip_body=gzip_body, etag=etag, gzip_etag=gzip_etag)


def get_cached_project_detail(
    project_path: Path,
    locale: str,
    signature: ProjectSignature,
) -> ProjectDetailResponse | None:
    """签名一致且未过 TTL 时返回缓存的详情响应，否则返回 ``None``。"""
    global _cache_bytes
    key = (str(project_path.resolve()), locale)
    now = time.monotonic()
    with _lock:
        entry = _cache.get(key)
        if entry is None:
            return None
        if entry.signature != signature or now - entry.stored_at >= DETAIL_CACHE_TTL_SECONDS:
            _cache.pop(key, None)
            _cache_bytes -= entry.cost
            return None
        _cache.move_to_end(key)
        return entry.response


def store_project_detail(
    project_path: Path,
    locale: str,
    signature: ProjectSignature,
    response: ProjectDetailResponse,
) -> None:
    """写入（或覆盖）本项目该语言的最新响应，并按容量上限淘汰最久未用条目。"""
    global _cache_bytes
    key = (str(project_path.resolve()), locale)
    cost = len(response.body) + len(response.gzip_body)
    with _lock:
        previous = _cache.pop(key, None)
        if previous is not None:
            _cache_bytes -= previous.cost
        _cache[key] = _CacheEntry(
            signature=signature,
            response=response,
            stored_at=time.monotonic(),
            cost=cost,
        )
        _cache_bytes += cost
        while len(_cache) > 1 and (len(_cache) > DETAIL_CACHE_MAX_ENTRIES or _cache_bytes > DETAIL_CACHE_MAX_BYTES):
            _old_key, evicted = _cache.popitem(last=False)
            _cache_bytes -= evicted.cost


def reset_project_detail_cache_for_tests() -> None:
    """测试隔离用：清空详情响应缓存与字节计数，不改变生产行为。"""
    global _cache_bytes
    with _lock:
        _cache.clear()
        _cache_bytes = 0
