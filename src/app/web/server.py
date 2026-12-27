"""Web 外壳的 HTTP 层: 解析请求, 按路径分派, 写 JSON 响应与静态文件.

路由只认识端点与参数, 业务在 WebApp (handlers), SSE 流在 sse 模块, 线协议在
formats 模块. 本模块不碰 Runtime, 也不直接写 SSE 帧.

run_web 是 serve 子命令的装配入口: 建 Runtime 与 WebApp, 在模型请求时才取凭据, 起服务并
阻塞到 Ctrl+C. __main__ 的行为与拆分前一致 (`python -m app.main serve`).
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import json
import os
import stat
import sys
from collections.abc import Mapping
from dataclasses import replace
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TextIO, cast
from urllib.parse import parse_qs, urlsplit

from agent.loop import ThreadedStream
from agent.runtime import Runtime
from ai.message import ImageContent, JsonValue
from ai.providers.config import ProviderError
from ai.stream import StreamFn
from workspace.tools.read import MAX_IMAGE_BYTES

from ..agents import resolve_agent_skills, resolve_profile, write_extension_errors
from ..files.reader import RawFile
from ..host import AgentHost
from ..repl import StreamFactory, _build_runtime, _session_path, live_stream_factory
from ..session_layout import scope_session_backend
from .handlers import (
    HOST,
    FileUpload,
    ServeOptions,
    SessionSwitch,
    WebApp,
    WebRequestError,
    require_display,
    validated_sends,
)
from .interactions import WebInteraction
from .sse import dispatch
from .workspaces import Workspaces

# 一场消息最多四张图, 单张原始字节与 read 工具同一个上限.
# 请求体上限按四张 5MB 图 base64 后约 28MB 再留余量.
MAX_IMAGES = 4
MAX_FILES = 8
MAX_REQUEST_BYTES = 32 << 20
MAX_FILE_BYTES = 10 << 20
_RAW_CHUNK = 64 * 1024
_ALLOWED_IMAGE_MIMES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
_JSON_CONTENT_TYPE = "application/json; charset=utf-8"
_STATIC_TYPES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
}


class WebServer(ThreadingHTTPServer):
    """绑定一个端口, 每个请求一个线程. SSE 与 POST 因此可以同时在线."""

    daemon_threads = True
    # Windows 的 SO_REUSEADDR 允许第二个进程绑同一端口, 两个服务静默抢连接;
    # 那里关掉它, 重复 serve 直接报 WinError 10048, 用户能看见.
    allow_reuse_address = os.name != "nt"

    def __init__(self, app: WebApp, *, host: str = HOST, port: int = 0) -> None:
        self.app = app
        self.workspaces = Workspaces(app)
        if host in ("127.0.0.1", "localhost"):
            self.workspaces.build = getattr(app, "workspace_builder", None)
        self._closed = False
        super().__init__((host, port), WebRequestHandler)

    @property
    def port(self) -> int:
        return cast(tuple[str, int], self.server_address)[1]

    @property
    def url(self) -> str:
        host, port = cast(tuple[str, int], self.server_address)
        return f"http://{host}:{port}"

    def server_close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            super().server_close()
        finally:
            self.workspaces.close()


def _first(values: Mapping[str, list[str]], key: str) -> str | None:
    found = values.get(key)
    return found[0] if found else None


def _static_type(path: Path) -> str:
    return _STATIC_TYPES.get(path.suffix.lower(), "application/octet-stream")


def _parse_range(value: str, size: int) -> tuple[int, int] | None:
    if value[: len("bytes=")].lower() != "bytes=":
        return None
    spec = value[len("bytes=") :].strip()
    if "," in spec or "-" not in spec:
        return None
    start_text, end_text = spec.split("-", 1)
    try:
        if not start_text:
            if not end_text:
                return None
            suffix = int(end_text)
            if suffix <= 0 or size == 0:
                return None
            return max(0, size - suffix), size - 1
        start = int(start_text)
        if start < 0 or start >= size:
            return None
        end = int(end_text) if end_text else size - 1
        if end < start:
            return None
        return start, min(end, size - 1)
    except ValueError:
        return None


def _etag_matches(value: str, etag: str) -> bool:
    return any(
        item.strip() in ("*", etag) or item.strip().removeprefix("W/") == etag
        for item in value.split(",")
    )


class WebRequestHandler(BaseHTTPRequestHandler):
    """一个 HTTP 请求. 只做参数解析, 业务都交给 WebApp."""

    protocol_version = "HTTP/1.1"
    server_version = "tao-web/1"

    @property
    def workspaces(self) -> Workspaces:
        return cast(WebServer, self.server).workspaces

    @property
    def app(self) -> WebApp:
        query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        keys = query.get("workspace", ["main"])
        if len(keys) != 1:
            raise WebRequestError(400, "每次请求只能指定一个工作区")
        return self.workspaces.get(keys[0])

    def log_message(self, format: str, *args: object) -> None:
        del format, args

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        try:
            if parsed.path.startswith("/api/"):
                # 保留空值: ?path= 要按"给了空路径"报 400, 不能当成没给.
                self._get_api(parsed.path, parse_qs(parsed.query, keep_blank_values=True))
            else:
                self._serve_static(parsed.path)
        except WebRequestError as error:
            self._send_json(error.status, {"error": str(error)})
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as error:  # 兜底: 单个请求出错不拖垮服务
            self._send_json(500, {"error": str(error)})

    def do_POST(self) -> None:
        parsed = urlsplit(self.path)
        status = 200
        result: dict[str, JsonValue]
        try:
            payload = self._read_json()
            result = validated_sends(self._post_api(parsed.path, payload))
        except WebRequestError as error:
            status = error.status
            result = {"error": str(error)}
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as error:  # 兜底: 单个请求出错不拖垮服务
            status = 500
            result = {"error": str(error)}
        self._send_json(status, result)

    def _get_api(self, path: str, query: dict[str, list[str]]) -> None:
        if path == "/api/workspaces":
            self._send_json(200, self.workspaces.listing())
            return
        if path == "/api/files/raw":
            self._raw_file(query)
            return
        if path == "/api/sessions":
            if _first(query, "archived") in ("1", "true"):
                self._send_json(200, self.app.sessions(archived=True))
            else:
                self._send_json(200, self.app.sessions())
            return
        if path == "/api/history":
            raw_limit = _first(query, "limit")
            limit = None
            if raw_limit not in (None, ""):
                try:
                    limit = int(raw_limit)
                except ValueError as error:
                    raise WebRequestError(400, "limit 必须是正整数") from error
                if limit < 1:
                    raise WebRequestError(400, "limit 必须是正整数")
            before = _first(query, "before")
            before = before if before not in (None, "") else None
            session_path = _first(query, "path")
            if before is not None and _first(query, "nav") == "0":
                result = self.app.history(
                    session_path, limit=limit, before=before, include_nav=False
                )
            elif limit is not None or before is not None:
                result = self.app.history(session_path, limit=limit, before=before)
            else:
                result = self.app.history(session_path)
            self._send_json(200, result)
            return
        if path == "/api/subagents/history":
            self._send_json(200, self.app.child_history(_first(query, "name")))
            return
        if path == "/api/commands":
            commands: list[JsonValue] = [entry.to_dict() for entry in self.app.commands()]
            self._send_json(200, {"commands": commands})
            return
        if path == "/api/models":
            self._send_json(200, self.app.models())
            return
        if path == "/api/settings":
            self._send_json(200, self.app.settings())
            return
        if path == "/api/review":
            self._send_json(200, self.app.review(_first(query, "base") or "worktree"))
            return
        if path == "/api/changeset":
            data = self.app.changeset(
                _first(query, "base") or "worktree", progress=_first(query, "progress") == "1"
            )
            self._send_json(200, data)
            return
        if path == "/api/overview":
            self._send_json(200, self.app.overview())
            return
        if path == "/api/events":
            self._stream_events(query)
            return
        raise WebRequestError(404, f"没有这个接口: {path}")

    def _same_origin(self) -> bool:
        host = self.headers.get("Host")
        origin = self.headers.get("Origin")
        return self.headers.get("Sec-Fetch-Site", "same-origin") == "same-origin" and (
            origin is None or origin in (f"http://{host}", f"https://{host}")
        )

    def _local_host(self, host: str | None) -> bool:
        port = cast(WebServer, self.server).port
        return self.client_address[0] == "127.0.0.1" and host in (
            f"127.0.0.1:{port}",
            f"localhost:{port}",
        )

    def _raw_file(self, query: dict[str, list[str]]) -> None:
        if not self._same_origin():
            raise WebRequestError(403, "只能通过同源请求操作")
        if not self._local_host(self.headers.get("Host")):
            raise WebRequestError(403, "文件预览只允许本机连接")
        has_path = "path" in query
        has_attachment = "attachment" in query
        if has_path == has_attachment:
            raise WebRequestError(400, "请指定文件路径或附件 ID")
        key = "path" if has_path else "attachment"
        values = query[key]
        if len(values) != 1:
            raise WebRequestError(400, "请指定文件路径或附件 ID")
        payload: dict[str, JsonValue] = {"session_id": _first(query, "session_id"), key: values[0]}
        self._send_raw(self.app.raw_file(payload))

    def _send_raw_headers(
        self,
        raw: RawFile,
        *,
        length: int | None,
        extra: Mapping[str, str] | None = None,
    ) -> None:
        self.send_header("Content-Type", raw.mime)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("ETag", raw.etag)
        self.send_header("Last-Modified", formatdate(raw.modified, usegmt=True))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Disposition", "inline")
        if raw.mime == "image/svg+xml":
            self.send_header(
                "Content-Security-Policy",
                "sandbox; default-src 'none'; style-src 'unsafe-inline'",
            )
        for key, value in (extra or {}).items():
            self.send_header(key, value)

    def _send_raw(self, raw: RawFile) -> None:
        etag = raw.etag
        if_none_match = self.headers.get("If-None-Match")
        if if_none_match is not None and _etag_matches(if_none_match, etag):
            self.send_response(304)
            self._send_raw_headers(raw, length=None)
            self.end_headers()
            return
        range_header = self.headers.get("Range")
        if range_header is not None:
            parsed = _parse_range(range_header, raw.size)
            if parsed is None:
                self.send_response(416)
                self._send_raw_headers(
                    raw,
                    length=0,
                    extra={"Content-Range": f"bytes */{raw.size}"},
                )
                self.end_headers()
                return
            start, end = parsed
            status = 206
            length = end - start + 1
            extra = {"Content-Range": f"bytes {start}-{end}/{raw.size}"}
        else:
            start, end = 0, raw.size - 1
            status = 200
            length = raw.size
            extra = None
        stream = None
        if length:
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            fd = -1
            try:
                fd = os.open(raw.target, flags)
                stream = os.fdopen(fd, "rb")
                fd = -1
                info = os.fstat(stream.fileno())
            except OSError:
                if stream is not None:
                    stream.close()
                elif fd >= 0:
                    os.close(fd)
                raise WebRequestError(400, "文件无法读取") from None
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_size != raw.size
                or info.st_mtime_ns != raw.mtime_ns
                or info.st_dev != raw.dev
                or info.st_ino != raw.ino
            ):
                stream.close()
                raise WebRequestError(409, "文件已变化。请重新打开")
        try:
            self.send_response(status)
            self._send_raw_headers(raw, length=length, extra=extra)
            self.end_headers()
            if stream is not None and length:
                stream.seek(start)
                remaining = length
                while remaining:
                    block = stream.read(min(_RAW_CHUNK, remaining))
                    if not block:
                        break
                    self.wfile.write(block)
                    remaining -= len(block)
        finally:
            if stream is not None:
                stream.close()

    def _stream_events(self, query: dict[str, list[str]]) -> None:
        """选线协议与起点后交给 SSE 接线; 帧写入不在路由层."""
        try:
            wire_format = self.app.wire_format(_first(query, "format"))
        except ValueError as error:
            raise WebRequestError(400, str(error)) from error
        dispatch(self, self.app, wire_format, self._since(query))

    def _since(self, query: dict[str, list[str]]) -> int:
        raw = self.headers.get("Last-Event-ID") or _first(query, "since")
        if raw is None or raw == "":
            return 0
        try:
            value = int(raw)
        except ValueError as error:
            raise WebRequestError(400, "since 必须是非负整数") from error
        if value < 0:
            raise WebRequestError(400, "since 必须是非负整数")
        return value

    def _post_api(self, path: str, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        if path == "/api/sessions/open":
            return self.app.open_session(payload)
        if path == "/api/sessions/fork":
            return self.app.fork_session(payload)
        if path == "/api/sessions/new":
            return self.app.new_session()
        if path == "/api/sessions/rename":
            return self.app.rename_session(payload)
        if path in ("/api/sessions/archive", "/api/sessions/delete"):
            return self.app.archive_session(payload, archived=True)
        if path == "/api/sessions/restore":
            return self.app.archive_session(payload, archived=False)
        worktree_chat = path == "/api/chat" and payload.get("worktree") is True
        if worktree_chat or path in (
            "/api/files/open",
            "/api/files/preview",
            "/api/files/settings",
            "/api/files/pick",
            "/api/sessions/open-dir",
            "/api/client",
            "/api/interactions/respond",
            "/api/workspaces",
            "/api/workspaces/pick",
        ):
            host = self.headers.get("Host")
            if self.headers.get_content_type() != "application/json" or not self._same_origin():
                raise WebRequestError(403, "只能通过同源 JSON 请求操作")
            if path.startswith("/api/files/") or path == "/api/sessions/open-dir":
                if not self._local_host(host):
                    label = "文件预览" if path == "/api/files/preview" else "系统打开"
                    raise WebRequestError(403, f"{label}只允许本机连接")
                if path == "/api/files/preview":
                    return self.app.preview_file(payload)
                if path in ("/api/files/settings", "/api/files/pick"):
                    return self.app.file_preferences(payload, pick=path == "/api/files/pick")
                if path == "/api/sessions/open-dir":
                    return self.app.open_session_dir(payload)
                return self.app.open_file(payload)
            if path == "/api/client":
                if (
                    self.client_address[0] != "127.0.0.1"
                    or host != f"127.0.0.1:{cast(WebServer, self.server).port}"
                ):
                    raise WebRequestError(403, "客户端接口只允许本机连接")
                return self.app.client_request(payload)
            if path in ("/api/workspaces", "/api/workspaces/pick"):
                if host not in (
                    f"127.0.0.1:{cast(WebServer, self.server).port}",
                    f"localhost:{cast(WebServer, self.server).port}",
                ):
                    raise WebRequestError(403, "只能从本机添加工作区")
                if path == "/api/workspaces/pick":
                    return self.workspaces.pick()
                return self.workspaces.open(payload.get("path"))
            if path == "/api/interactions/respond":
                return self.app.respond(payload)
        if path == "/api/chat":
            text, images, files = self._chat_request(payload)
            display = require_display(payload.get("display"))
            interactive = payload.get("interactive", False)
            if not isinstance(interactive, bool):
                raise WebRequestError(400, "interactive 必须为布尔值")
            if not isinstance(payload.get("worktree", False), bool):
                raise WebRequestError(400, "worktree 必须为布尔值")
            edit_entry_id = payload.get("edit_entry_id")
            if edit_entry_id is not None and not isinstance(edit_entry_id, str):
                raise WebRequestError(400, "edit_entry_id 必须是字符串")
            if edit_entry_id is not None:
                if worktree_chat:
                    raise WebRequestError(400, "重新编辑不支持创建 Worktree")
                return self.app.chat(
                    text,
                    images,
                    interactive=interactive,
                    files=files,
                    edit_entry_id=edit_entry_id,
                    display=display,
                )
            if worktree_chat:
                session = payload.get("worktree_session")
                if not isinstance(session, str) or not session:
                    raise WebRequestError(400, "请选择要创建 Worktree 的新会话")
                return self.app.chat(
                    text,
                    images,
                    interactive=interactive,
                    files=files,
                    worktree_session=session,
                    display=display,
                )
            if files or display is not None:
                return self.app.chat(
                    text, images, interactive=interactive, files=files, display=display
                )
            if interactive:
                return self.app.chat(text, images, interactive=True)
            # 无图时保持旧调用形状, 路由测试的替身只认 WebApp 的公开面.
            if images:
                return self.app.chat(text, images)
            return self.app.chat(text)
        if path == "/api/steer":
            display = require_display(payload.get("display"))
            if display is None:
                return self.app.steer(self._require_text(payload))
            return self.app.steer(self._require_text(payload), display)
        if path == "/api/queue":
            return self.app.update_queue(payload)
        if path == "/api/abort":
            return self.app.abort()
        if path == "/api/settings":
            if (
                "approval" in payload or "default_approval" in payload or "sandbox" in payload
            ) and (
                self.headers.get_content_type() != "application/json"
                or self.headers.get("Sec-Fetch-Site") == "cross-site"
            ):
                raise WebRequestError(403, "审批模式与沙箱只能通过同源 JSON 请求修改")
            return self.app.update_settings(payload)
        if path == "/api/quick-actions":
            return self.app.run_quick_action(payload)
        if path == "/api/changeset/run":
            return self.app.run_changeset(payload)
        if path == "/api/models":
            return self.app.update_models(payload)
        if path == "/api/tasks/action":
            return self.app.task_action(payload)
        if path == "/api/tasks/close":
            return self.app.close_tasks()
        raise WebRequestError(404, f"没有这个接口: {path}")

    def _require_text(self, payload: dict[str, JsonValue]) -> str:
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            raise WebRequestError(400, "text 必须是非空字符串")
        return text

    def _chat_request(
        self, payload: dict[str, JsonValue]
    ) -> tuple[str, tuple[ImageContent, ...], tuple[FileUpload | str, ...]]:
        """解析 /api/chat 的文本与可选图片、附件. 只有附件没有文字也允许."""
        images = self._require_images(payload)
        files = self._require_files(payload)
        text = payload.get("text")
        if not isinstance(text, str):
            raise WebRequestError(400, "text 必须是字符串")
        if not text.strip() and not images and not files:
            raise WebRequestError(400, "text 必须是非空字符串")
        return text, images, files

    def _require_images(self, payload: dict[str, JsonValue]) -> tuple[ImageContent, ...]:
        """校验 images 字段: 数量, MIME, base64 与解码后大小都在边界拦下."""
        raw = payload.get("images")
        if raw is None:
            return ()
        if not isinstance(raw, list):
            raise WebRequestError(400, "images 必须是数组")
        if len(raw) > MAX_IMAGES:
            raise WebRequestError(400, f"一次最多 {MAX_IMAGES} 张图片")
        blocks: list[ImageContent] = []
        for index, item in enumerate(cast("list[JsonValue]", raw)):
            if not isinstance(item, dict):
                raise WebRequestError(400, f"images[{index}] 必须是对象")
            mime = item.get("mime_type")
            data = item.get("data")
            if not isinstance(mime, str) or mime not in _ALLOWED_IMAGE_MIMES:
                raise WebRequestError(400, f"images[{index}] 的 mime_type 不支持: {mime!r}")
            if not isinstance(data, str) or not data:
                raise WebRequestError(400, f"images[{index}].data 必须是非空 base64 字符串")
            try:
                decoded = base64.b64decode(data, validate=True)
            except (binascii.Error, ValueError) as error:
                raise WebRequestError(400, f"images[{index}].data 不是合法 base64") from error
            if len(decoded) > MAX_IMAGE_BYTES:
                raise WebRequestError(
                    400,
                    f"images[{index}] 超过 {MAX_IMAGE_BYTES // (1024 * 1024)}MB 上限",
                )
            blocks.append(ImageContent(data=data, mime_type=mime))
        return tuple(blocks)

    def _require_files(self, payload: dict[str, JsonValue]) -> tuple[FileUpload | str, ...]:
        """校验 files 字段: 数量, 名字, base64 与解码后大小都在边界拦下."""
        raw = payload.get("files")
        if raw is None:
            return ()
        if not isinstance(raw, list):
            raise WebRequestError(400, "files 必须是数组")
        if len(raw) > MAX_FILES:
            raise WebRequestError(400, f"一次最多 {MAX_FILES} 个附件")
        uploads: list[FileUpload | str] = []
        for index, item in enumerate(cast("list[JsonValue]", raw)):
            if not isinstance(item, dict):
                raise WebRequestError(400, f"files[{index}] 必须是对象")
            if "id" in item:
                ident = item["id"]
                if not isinstance(ident, str) or len(ident) != 32 or "data" in item:
                    raise WebRequestError(400, "附件引用无效")
                uploads.append(ident)
                continue
            name = item.get("name")
            mime = item.get("mime_type", "application/octet-stream")
            data = item.get("data")
            if not isinstance(name, str) or not name.strip():
                raise WebRequestError(400, f"files[{index}].name 必须是非空字符串")
            name = name.replace("\\", "/").rsplit("/", 1)[-1].strip()
            if not isinstance(mime, str) or not mime.strip():
                raise WebRequestError(400, f"files[{index}].mime_type 必须是字符串")
            if not isinstance(data, str) or not data:
                raise WebRequestError(400, f"files[{index}].data 必须是非空 base64 字符串")
            try:
                decoded = base64.b64decode(data, validate=True)
            except (binascii.Error, ValueError) as error:
                raise WebRequestError(400, f"files[{index}].data 不是合法 base64") from error
            if len(decoded) > MAX_FILE_BYTES:
                raise WebRequestError(
                    400,
                    f"files[{index}] 超过 {MAX_FILE_BYTES // (1024 * 1024)}MB 上限",
                )
            uploads.append(FileUpload(name=name, data=decoded))
        return tuple(uploads)

    def _read_json(self) -> dict[str, JsonValue]:
        raw_length = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_length)
        except ValueError as error:
            raise WebRequestError(400, "Content-Length 不是整数") from error
        if length < 0 or length > MAX_REQUEST_BYTES:
            raise WebRequestError(413, "请求体太大")
        raw = self.rfile.read(length)
        if not raw:
            return {}
        try:
            decoded: object = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise WebRequestError(400, f"请求体不是合法 JSON: {error}") from error
        if not isinstance(decoded, dict):
            raise WebRequestError(400, "请求体必须是 JSON 对象")
        return cast("dict[str, JsonValue]", decoded)

    def _serve_static(self, path: str) -> None:
        relative = path.lstrip("/") or "index.html"
        root = cast(WebServer, self.server).app.static_dir.resolve()
        candidate = (root / relative).resolve()
        if not candidate.is_relative_to(root) or not candidate.is_file():
            raise WebRequestError(404, f"没有这个文件: {path}")
        content = candidate.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", _static_type(candidate))
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def _send_json(self, status: int, payload: dict[str, JsonValue]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", _JSON_CONTENT_TYPE)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


def run_web(
    options: ServeOptions,
    *,
    stream: StreamFn | None = None,
    env: Mapping[str, str] | None = None,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
) -> int:
    """起一个 Web 外壳并阻塞到 Ctrl+C. 返回 0; 模型配置错误 2, 端口起不来 1."""
    try:
        app = build_app(options, stream=stream, env=env, err=err)
    except ProviderError as error:
        err.write(f"{error}\n")
        err.flush()
        return 2

    def build_workspace(path: Path) -> WebApp:
        child = replace(
            options,
            cwd=str(path),
            agent=options.workspace_profile(str(path))
            if options.workspace_profile
            else options.agent,
            session_path=None,
            new_session=False,
            continue_latest=True,
            relay=None,
        )
        return build_app(child, stream=stream, env=env, err=err)

    app.workspace_builder = build_workspace
    try:
        server = WebServer(app, host=options.host, port=options.port)
    except OSError as error:
        app.close()
        err.write(f"起不了 Web 服务: {error}\n")
        err.flush()
        return 1
    with server:
        out.write(f"{server.url}\n")
        out.flush()
        with contextlib.suppress(KeyboardInterrupt):
            server.serve_forever()
    return 0


def build_app(
    options: ServeOptions,
    *,
    stream: StreamFn | None = None,
    env: Mapping[str, str] | None = None,
    err: TextIO = sys.stderr,
    manual_review: bool = True,
) -> WebApp:
    factory: StreamFactory | None = None
    if stream is None:
        factory = live_stream_factory(env, options.timeout)
        stream = factory(options.provider, options.model)
    else:
        stream = ThreadedStream(stream)
    settings = options.repl_options()
    backend, sessions_root = scope_session_backend(settings.session_backend, options.cwd)
    settings = replace(settings, session_backend=backend)
    profile = resolve_profile(settings.agent, options.cwd)
    skills = resolve_agent_skills(profile, settings.skills, cwd=options.cwd)
    host = AgentHost(
        session_backend=settings.session_backend,
        profile=profile,
        provider=settings.provider,
        model=settings.model,
        cwd=settings.cwd,
        system=settings.system,
        approval=settings.approval,
        sandbox=settings.sandbox,
        extensions=settings.extensions,
        skills=skills,
        thinking=settings.thinking,
        stream_factory=factory,
    )
    # 会话落点只取一次: --continue 取最近文件与新建时间戳都要稳定, 不能前后各算一次.
    session_path = _session_path(settings)
    settings = replace(settings, session_path=session_path)
    interaction = WebInteraction()
    runtime = _build_runtime(
        settings,
        stream,
        interaction=interaction,
        stream_factory=factory,
        schedule=host.schedule,
        im=host.im,
        profile=profile,
        resolved_skills=skills,
        default_thinking="high",
        manual_review=manual_review,
    )
    write_extension_errors(runtime, err)
    fallback_stream = stream

    def build_session(target: SessionSwitch) -> Runtime:
        """按切换请求重建 Runtime; 保留工具开关, 扩展目录与系统提示."""
        switched = replace(
            settings,
            provider=target.provider,
            model=target.model,
            thinking=target.thinking,
            approval=target.approval,
            sandbox=target.sandbox,
            skills=target.skills if target.skills is not None else settings.skills,
            session_path=target.path,
        )
        new_stream = fallback_stream if factory is None else factory(target.provider, target.model)
        runtime = _build_runtime(
            switched,
            new_stream,
            interaction=target.interaction,
            session=target.store,
            manual_review=manual_review,
            stream_factory=factory,
            schedule=host.schedule,
            im=host.im,
            profile=profile,
        )
        write_extension_errors(runtime, err)
        return runtime

    return WebApp(
        runtime,
        provider=options.provider,
        model=options.model,
        stream_factory=factory,
        format_name=options.format_name,
        relay=options.relay,
        cwd=options.cwd,
        session_path=session_path,
        session_builder=build_session,
        interaction=interaction,
        approval_locked=options.approval_locked,
        sandbox=options.sandbox,
        session_backend=settings.session_backend,
        services=host if factory is not None and host.can_start else None,
        sessions_root=sessions_root,
    )


__all__ = (
    "MAX_REQUEST_BYTES",
    "WebRequestHandler",
    "WebServer",
    "build_app",
    "run_web",
)
