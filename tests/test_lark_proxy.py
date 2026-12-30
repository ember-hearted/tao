"""IM 出网代理解析与传输测试."""

from __future__ import annotations

import asyncio
import http.client
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar, cast

import pytest

from app.im.lark import proxy as proxy_module
from app.im.lark.config import LarkConfig
from app.im.lark.http import HttpRequest, UrllibLarkHttp
from app.im.lark.proxy import normalize_proxy_setting, opener_for, resolve_proxy
from app.im.lark.ws import websocket_proxy


def clear_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
    ):
        monkeypatch.delenv(name, raising=False)


def test_normalize_proxy_setting_accepts_modes_and_http_urls() -> None:
    assert normalize_proxy_setting("") == ""
    assert normalize_proxy_setting(" env ") == "env"
    assert normalize_proxy_setting("system") == "system"
    assert normalize_proxy_setting("direct") == "direct"
    assert normalize_proxy_setting("http://proxy.local:8080") == "http://proxy.local:8080"
    assert normalize_proxy_setting("https://proxy.local") == "https://proxy.local"
    for bad in ("auto", "proxy.local:8080", "socks5://proxy.local:1080", "ftp://proxy"):
        with pytest.raises(Exception, match=r"lark\.proxy"):
            normalize_proxy_setting(bad)
    with pytest.raises(Exception, match=r"lark\.proxy"):
        LarkConfig(app_id="cli", app_secret="sec", proxy="auto")


def test_resolve_proxy_env_default_direct_and_fixed(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_proxy_env(monkeypatch)
    assert resolve_proxy("https://open.feishu.cn/x", "") is None
    monkeypatch.setenv("HTTPS_PROXY", "http://env.proxy:3128")
    monkeypatch.setenv("HTTP_PROXY", "http://plain.proxy:8080")
    assert resolve_proxy("https://open.feishu.cn/x", "") == "http://env.proxy:3128"
    assert resolve_proxy("https://open.feishu.cn/x", "env") == "http://env.proxy:3128"
    assert resolve_proxy("http://open.feishu.cn/x", "env") == "http://plain.proxy:8080"
    assert resolve_proxy("https://open.feishu.cn/x", "direct") is None
    assert resolve_proxy("https://open.feishu.cn/x", "http://fixed.proxy:9000") == (
        "http://fixed.proxy:9000"
    )
    monkeypatch.setenv("NO_PROXY", "open.feishu.cn")
    assert resolve_proxy("https://open.feishu.cn/x", "env") is None


def test_resolve_proxy_default_never_reads_windows_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_proxy_env(monkeypatch)

    def boom() -> tuple[str, str] | None:
        raise AssertionError("默认设置不应读注册表")

    monkeypatch.setattr(proxy_module, "_is_windows", lambda: True)
    monkeypatch.setattr(proxy_module, "_read_windows_proxy", boom)
    assert resolve_proxy("https://open.feishu.cn/x", "") is None
    monkeypatch.setenv("HTTPS_PROXY", "http://env.proxy:3128")
    assert resolve_proxy("https://open.feishu.cn/x", "") == "http://env.proxy:3128"


def test_resolve_proxy_system_reads_registry_and_skips_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_proxy_env(monkeypatch)
    monkeypatch.setattr(proxy_module, "_is_windows", lambda: True)
    monkeypatch.setattr(
        proxy_module,
        "_read_windows_proxy",
        lambda: (
            "proxywb.it.taikang.com:8080",
            "repos.taikangcloud.com;*.taikang.com;<local>",
        ),
    )
    assert resolve_proxy("https://open.feishu.cn/x", "system") == (
        "http://proxywb.it.taikang.com:8080"
    )
    assert resolve_proxy("https://tai.it.taikang.com/v1", "system") is None
    assert resolve_proxy("https://repos.taikangcloud.com/a", "system") is None
    assert resolve_proxy("http://intranet/x", "system") is None

    monkeypatch.setattr(
        proxy_module,
        "_read_windows_proxy",
        lambda: ("http=plain.proxy:8080;https=secure.proxy:8443", ""),
    )
    assert resolve_proxy("https://open.feishu.cn/x", "system") == "http://secure.proxy:8443"
    assert resolve_proxy("http://open.feishu.cn/x", "system") == "http://plain.proxy:8080"


def test_websocket_proxy_follows_lark_proxy_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_proxy_env(monkeypatch)
    assert websocket_proxy("wss://msg.feishu.cn/ws", setting="http://proxy:8080") == (
        "http://proxy:8080"
    )
    assert websocket_proxy("wss://msg.feishu.cn/ws", setting="direct") is None
    monkeypatch.setenv("HTTPS_PROXY", "http://env.proxy:3128")
    assert websocket_proxy("wss://msg.feishu.cn/ws", setting="") == "http://env.proxy:3128"


def test_opener_for_is_cached_per_setting() -> None:
    opener_for.cache_clear()
    first = opener_for("env")
    assert opener_for("env") is first
    assert opener_for("direct") is not first
    opener_for.cache_clear()


class _ProxyHandler(BaseHTTPRequestHandler):
    seen: ClassVar[list[str]] = []

    def do_GET(self) -> None:
        type(self).seen.append(self.path)
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        del format, args


def test_urllib_transport_sends_through_resolved_env_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_proxy_env(monkeypatch)
    _ProxyHandler.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ProxyHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = cast(tuple[str, int], server.server_address[:2])
        proxy_url = f"http://{host}:{port}"
        monkeypatch.setenv("HTTP_PROXY", proxy_url)
        monkeypatch.setenv("http_proxy", proxy_url)
        request = HttpRequest("GET", "http://open.feishu.invalid/check", {})
        response = asyncio.run(UrllibLarkHttp().send(request))
        assert response.status == 200
        assert response.body == b'{"ok": true}'
        assert _ProxyHandler.seen == ["http://open.feishu.invalid/check"]
    finally:
        server.shutdown()
        server.server_close()
        opener_for.cache_clear()


class _FakeHttpsResponse:
    status = 200
    code = 200
    reason = "OK"

    def __init__(self) -> None:
        self.headers: dict[str, str] = {"Content-Length": "11"}
        self.msg = "OK"
        self.url = ""

    def info(self) -> dict[str, str]:
        return self.headers

    def read(self) -> bytes:
        return b'{"ok": true}'

    def close(self) -> None:
        return None

    def __enter__(self) -> _FakeHttpsResponse:
        return self

    def __exit__(self, *args: object) -> bool:
        self.close()
        return False


class _FakeHttpsConnection:
    debuglevel = 0
    _http_vsn = 11
    _http_vsn_str = "HTTP/1.1"
    seen: ClassVar[list[tuple[str, str | None, dict[str, str]]]] = []

    def __init__(self, host: str, timeout: float | None = None, **kwargs: object) -> None:
        del timeout, kwargs
        self.host = host
        self.tunnel: str | None = None
        self.sock = None

    def set_debuglevel(self, level: int) -> None:
        del level

    def set_tunnel(self, host: str, port: int | None = None, headers: object = None) -> None:
        del port, headers
        self.tunnel = host

    def request(
        self,
        method: str,
        url: str,
        body: object = None,
        headers: dict[str, str] | None = None,
        encode_chunked: bool = False,
    ) -> None:
        del method, url, body, encode_chunked
        type(self).seen.append((self.host, self.tunnel, dict(headers or {})))

    def getresponse(self) -> _FakeHttpsResponse:
        return _FakeHttpsResponse()

    def close(self) -> None:
        return None


def test_https_through_proxy_keeps_origin_host(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_proxy_env(monkeypatch)
    _FakeHttpsConnection.seen = []
    monkeypatch.setattr(http.client, "HTTPSConnection", _FakeHttpsConnection)
    opener_for.cache_clear()
    try:
        request = HttpRequest("GET", "https://open.feishu.cn/check", {})
        response = asyncio.run(UrllibLarkHttp(proxy="http://proxy.local:8080").send(request))
    finally:
        opener_for.cache_clear()
    assert response.status == 200
    assert response.body == b'{"ok": true}'
    host, tunnel, headers = _FakeHttpsConnection.seen[0]
    assert tunnel == "open.feishu.cn"
    assert host == "proxy.local:8080"
    assert headers["Host"] == "open.feishu.cn"
