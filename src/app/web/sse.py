"""SSE 的 HTTP 接线: 写流响应头, 重放事件缓冲, 等新事件, 心跳与断开清理.

HTTP 路由只把 /api/events 交给 dispatch; 帧字节一律由线协议的 formatter 产出,
路由层不认识具体线协议, 也不自己写 SSE 帧.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler

from .formats import WireFormat
from .handlers import WebApp

# SSE 空闲时等事件的秒数. 等满就写一行注释保活, 顺便检查服务是否要关.
SSE_POLL_SECONDS = 0.5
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
    try:
        handler.wfile.flush()
        while True:
            pending = events.events_since(cursor)
            for event in pending:
                assert event.id is not None, "缓冲里的事件都有 id"
                handler.wfile.write(wire_format.formatter.frame(event.id, event.type, event.data))
                cursor = event.id
            if pending:
                handler.wfile.flush()
            if events.closed:
                return
            if not events.wait_for_events(cursor, SSE_POLL_SECONDS):
                handler.wfile.write(_KEEP_ALIVE)
                handler.wfile.flush()
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
        return


__all__ = ("dispatch",)
