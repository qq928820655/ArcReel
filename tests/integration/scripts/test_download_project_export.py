"""下载脚本按清单拉取：内联解码、公开/受保护端点鉴权、摘要校验与 ZIP 打包。"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from scripts.download_project_export import ManifestEntry, download_export, fetch_manifest

TOKEN = "secret-token"
PUBLIC_BODY = b"public-media"
PROTECTED_BODY = b"protected-media"
INLINE_BODY = b'{"title": "Demo"}'


def _manifest_payload() -> dict[str, Any]:
    compressed = gzip.compress(INLINE_BODY)
    return {
        "project_name": "demo",
        "scope": "current",
        "manifest": {"format_version": 2, "project_name": "demo", "scope": "current"},
        "download_name": "demo-20261217.zip",
        "urls": {
            "public": "/api/v1/files/{project}/{path}",
            "protected": "/api/v1/projects/{project}/file-view/content?path={path}&download=1",
        },
        "entries": [
            {
                "path": "project.json",
                "size": len(INLINE_BODY),
                "sha256": hashlib.sha256(INLINE_BODY).hexdigest(),
                "mode": "inline",
                "content_base64": base64.b64encode(compressed).decode(),
                "content_encoding": "gzip",
            },
            {
                "path": "storyboards/scene.png",
                "size": len(PUBLIC_BODY),
                "sha256": hashlib.sha256(PUBLIC_BODY).hexdigest(),
                "mode": "public",
            },
            {
                "path": "output/final.mp4",
                "size": len(PROTECTED_BODY),
                "sha256": hashlib.sha256(PROTECTED_BODY).hexdigest(),
                "mode": "protected",
            },
            {
                "path": "arcreel-memory/MEMORY.md",
                "size": len(INLINE_BODY),
                "sha256": hashlib.sha256(INLINE_BODY).hexdigest(),
                "mode": "inline",
                "source_path": ".arcreel/memory/MEMORY.md",
                "content_base64": base64.b64encode(INLINE_BODY).decode(),
            },
        ],
    }


@pytest.fixture
def export_server():
    """最小 HTTP 服务：清单端点要 Bearer，公开媒体端点匿名可读，受保护端点也要 Bearer。"""
    requests: list[tuple[str, str, str | None]] = []
    payload = _manifest_payload()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            requests.append(("POST", self.path, self.headers.get("authorization")))
            if self.path.startswith("/api/v1/projects/demo/export/manifest"):
                if self.headers.get("authorization") != f"Bearer {TOKEN}":
                    self.send_response(401)
                    self.end_headers()
                    return
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_GET(self) -> None:
            requests.append(("GET", self.path, self.headers.get("authorization")))
            if self.path == "/api/v1/files/demo/storyboards/scene.png":
                body = PUBLIC_BODY
            elif self.path.startswith("/api/v1/projects/demo/file-view/content"):
                if self.headers.get("authorization") != f"Bearer {TOKEN}":
                    self.send_response(401)
                    self.end_headers()
                    return
                body = PROTECTED_BODY
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", requests
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.local_port
def test_download_export_writes_directory_with_verified_bytes(tmp_path: Path, export_server) -> None:
    server, requests = export_server

    project_dir, payload = download_export(
        server=server,
        token=TOKEN,
        project="demo",
        scope="current",
        output=tmp_path / "out",
        concurrency=2,
    )

    assert project_dir == tmp_path / "out" / "demo"
    assert (project_dir / "project.json").read_bytes() == INLINE_BODY
    assert (project_dir / "storyboards" / "scene.png").read_bytes() == PUBLIC_BODY
    assert (project_dir / "output" / "final.mp4").read_bytes() == PROTECTED_BODY
    assert (project_dir / "arcreel-memory" / "MEMORY.md").read_bytes() == INLINE_BODY
    assert json.loads((project_dir / "arcreel-export.json").read_text(encoding="utf-8")) == payload["manifest"]
    assert payload["entries"]

    # 公开端点不带 Bearer，受保护端点带 Bearer；清单请求本身也带 Bearer
    auth = {(method, path): header for method, path, header in requests}
    assert auth[("GET", "/api/v1/files/demo/storyboards/scene.png")] is None
    protected_path = next(path for method, path in auth if path.startswith("/api/v1/projects/demo/file-view/content"))
    assert auth[("GET", protected_path)] == f"Bearer {TOKEN}"
    manifest_request = next(item for item in requests if item[0] == "POST")
    assert manifest_request[2] == f"Bearer {TOKEN}"


@pytest.mark.local_port
def test_download_export_packs_importable_zip(tmp_path: Path, export_server) -> None:
    server, _ = export_server

    archive_path, _ = download_export(
        server=server,
        token=TOKEN,
        project="demo",
        scope="current",
        output=tmp_path / "out",
        concurrency=2,
        make_zip=True,
    )

    assert archive_path == tmp_path / "out" / "demo-20261217.zip"
    with zipfile.ZipFile(archive_path) as archive:
        names = set(archive.namelist())
        assert "demo/arcreel-export.json" in names
        assert "demo/project.json" in names
        assert "demo/storyboards/scene.png" in names
        assert "demo/output/final.mp4" in names
        assert "demo/arcreel-memory/MEMORY.md" in names
        assert archive.read("demo/project.json") == INLINE_BODY
        assert archive.read("demo/output/final.mp4") == PROTECTED_BODY


@pytest.mark.local_port
def test_download_export_rejects_digest_mismatch(tmp_path: Path, export_server, monkeypatch) -> None:
    server, _ = export_server
    payload = _manifest_payload()
    for entry in payload["entries"]:
        if entry["path"] == "storyboards/scene.png":
            entry["sha256"] = "0" * 64

    import scripts.download_project_export as script

    monkeypatch.setattr(script, "fetch_manifest", lambda *args, **kwargs: payload)

    with pytest.raises(RuntimeError, match="摘要不符"):
        download_export(
            server=server,
            token=TOKEN,
            project="demo",
            scope="current",
            output=tmp_path / "out",
            concurrency=1,
        )
    assert not (tmp_path / "out" / "demo" / "storyboards" / "scene.png").exists()


@pytest.mark.local_port
def test_fetch_manifest_uses_post_and_bearer(tmp_path: Path, export_server) -> None:
    server, requests = export_server

    payload = fetch_manifest(server, TOKEN, "demo", "current", timeout=10)

    assert payload["project_name"] == "demo"
    assert requests[0][0] == "POST"
    assert requests[0][2] == f"Bearer {TOKEN}"


def test_manifest_entry_decodes_gzip_and_plain_inline_bytes() -> None:
    plain = ManifestEntry.from_payload(
        {
            "path": "a.txt",
            "size": 3,
            "sha256": hashlib.sha256(b"abc").hexdigest(),
            "mode": "inline",
            "content_base64": base64.b64encode(b"abc").decode(),
        }
    )
    assert plain.content == b"abc"
    assert plain.source_path is None

    packed = gzip.compress(b"hello")
    decoded = ManifestEntry.from_payload(
        {
            "path": "b.txt",
            "size": 5,
            "sha256": hashlib.sha256(b"hello").hexdigest(),
            "mode": "inline",
            "source_path": ".arcreel/memory/b.txt",
            "content_base64": base64.b64encode(packed).decode(),
            "content_encoding": "gzip",
        }
    )
    assert decoded.content == b"hello"
    assert decoded.source_path == ".arcreel/memory/b.txt"


def test_download_export_rejects_tampered_inline_bytes(tmp_path: Path, monkeypatch) -> None:
    payload = _manifest_payload()
    payload["entries"][0]["sha256"] = "0" * 64
    import scripts.download_project_export as script

    monkeypatch.setattr(script, "fetch_manifest", lambda *args, **kwargs: payload)

    with pytest.raises(RuntimeError, match="内联字节与摘要不符"):
        download_export(
            server="http://127.0.0.1:1",
            token=TOKEN,
            project="demo",
            scope="current",
            output=tmp_path / "out",
            concurrency=1,
        )
