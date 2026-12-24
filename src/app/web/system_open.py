"""用系统默认应用打开本机文件. 只负责拉起, 不做路径校验."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from ai.process import spawn

_LAUNCH_WAIT = 1.5


def open_with_system(path: Path) -> None:
    """交给系统默认应用打开 path. 启动失败抛 OSError, 由调用方转成用户可读错误."""
    if sys.platform == "win32":
        startfile = getattr(os, "startfile", None)
        if startfile is None:
            raise OSError("当前系统不支持 startfile")
        startfile(str(path))
        return
    argv = ["open", str(path)] if sys.platform == "darwin" else ["xdg-open", str(path)]
    process = spawn(argv)
    for pipe in (process.stdin, process.stdout, process.stderr):
        if pipe is not None:
            pipe.close()
    try:
        code = process.wait(timeout=_LAUNCH_WAIT)
    except subprocess.TimeoutExpired:
        return
    if code:
        raise OSError("系统应用打开失败")
