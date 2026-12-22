"""SSE 的 HTTP 接线: 写流响应头, 重放事件缓冲, 等新事件, 心跳与断开清理.

业务事件由 formatter 编码。连接级心跳和游标重置不写入共享缓冲。
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler
from time import monotonic

from .formats import WireFormat
from .handlers import WebApp

# SSE 空闲时等事件的秒数. 等满就写一行注释保活, 顺便检查服务是否要关.
SSE_POLL_SECONDS = 0.5
HEARTBEAT_SECONDS = 10.0
_HEARTBEAT = b"event: heartbeat\ndata: {}\n\n"
_KEEP_ALIVE = b": keep-alive\n\n"


def dispatch(
    handler: BaseHTTPRequestHandler,
    app: WebApp,
    wire_format: WireFormat,
    since: int,
) -> None:
    """一条 SSE 连接: 先写响应头, 再按 id 增量重放缓冲并阻塞等新事件."""
    events = app.events
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-cache")
    handler.send_header("Connection", "close")
    handler.send_header("X-Accel-Buffering", "no")
    handler.end_headers()
    handler.close_connection = True
    cursor = since
    browser = wire_format.name == "tao/v1"
    last_frame = monotonic()
    try:
        handler.wfile.flush()
        while True:
            pending = events.events_since(cursor)
            if browser and (
                (pending and pending[0].id != cursor + 1)
                or (not pending and cursor > events.latest_id)
            ):
                # 重启或缓冲区已覆盖断点。浏览器重新取历史, 用新游标接住并发事件。
                cursor = events.latest_id
                handler.wfile.write(f"id: {cursor}\nevent: stream_reset\ndata: {{}}\n\n".encode())
                handler.wfile.flush()
                continue
            for event in pending:
                assert event.id is not None, "缓冲里的事件都有 id"
                handler.wfile.write(wire_format.frame(event))
                cursor = event.id
            if pending:
                last_frame = monotonic()
                handler.wfile.flush()
            if events.closed:
                return
            if not events.wait_for_events(cursor, SSE_POLL_SECONDS):
                if browser and monotonic() - last_frame >= HEARTBEAT_SECONDS:
                    handler.wfile.write(_HEARTBEAT)
                    last_frame = monotonic()
                else:
                    handler.wfile.write(_KEEP_ALIVE)
                handler.wfile.flush()
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
        return


__all__ = ("dispatch",)
