"""路径解析. 实现在 `ai.path`, 这里再导出, 工具继续从本模块取用.

处理 ~、@ 前缀、Unicode 空格、Git Bash 风格盘符, 以及 macOS 文件名的
NFD 与弯引号变体.
"""

from ai.path import (
    PathContext,
    expand_path,
    normalize_path,
    normalize_windows_shell_path,
    path_exists,
    resolve_path,
    resolve_read_path,
    resolve_to_cwd,
)

__all__ = (
    "PathContext",
    "expand_path",
    "normalize_path",
    "normalize_windows_shell_path",
    "path_exists",
    "resolve_path",
    "resolve_read_path",
    "resolve_to_cwd",
)
