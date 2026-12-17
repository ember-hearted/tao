"""路径解析. 移植自 pi 的 utils/paths.ts 与 tools/path-utils.ts.

处理 ~、@ 前缀、Unicode 空格、Git Bash 风格盘符, 以及 macOS 文件名的
NFD 与弯引号变体. 这台机器是 Windows, 其中几条分支平时用不到, 但行为一致.
"""

from __future__ import annotations

import os
import re
import unicodedata
from urllib.parse import unquote, urlparse

_UNICODE_SPACES = re.compile("[\u00a0\u2000-\u200a\u202f\u205f\u3000]")
_WINDOWS_SHELL = re.compile(r"^/(?:mnt/|cygdrive/)?([a-z])(?:/(.*))?$", re.IGNORECASE)
_AM_PM = re.compile(r" (AM|PM)\.", re.IGNORECASE)
_NARROW_NO_BREAK_SPACE = "\u202f"
_CURLY_QUOTE = "\u2019"


def normalize_windows_shell_path(file_path: str) -> str:
    """把 Git Bash / MSYS / Cygwin 的 /c/... 转成 C:\\..."""
    if not file_path.startswith("/") or file_path.startswith("//") or "\\" in file_path:
        return file_path
    match = _WINDOWS_SHELL.match(file_path)
    if not match:
        return file_path
    drive = match.group(1).upper()
    suffix = (match.group(2) or "").replace("/", "\\")
    return f"{drive}:\\{suffix}"


def _file_url_to_path(url: str) -> str:
    """file:// URL 转本地路径. 自己写, 因为 urllib 的转换在 3.14 已废弃."""
    raw = unquote(urlparse(url).path)
    if os.name == "nt" and raw.startswith("/") and len(raw) > 2 and raw[2] == ":":
        raw = raw[1:]
    return raw


def normalize_path(
    value: str,
    *,
    trim: bool = False,
    expand_tilde: bool = True,
    home_dir: str | None = None,
    strip_at_prefix: bool = False,
    normalize_unicode_spaces: bool = False,
) -> str:
    normalized = value.strip() if trim else value
    if normalize_unicode_spaces:
        normalized = _UNICODE_SPACES.sub(" ", normalized)
    if strip_at_prefix and normalized.startswith("@"):
        normalized = normalized[1:]
    if os.name == "nt":
        normalized = normalize_windows_shell_path(normalized)
    if expand_tilde:
        home = home_dir or os.path.expanduser("~")
        if normalized == "~":
            return home
        if normalized.startswith("~/") or (os.name == "nt" and normalized.startswith("~\\")):
            return os.path.join(home, normalized[2:])
    if normalized.startswith("file://"):
        return _file_url_to_path(normalized)
    return normalized


def resolve_path(
    value: str,
    base_dir: str,
    *,
    trim: bool = False,
    expand_tilde: bool = True,
    home_dir: str | None = None,
    strip_at_prefix: bool = False,
    normalize_unicode_spaces: bool = False,
) -> str:
    normalized = normalize_path(
        value,
        trim=trim,
        expand_tilde=expand_tilde,
        home_dir=home_dir,
        strip_at_prefix=strip_at_prefix,
        normalize_unicode_spaces=normalize_unicode_spaces,
    )
    normalized_base = normalize_path(base_dir)
    if os.path.isabs(normalized):
        return os.path.normpath(normalized)
    return os.path.normpath(os.path.join(normalized_base, normalized))


def expand_path(value: str) -> str:
    return normalize_path(value, normalize_unicode_spaces=True, strip_at_prefix=True)


def resolve_to_cwd(value: str, cwd: str) -> str:
    return resolve_path(value, cwd, normalize_unicode_spaces=True, strip_at_prefix=True)


def path_exists(file_path: str) -> bool:
    return os.path.exists(file_path)


def _am_pm_variant(file_path: str) -> str:
    return _AM_PM.sub(lambda match: f"{_NARROW_NO_BREAK_SPACE}{match.group(1)}.", file_path)


def _nfd_variant(file_path: str) -> str:
    return unicodedata.normalize("NFD", file_path)


def _curly_variant(file_path: str) -> str:
    return file_path.replace("'", _CURLY_QUOTE)


def resolve_read_path(file_path: str, cwd: str) -> str:
    """读文件用的路径. 原名不存在时按 pi 的顺序试 macOS 的几种变体."""
    resolved = resolve_to_cwd(file_path, cwd)
    if path_exists(resolved):
        return resolved
    variants = (
        _am_pm_variant(resolved),
        _nfd_variant(resolved),
        _curly_variant(resolved),
        _curly_variant(_nfd_variant(resolved)),
    )
    for variant in variants:
        if variant != resolved and path_exists(variant):
            return variant
    return resolved
