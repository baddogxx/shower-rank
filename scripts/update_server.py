#!/usr/bin/env python3
"""shower-rank 本地更新源：只读静态 HTTP 服务（仅标准库）。

用途
----
本地验收、内网/离线演示，或临时托管 `release/update/` 目录。生产环境请把
`release/update/stable/` 下的文件原样上传到任意支持 HTTPS 的静态托管
（OSS / COS / GitHub Releases / Nginx / S3 等），不建议长期用本脚本对外服务。

用法（在 shower-rank 项目根目录）::

    .venv\\Scripts\\python.exe scripts\\update_server.py --port 8765
    .venv\\Scripts\\python.exe scripts\\update_server.py --dir ..\\release\\update --port 8765

默认目录是 `<项目根>/../release/update`（即 `release/update`），默认只监听
127.0.0.1。服务内容：

* ``GET /health``                 -> JSON 健康检查（含可用 manifest 列表）
* ``GET /``                       -> JSON 索引（只读列出目录内文件）
* ``GET /stable/manifest.json``   -> 文件（支持 HEAD 与单段 Range）
* ``GET /stable/manifest.json.sig``、``/stable/app-0.3.0.zip``、``/stable/runtime-*.zip`` ...

约束
----
* 只读：除 GET/HEAD 外一律 405；不会写入、删除或列目录以外的任何操作。
* 防路径穿越：拒绝 ``..``、反斜杠、NUL/控制字符、隐藏段（以 ``.`` 开头）、
  含 ``:`` 的段（Windows 盘符/ADS），且解析后的真实路径必须仍在 ``--dir`` 内
  （符号链接逃逸也会被拒绝）。
* 大文件流式输出，不整块读入内存；支持单段 ``Range: bytes=a-b``（断点续传）。
* manifest 与 .sig 使用 ``Cache-Control: no-cache``，避免发布后客户端读到旧清单。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from email.utils import formatdate
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DIR = PROJECT_ROOT.parent / "release" / "update"
SERVICE_NAME = "shower-rank-update-server"
CHUNK_SIZE = 256 * 1024

CONTENT_TYPES = {
    ".json": "application/json; charset=utf-8",
    ".sig": "text/plain; charset=us-ascii",
    ".zip": "application/zip",
    ".txt": "text/plain; charset=utf-8",
    ".sha256": "text/plain; charset=utf-8",
    ".pem": "application/x-pem-file",
}
# 不缓存清单/签名；zip 等大文件允许短缓存（发布新版本时文件名随版本变化）。
NO_CACHE_NAMES = {"manifest.json", "manifest.json.sig"}
CACHEABLE_SUFFIXES = {".zip"}

_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


# ---------------------------------------------------------------------------
# 路径与索引
# ---------------------------------------------------------------------------
def _safe_parts(url_path: str) -> list[str] | None:
    """把请求路径拆成安全的相对路径段；非法返回 None。"""
    raw_path = urllib.parse.urlsplit(url_path).path
    try:
        decoded = urllib.parse.unquote(raw_path, errors="strict")
    except UnicodeDecodeError:
        return None
    if not decoded.startswith("/"):
        return None
    if "\x00" in decoded or "\\" in decoded:
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in decoded):
        return None
    parts: list[str] = []
    for piece in decoded.split("/"):
        if piece in ("", "."):
            continue
        if piece == ".." or piece.startswith(".") or ":" in piece:
            return None
        parts.append(piece)
    return parts


def resolve_static_path(root: Path, parts: list[str]) -> Path | None:
    """把安全的相对路径段解析为 root 内的真实文件；越界/不存在返回 None。"""
    if not parts:
        return None
    candidate = root.joinpath(*parts)
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    try:
        resolved.relative_to(root)
    except ValueError:
        return None
    if not resolved.is_file():
        return None
    return resolved


def _list_files(root: Path) -> list[str]:
    files: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        current = Path(dirpath)
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            try:
                rel = (current / name).relative_to(root).as_posix()
            except ValueError:
                continue
            files.append(rel)
    return sorted(files)


def _manifest_entries(root: Path, host: str, port: int) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        if "manifest.json" not in filenames:
            continue
        current = Path(dirpath)
        try:
            rel = current.relative_to(root).as_posix()
        except ValueError:
            continue
        prefix = "" if rel == "." else rel.rstrip("/") + "/"
        entries.append(
            {
                "channel_dir": rel,
                "manifest_url": f"http://{host}:{port}/{prefix}manifest.json",
                "signature_url": f"http://{host}:{port}/{prefix}manifest.json.sig",
                "has_signature": (current / "manifest.json.sig").is_file(),
            }
        )
    return entries


def _index_payload(server: "UpdateServer") -> dict[str, Any]:
    host, port = server.public_address
    files = _list_files(server.root)
    return {
        "service": SERVICE_NAME,
        "status": "ok",
        "read_only": True,
        "files": files,
        "manifests": _manifest_entries(server.root, host, port),
        "time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _health_payload(server: "UpdateServer") -> dict[str, Any]:
    host, port = server.public_address
    manifests = _manifest_entries(server.root, host, port)
    return {
        "status": "ok",
        "service": SERVICE_NAME,
        "time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "manifest_urls": [m["manifest_url"] for m in manifests],
    }


# ---------------------------------------------------------------------------
# HTTP 处理
# ---------------------------------------------------------------------------
class UpdateRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ShowerRankUpdateServer/1.0"
    sys_version = ""

    # -- 输出辅助 ---------------------------------------------------------
    def _common_headers(self, content_type: str, content_length: int) -> None:
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(content_length))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Connection", "close")
        self.close_connection = True

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        extra_headers: dict[str, str] | None = None,
        head_only: bool = False,
    ) -> None:
        self.send_response(status)
        self._common_headers(content_type, len(body))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if not head_only and self.command != "HEAD":
            try:
                self.wfile.write(body)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        *,
        head_only: bool = False,
    ) -> None:
        body = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8", head_only=head_only)

    def _send_error_json(self, status: int, message: str, *, extra_headers: dict[str, str] | None = None) -> None:
        body = (
            json.dumps(
                {"ok": False, "status": int(status), "error": message, "service": SERVICE_NAME},
                ensure_ascii=False,
                indent=2,
            )
            + "\n"
        ).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8", extra_headers=extra_headers)

    # -- 日志 -------------------------------------------------------------
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - 与基类签名一致
        if getattr(self.server, "quiet", False):
            return
        stamp = datetime.now().strftime("%H:%M:%S")
        sys.stderr.write(f"[update-server {stamp}] {self.address_string()} {format % args}\n")
        sys.stderr.flush()

    # -- 方法入口 ---------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        self._handle(head_only=False)

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle(head_only=True)

    def _method_not_allowed(self) -> None:
        body = json.dumps(
            {"ok": False, "status": 405, "error": "read-only server: only GET/HEAD are allowed", "service": SERVICE_NAME}
        ).encode("utf-8")
        self._send_bytes(
            HTTPStatus.METHOD_NOT_ALLOWED,
            body,
            "application/json; charset=utf-8",
            extra_headers={"Allow": "GET, HEAD"},
        )

    def do_POST(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_PUT(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_DELETE(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_PATCH(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_TRACE(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_CONNECT(self) -> None:  # noqa: N802
        self._method_not_allowed()

    # -- GET/HEAD ---------------------------------------------------------
    def _handle(self, *, head_only: bool) -> None:
        server: UpdateServer = self.server  # type: ignore[assignment]
        raw_path = urllib.parse.urlsplit(self.path).path

        if raw_path in ("/health", "/health/"):
            self._send_json(HTTPStatus.OK, _health_payload(server), head_only=head_only)
            return
        if raw_path in ("/", ""):
            self._send_json(HTTPStatus.OK, _index_payload(server), head_only=head_only)
            return

        parts = _safe_parts(self.path)
        if parts is None:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "invalid path")
            return
        target = resolve_static_path(server.root, parts)
        if target is None:
            self._send_error_json(HTTPStatus.NOT_FOUND, "not found")
            return

        try:
            st = target.stat()
        except OSError:
            self._send_error_json(HTTPStatus.NOT_FOUND, "not found")
            return
        size = st.st_size
        etag = f'"{st.st_mtime_ns:x}-{size:x}"'
        last_modified = formatdate(st.st_mtime, usegmt=True)
        suffix = target.suffix.lower()
        content_type = CONTENT_TYPES.get(suffix, "application/octet-stream")
        if target.name in NO_CACHE_NAMES:
            cache_control = "no-cache, no-store, must-revalidate"
        elif suffix in CACHEABLE_SUFFIXES:
            cache_control = "public, max-age=300"
        else:
            cache_control = "no-cache"

        # If-None-Match：仅对可缓存文件生效（清单永远重新下载）。
        inm = self.headers.get("If-None-Match")
        if inm and target.name not in NO_CACHE_NAMES and inm.strip() == etag:
            self.send_response(HTTPStatus.NOT_MODIFIED)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache_control)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.close_connection = True
            self.end_headers()
            return

        # Range 解析（仅单段）。
        start, end = 0, size - 1
        status = HTTPStatus.OK
        range_header = self.headers.get("Range")
        if range_header is not None and size > 0:
            m = _RANGE_RE.match(range_header.strip())
            valid = False
            if m and (m.group(1) or m.group(2)):
                first, last = m.group(1), m.group(2)
                if first == "":
                    # 后缀范围：最后 N 字节
                    length = int(last)
                    if length > 0:
                        start = max(size - length, 0)
                        end = size - 1
                        valid = True
                else:
                    start = int(first)
                    end = int(last) if last else size - 1
                    if 0 <= start <= end:
                        end = min(end, size - 1)
                        valid = start < size
            if not valid:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.close_connection = True
                self.end_headers()
                return
            status = HTTPStatus.PARTIAL_CONTENT

        length = end - start + 1 if size > 0 else 0
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("ETag", etag)
        self.send_header("Last-Modified", last_modified)
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Connection", "close")
        self.close_connection = True
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()

        if head_only or self.command == "HEAD" or length == 0:
            return
        try:
            with open(target, "rb") as fh:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(CHUNK_SIZE, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # 客户端提前断开（例如更新器取消下载）——不是服务器错误。
            pass
        except OSError as exc:
            self.log_message("读取 %s 失败: %s", target, exc)


class UpdateServer(ThreadingHTTPServer):
    """带根目录与展示地址的 ThreadingHTTPServer。"""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], root: Path, *, quiet: bool = False) -> None:
        self.root = root.resolve()
        self.quiet = quiet
        self.public_address: tuple[str, int] = (server_address[0], int(server_address[1]))
        super().__init__(server_address, UpdateRequestHandler)

    def server_bind(self) -> None:
        super().server_bind()
        host, port = self.server_address[0], self.server_address[1]
        if host in ("0.0.0.0", "::", ""):
            host = "127.0.0.1"
        self.public_address = (host, int(port))


# ---------------------------------------------------------------------------
# 启动
# ---------------------------------------------------------------------------
def make_server(
    directory: Path | str,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    quiet: bool = False,
) -> UpdateServer:
    """创建（但不启动）一个服务实例；``port=0`` 自动选择空闲端口。"""
    root = Path(directory).expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"更新源目录不存在: {root}")
    return UpdateServer((host, int(port)), root, quiet=quiet)


def _is_loopback(host: str) -> bool:
    return host in {"127.0.0.1", "localhost", "::1"}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="update_server.py",
        description="shower-rank 本地只读更新源（静态文件服务，仅标准库）",
    )
    parser.add_argument(
        "--dir",
        default=str(DEFAULT_DIR),
        help=f"要托管的目录（默认 {DEFAULT_DIR}；相对路径相对当前目录）",
    )
    parser.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765；0 表示自动选择空闲端口）")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1；非回环地址需加 --allow-non-loopback）")
    parser.add_argument("--quiet", action="store_true", help="不打印访问日志")
    parser.add_argument(
        "--allow-non-loopback",
        action="store_true",
        help="允许监听非回环地址（本脚本无 TLS/鉴权，仅建议在受信内网临时使用）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not (0 <= args.port <= 65535):
        print(f"[update-server] 端口非法: {args.port}", file=sys.stderr)
        return 2
    if not _is_loopback(args.host) and not args.allow_non_loopback:
        print(
            f"[update-server] 拒绝监听非回环地址 {args.host}：本脚本没有 TLS/鉴权，仅用于本地验收。"
            "如确需内网使用请显式加 --allow-non-loopback。",
            file=sys.stderr,
        )
        return 2
    directory = Path(args.dir).expanduser().resolve()
    if not directory.is_dir():
        print(f"[update-server] 目录不存在: {directory}", file=sys.stderr)
        print(f"提示：默认目录是 {DEFAULT_DIR}；请先运行 python scripts/build_release.py build。", file=sys.stderr)
        return 2
    try:
        server = make_server(directory, host=args.host, port=args.port, quiet=args.quiet)
    except OSError as exc:
        print(f"[update-server] 无法监听 {args.host}:{args.port}: {exc}", file=sys.stderr)
        return 2

    host, port = server.public_address
    base = f"http://{host}:{port}"
    print(f"[update-server] serving {directory}", flush=True)
    print(f"[update-server] listening {base}/  (read-only, Ctrl+C to stop)", flush=True)
    print(f"[update-server] health   {base}/health", flush=True)
    manifests = _manifest_entries(server.root, host, port)
    if manifests:
        for entry in manifests:
            suffix = "" if entry["has_signature"] else "  [warn] 缺少 manifest.json.sig"
            print(f"[update-server] manifest {entry['manifest_url']}{suffix}", flush=True)
    else:
        print("[update-server] [warn] 目录下未找到 */manifest.json，客户端 check 会 404", flush=True)
    print("[update-server] 提示：本地验收请用 HTTP；生产托管必须使用 HTTPS。", flush=True)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        print("\n[update-server] 正在停止…", flush=True)
    finally:
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
