"""项目详情响应缓存与条件请求（304）。

锁定四件事：同签名同语言复用渲染结果（不重读摘要/剧本）、ETag 命中返回 304、
项目文件变化使缓存失效、语言之间互不复用；另覆盖预压缩 gzip 分支的字节与 ETag。
"""

from __future__ import annotations

import json

from tests.integration.server.routers.projects_router_support import (
    _FakePM,
    _FakeSummaries,
    build_projects_client,
)


class _CountingSummaries(_FakeSummaries):
    def __init__(self):
        super().__init__()
        self.calls = 0

    def get_project_summary(self, name, **kwargs):
        self.calls += 1
        return super().get_project_summary(name, **kwargs)


def _seed_disk_project(pm: _FakePM, name: str = "ready") -> None:
    """在替身的项目目录里落一份真实的 project.json，让文件签名能随盘上变化。"""
    project_dir = pm.base / name
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "project.json").write_text(json.dumps(pm.project_data[name]), encoding="utf-8")


def test_second_request_reuses_cached_response_without_recomputing(tmp_path, monkeypatch):
    pm = _FakePM(tmp_path)
    _seed_disk_project(pm)
    summaries = _CountingSummaries()
    client = build_projects_client(monkeypatch, pm, summaries)

    with client:
        first = client.get("/api/v1/projects/ready", headers={"Accept-Encoding": "identity"})
        second = client.get("/api/v1/projects/ready", headers={"Accept-Encoding": "identity"})

    assert first.status_code == second.status_code == 200
    assert first.content == second.content
    assert first.headers["etag"] == second.headers["etag"]
    assert first.headers["cache-control"] == "private, no-cache"
    assert summaries.calls == 1


def test_matching_if_none_match_returns_304(tmp_path, monkeypatch):
    pm = _FakePM(tmp_path)
    _seed_disk_project(pm)
    summaries = _CountingSummaries()
    client = build_projects_client(monkeypatch, pm, summaries)

    with client:
        first = client.get("/api/v1/projects/ready", headers={"Accept-Encoding": "identity"})
        etag = first.headers["etag"]
        revalidated = client.get(
            "/api/v1/projects/ready",
            headers={"Accept-Encoding": "identity", "If-None-Match": etag},
        )

    assert revalidated.status_code == 304
    assert revalidated.content == b""
    assert revalidated.headers["etag"] == etag
    assert summaries.calls == 1


def test_file_change_invalidates_cache(tmp_path, monkeypatch):
    pm = _FakePM(tmp_path)
    _seed_disk_project(pm)
    summaries = _CountingSummaries()
    client = build_projects_client(monkeypatch, pm, summaries)

    with client:
        first = client.get("/api/v1/projects/ready", headers={"Accept-Encoding": "identity"})
        pm.project_data["ready"]["title"] = "Changed"
        (pm.base / "ready" / "project.json").write_text(json.dumps(pm.project_data["ready"]), encoding="utf-8")
        second = client.get("/api/v1/projects/ready", headers={"Accept-Encoding": "identity"})

    assert first.json()["project"]["title"] != "Changed"
    assert second.json()["project"]["title"] == "Changed"
    assert first.headers["etag"] != second.headers["etag"]
    assert summaries.calls == 2


def test_locales_are_cached_separately(tmp_path, monkeypatch):
    pm = _FakePM(tmp_path)
    _seed_disk_project(pm)
    summaries = _CountingSummaries()
    client = build_projects_client(monkeypatch, pm, summaries)

    with client:
        zh = client.get(
            "/api/v1/projects/ready",
            headers={"Accept-Language": "zh", "Accept-Encoding": "identity"},
        )
        en = client.get(
            "/api/v1/projects/ready",
            headers={"Accept-Language": "en", "Accept-Encoding": "identity"},
        )

    assert zh.status_code == en.status_code == 200
    # zh 的缓存不能喂给 en：两种语言各算一次。
    assert summaries.calls == 2


def test_gzip_branch_returns_precompressed_bytes_with_own_etag(tmp_path, monkeypatch):
    pm = _FakePM(tmp_path)
    _seed_disk_project(pm)
    client = build_projects_client(monkeypatch, pm)

    with client:
        plain = client.get("/api/v1/projects/ready", headers={"Accept-Encoding": "identity"})
        compressed = client.get("/api/v1/projects/ready", headers={"Accept-Encoding": "gzip"})
        revalidated = client.get(
            "/api/v1/projects/ready",
            headers={"Accept-Encoding": "gzip", "If-None-Match": compressed.headers["etag"]},
        )

    assert compressed.headers["content-encoding"] == "gzip"
    assert compressed.headers["etag"] != plain.headers["etag"]
    # TestClient 已按 Content-Encoding 解压；压缩字节本身在单元测试中校验。
    assert json.loads(compressed.content) == plain.json()
    assert revalidated.status_code == 304
