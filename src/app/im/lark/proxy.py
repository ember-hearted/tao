"""IM 出网代理: 统一 HTTP 与 WebSocket 的代理选择, 并缓存 opener."""

from __future__ import annotations

import fnmatch
import http.client
import os
import sys
import urllib.request
from functools import lru_cache
from importlib import import_module
from typing import Protocol, cast
from urllib.parse import urlsplit

from agent.im import ImError

_PROXY_MODES = ("", "env", "system", "direct")
_INTERNET_SETTINGS = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"


class _WinRegKey(Protocol):
    pass


class _WinRegModule(Protocol):
    HKEY_CURRENT_USER: object

    def OpenKey(self, key: object, sub_key: str) -> _WinRegKey: ...

    def QueryValueEx(self, key: _WinRegKey, name: str) -> tuple[object, int]: ...

    def CloseKey(self, key: _WinRegKey) -> None: ...


def normalize_proxy_setting(value: str) -> str:
    """校验 lark.proxy: 空串、env、system、direct 或 http(s)://host[:port]."""
    setting = value.strip()
    if setting in _PROXY_MODES:
        return setting
    parts = urlsplit(setting)
    if parts.scheme in ("http", "https") and parts.hostname:
        return setting
    raise ImError(
        "configuration",
        'lark.proxy 只能是 ""、env、system、direct 或 http(s)://host:port',
    )


def _normalize_proxy_url(value: str) -> str:
    text = value.strip()
    if "://" not in text:
        return f"http://{text}"
    return text


def _env_bypass(host: str) -> bool:
    """只看 NO_PROXY/no_proxy 环境变量, 不碰系统注册表."""
    raw = os.environ.get("no_proxy") or os.environ.get("NO_PROXY") or ""
    candidate = host.lower()
    for item in raw.replace(";", ",").split(","):
        pattern = item.strip().lower()
        if not pattern:
            continue
        if pattern == "*":
            return True
        if pattern.startswith("."):
            pattern = pattern[1:]
        pattern_host = pattern.split(":", 1)[0]
        if not pattern_host:
            continue
        if candidate == pattern_host or candidate.endswith("." + pattern_host):
            return True
    return False


def _env_proxy(url: str) -> str | None:
    """只读环境变量, 不看系统注册表; Windows 上默认行为就是这一档."""
    parts = urlsplit(url)
    host = parts.hostname
    if not host:
        return None
    proxies = urllib.request.getproxies_environment()
    if not proxies:
        return None
    if _env_bypass(host):
        return None
    schemes = ("https", "http") if parts.scheme in ("https", "wss") else ("http", "https")
    for scheme in schemes:
        value = proxies.get(scheme)
        if value:
            return _normalize_proxy_url(value)
    return None


def _is_windows() -> bool:
    return sys.platform == "win32"


def _read_windows_proxy() -> tuple[str, str] | None:
    """读注册表的 ProxyEnable/ProxyServer/ProxyOverride, 非 Windows 返回 None."""
    if not _is_windows():
        return None
    try:
        winreg = cast(_WinRegModule, import_module("winreg"))
    except ImportError:
        return None
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _INTERNET_SETTINGS)
    except OSError:
        return None
    try:
        raw_enabled = winreg.QueryValueEx(key, "ProxyEnable")[0]
        raw_server = winreg.QueryValueEx(key, "ProxyServer")[0]
        try:
            raw_override = winreg.QueryValueEx(key, "ProxyOverride")[0]
        except OSError:
            raw_override = ""
    except OSError:
        return None
    finally:
        winreg.CloseKey(key)
    if not _enabled(raw_enabled):
        return None
    if not isinstance(raw_server, str) or not raw_server.strip():
        return None
    override = raw_override if isinstance(raw_override, str) else ""
    return raw_server.strip(), override


def _enabled(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    if isinstance(value, str):
        return value.strip() not in ("", "0")
    return False


def _bypass_host(host: str, override: str) -> bool:
    candidate = host.lower()
    for raw in override.split(";"):
        pattern = raw.strip().lower()
        if not pattern:
            continue
        if pattern == "<local>":
            if "." not in candidate:
                return True
            continue
        if "://" in pattern:
            pattern = urlsplit(pattern).hostname or ""
        pattern_host = pattern.split(":", 1)[0]
        if not pattern_host:
            continue
        if "*" in pattern_host:
            if fnmatch.fnmatchcase(candidate, pattern_host):
                return True
            continue
        if candidate == pattern_host or candidate.endswith("." + pattern_host):
            return True
    return False


def _registry_server(server: str, scheme: str) -> str | None:
    if "=" not in server:
        return _normalize_proxy_url(server)
    entries: dict[str, str] = {}
    for part in server.split(";"):
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        if key.strip() and value.strip():
            entries[key.strip().lower()] = value.strip()
    order = ("https", "http") if scheme in ("https", "wss") else ("http", "https", "socks")
    for key in order:
        value = entries.get(key)
        if value:
            return _normalize_proxy_url(value)
    return None


def _system_proxy(url: str) -> str | None:
    if not _is_windows():
        return _env_proxy(url)
    host = urlsplit(url).hostname
    if not host:
        return None
    found = _read_windows_proxy()
    if found is None:
        return None
    server, override = found
    if _bypass_host(host, override):
        return None
    return _registry_server(server, urlsplit(url).scheme)


def resolve_proxy(url: str, setting: str = "") -> str | None:
    """按 lark.proxy 设置解析某个 URL 该走的代理; None 表示直连."""
    mode = setting.strip()
    if mode == "direct":
        return None
    if mode in ("", "env"):
        return _env_proxy(url)
    if mode == "system":
        return _system_proxy(url)
    return mode


class _SettingProxyHandler(urllib.request.BaseHandler):
    """按请求 URL 解析代理, 避免标准 ProxyHandler 再套一层环境绕过逻辑."""

    handler_order = 100

    def __init__(self, setting: str) -> None:
        self._setting = setting

    def http_request(self, req: urllib.request.Request) -> urllib.request.Request:
        return self._apply(req)

    def https_request(self, req: urllib.request.Request) -> urllib.request.Request:
        return self._apply(req)

    def _apply(self, req: urllib.request.Request) -> urllib.request.Request:
        proxy = resolve_proxy(req.full_url, self._setting)
        if proxy:
            hostport = urlsplit(proxy).netloc.rpartition("@")[2]
            if hostport:
                origin = req.host
                req.set_proxy(hostport, "http")
                if origin and not req.has_header("Host"):
                    req.add_unredirected_header("Host", origin)
        return req


@lru_cache(maxsize=16)
def opener_for(setting: str = "") -> urllib.request.OpenerDirector:
    """同一份设置复用一个 opener; 代理仍在每次请求时按 URL 解析."""
    clean = setting.strip()
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _SettingProxyHandler(clean),
    )


def open_request(
    request: urllib.request.Request,
    *,
    timeout: float,
    setting: str = "",
) -> http.client.HTTPResponse:
    return opener_for(setting).open(request, timeout=timeout)


__all__ = (
    "normalize_proxy_setting",
    "open_request",
    "opener_for",
    "resolve_proxy",
)
