"""按导出清单多线程拉取项目原始文件，落盘成可直接导入的项目目录或 ZIP 归档。

服务端 ``POST /api/v1/projects/{name}/export/manifest`` 返回与 ZIP 导出同口径的清单：
修复/裁剪后的结构文件内联携带字节，其余文件给出相对路径、大小、sha256 与下载方式
（``public`` 走匿名媒体端点、``protected`` 走带 Bearer 的文件视图端点）。本脚本按清单
并发拉取、逐文件校验大小与摘要，然后按归档布局写成 ``<输出>/<项目名>/...`` 目录，或
打包成 ZIP（含 ``arcreel-export.json`` 信封与 ``arcreel-memory/`` 旁路目录）。

用法：
    uv run python scripts/download_project_export.py \\
        --server http://127.0.0.1:1241 --token "$ARCREEL_TOKEN" \\
        --project proj-ae5583bf --scope current --output /data/export --zip

``--token`` 是管理员登录 token（登录接口 ``POST /api/v1/auth/token`` 签发的 Bearer）。
只下载不打包时省略 ``--zip``。
"""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import json
import os
import sys
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_CONCURRENCY = 8
CHUNK_SIZE = 1024 * 1024


@dataclass(frozen=True)
class ManifestEntry:
    """清单里的一条文件：归档内相对路径、大小、摘要、下载方式与内联字节。"""

    path: str
    size: int
    sha256: str
    mode: str
    source_path: str | None
    content: bytes | None

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> ManifestEntry:
        raw = payload.get("content_base64")
        content: bytes | None = None
        if isinstance(raw, str):
            decoded = base64.b64decode(raw)
            content = gzip.decompress(decoded) if payload.get("content_encoding") == "gzip" else decoded
        source = payload.get("source_path")
        return cls(
            path=str(payload["path"]),
            size=int(payload["size"]),
            sha256=str(payload["sha256"]),
            mode=str(payload["mode"]),
            source_path=str(source) if isinstance(source, str) else None,
            content=content,
        )


def _quote_path(path: str) -> str:
    return urllib.parse.quote(path, safe="/")


def _download_url(base: str, urls: dict[str, str], project: str, entry: ManifestEntry) -> tuple[str, bool]:
    """按条目模式拼出下载地址，返回 (URL, 是否需要 Bearer)。"""
    source = entry.source_path or entry.path
    template = urls["protected"] if entry.mode == "protected" else urls["public"]
    path = template.replace("{project}", urllib.parse.quote(project, safe=""))
    if entry.mode == "protected":
        path = path.replace("{path}", urllib.parse.quote(source, safe=""))
    else:
        path = path.replace("{path}", _quote_path(source))
    return base.rstrip("/") + path, entry.mode == "protected"


def _stream_download(
    url: str,
    *,
    token: str | None,
    destination: Path,
    expected_size: int,
    expected_sha256: str,
    timeout: float,
) -> None:
    """下载到同目录临时文件，边写边算摘要，校验通过后原子换入。"""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    request = urllib.request.Request(url, headers=headers)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp = destination.with_name(f".{destination.name}.part-{os.getpid()}-{threading.get_ident()}")
    digest = hashlib.sha256()
    size = 0
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response, temp.open("wb") as handle:
            while chunk := response.read(CHUNK_SIZE):
                digest.update(chunk)
                handle.write(chunk)
                size += len(chunk)
        if size != expected_size:
            raise ValueError(f"大小不符：期望 {expected_size}，实际 {size}")
        if digest.hexdigest() != expected_sha256:
            raise ValueError(f"摘要不符：期望 {expected_sha256}，实际 {digest.hexdigest()}")
        os.replace(temp, destination)
    finally:
        if temp.exists():
            temp.unlink(missing_ok=True)


def fetch_manifest(server: str, token: str, project: str, scope: str, *, timeout: float) -> dict[str, Any]:
    url = f"{server.rstrip('/')}/api/v1/projects/{urllib.parse.quote(project, safe='')}/export/manifest?scope={scope}"
    request = urllib.request.Request(url, method="POST", headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def _write_entry(
    root: Path, entry: ManifestEntry, *, server: str, token: str, urls: dict[str, str], project: str, timeout: float
) -> None:
    destination = root / entry.path
    if entry.mode == "inline":
        assert entry.content is not None
        if len(entry.content) != entry.size or hashlib.sha256(entry.content).hexdigest() != entry.sha256:
            raise ValueError(f"内联字节与摘要不符：{entry.path}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(entry.content)
        return
    url, needs_auth = _download_url(server, urls, project, entry)
    _stream_download(
        url,
        token=token if needs_auth else None,
        destination=destination,
        expected_size=entry.size,
        expected_sha256=entry.sha256,
        timeout=timeout,
    )


def download_export(
    *,
    server: str,
    token: str,
    project: str,
    scope: str,
    output: Path,
    concurrency: int = DEFAULT_CONCURRENCY,
    timeout: float = 300.0,
    make_zip: bool = False,
    progress: Callable[[int, int, str], None] | None = None,
) -> tuple[Path, dict[str, Any]]:
    """拉取清单里的全部条目到 ``<output>/<project>/``；返回（项目目录或 ZIP 路径，清单）。"""
    payload = fetch_manifest(server, token, project, scope, timeout=timeout)
    entries = [ManifestEntry.from_payload(item) for item in payload["entries"]]
    urls: dict[str, str] = payload["urls"]
    project_root = output / project
    project_root.mkdir(parents=True, exist_ok=True)

    manifest_path = project_root / "arcreel-export.json"
    manifest_path.write_text(json.dumps(payload["manifest"], ensure_ascii=False, indent=2), encoding="utf-8")

    failures: list[tuple[str, BaseException]] = []
    done = 0
    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        futures = {
            pool.submit(
                _write_entry,
                project_root,
                entry,
                server=server,
                token=token,
                urls=urls,
                project=project,
                timeout=timeout,
            ): entry
            for entry in entries
        }
        for future in as_completed(futures):
            entry = futures[future]
            try:
                future.result()
            except BaseException as exc:
                failures.append((entry.path, exc))
            done += 1
            if progress is not None:
                progress(done, len(entries), entry.path)
    if failures:
        lines = [f"{path}: {exc}" for path, exc in failures[:20]]
        raise RuntimeError(f"{len(failures)} 个文件下载失败：\n" + "\n".join(lines))

    if not make_zip:
        return project_root, payload

    zip_path = output / str(payload.get("download_name") or f"{project}.zip")
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for current_dir, dirnames, filenames in os.walk(project_root):
            current = Path(current_dir)
            relative_dir = current.relative_to(project_root)
            dirnames.sort()
            if relative_dir != Path("."):
                archive.writestr(
                    zipfile.ZipInfo(f"{project}/{relative_dir.as_posix().rstrip('/')}/"),
                    b"",
                )
            for filename in sorted(filenames):
                source = current / filename
                if relative_dir == Path(".") and filename == "arcreel-export.json":
                    continue
                archive.write(source, arcname=f"{project}/{Path(relative_dir, filename).as_posix()}")
        archive.write(manifest_path, arcname=f"{project}/arcreel-export.json")
    return zip_path, payload


def _parse_args(argv: Iterable[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--server", required=True, help="ArcReel 服务地址，如 http://127.0.0.1:1241")
    parser.add_argument("--token", required=True, help="管理员登录 token（Bearer）")
    parser.add_argument("--project", required=True, help="项目名")
    parser.add_argument("--scope", choices=["current", "full"], default="current")
    parser.add_argument("--output", required=True, type=Path, help="输出目录")
    parser.add_argument("--zip", action="store_true", help="拉取后打包成 ZIP 归档")
    parser.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY)
    parser.add_argument("--timeout", type=float, default=300.0)
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Iterable[str] | None = None) -> int:
    args = _parse_args(argv)
    started = time.monotonic()

    def report(done: int, total: int, path: str) -> None:
        if done % 50 == 0 or done == total:
            print(f"[{done}/{total}] {path}", file=sys.stderr, flush=True)

    result, payload = download_export(
        server=args.server,
        token=args.token,
        project=args.project,
        scope=args.scope,
        output=args.output,
        concurrency=args.concurrency,
        timeout=args.timeout,
        make_zip=args.zip,
        progress=report,
    )
    elapsed = time.monotonic() - started
    total_bytes = sum(int(entry["size"]) for entry in payload["entries"])
    print(f"完成：{result}（{len(payload['entries'])} 个文件，{total_bytes / 2**30:.2f} GiB，{elapsed:.1f}s）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
