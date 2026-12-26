"""详情响应缓存：渲染格式、命中条件、TTL 与容量淘汰。"""

from __future__ import annotations

import gzip
import json

import pytest

from server.services.project import project_detail_cache as cache


@pytest.fixture(autouse=True)
def reset_cache():
    cache.reset_project_detail_cache_for_tests()
    yield
    cache.reset_project_detail_cache_for_tests()


def _response(body: bytes = b'{"a":1}') -> cache.ProjectDetailResponse:
    return cache.ProjectDetailResponse(
        body=body,
        gzip_body=gzip.compress(body, compresslevel=6, mtime=0),
        etag='"etag-identity"',
        gzip_etag='"etag-gzip"',
    )


def test_render_produces_fastapi_shaped_json_and_matching_gzip():
    payload = {"project": {"title": "标题"}, "scripts": {"1": {"scenes": [1, 2]}}}
    rendered = cache.render_project_detail(payload)

    assert json.loads(rendered.body) == payload
    assert b" " not in rendered.body.split(b'"title"')[0]
    assert gzip.decompress(rendered.gzip_body) == rendered.body
    assert rendered.etag != rendered.gzip_etag
    assert rendered.etag_for(gzip_encoding=False) == rendered.etag
    assert rendered.etag_for(gzip_encoding=True) == rendered.gzip_etag


def test_lookup_requires_matching_path_locale_and_signature(tmp_path):
    response = _response()
    cache.store_project_detail(tmp_path, "zh", (("project.json", 1, 1),), response)

    signature = (("project.json", 1, 1),)
    assert cache.get_cached_project_detail(tmp_path, "zh", signature) is response
    assert cache.get_cached_project_detail(tmp_path, "en", signature) is None
    assert cache.get_cached_project_detail(tmp_path, "zh", (("project.json", 2, 2),)) is None


def test_lookup_expires_after_ttl(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "DETAIL_CACHE_TTL_SECONDS", -1)
    cache.store_project_detail(tmp_path, "zh", (), _response())

    assert cache.get_cached_project_detail(tmp_path, "zh", ()) is None


def test_lru_eviction_by_entry_count_keeps_recently_used(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "DETAIL_CACHE_MAX_ENTRIES", 2)
    monkeypatch.setattr(cache, "DETAIL_CACHE_MAX_BYTES", 10**9)
    for index in range(2):
        cache.store_project_detail(tmp_path / f"p{index}", "zh", (), _response())

    # 访问 p0 后 p1 成为最久未用；再写入 p2 应淘汰 p1。
    assert cache.get_cached_project_detail(tmp_path / "p0", "zh", ()) is not None
    cache.store_project_detail(tmp_path / "p2", "zh", (), _response())

    assert cache.get_cached_project_detail(tmp_path / "p1", "zh", ()) is None
    assert cache.get_cached_project_detail(tmp_path / "p0", "zh", ()) is not None
    assert cache.get_cached_project_detail(tmp_path / "p2", "zh", ()) is not None


def test_byte_budget_eviction_keeps_latest_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "DETAIL_CACHE_MAX_ENTRIES", 16)
    monkeypatch.setattr(cache, "DETAIL_CACHE_MAX_BYTES", 1)
    cache.store_project_detail(tmp_path, "zh", (), _response(b'{"first":1}'))
    cache.store_project_detail(tmp_path, "zh", (("a", 1, 1),), _response(b'{"second":2}'))

    # 字节预算只够一项：旧项被淘汰，刚写入项保留且字节计数不为负。
    assert cache.get_cached_project_detail(tmp_path, "zh", (("a", 1, 1),)) is not None
    assert cache._cache_bytes == cache._cache[next(iter(cache._cache))].cost


def test_overwrite_replaces_entry_without_leaking_byte_count(tmp_path):
    cache.store_project_detail(tmp_path, "zh", (), _response(b"aaa"))
    cache.store_project_detail(tmp_path, "zh", (), _response(b"bbbbbbbb"))

    assert cache._cache_bytes == sum(
        len(entry.response.body) + len(entry.response.gzip_body) for entry in cache._cache.values()
    )
