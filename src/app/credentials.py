"""本地凭据读取. 只取 refs 段, 值只进进程环境, 不打印也不落盘.

从 scripts/_credentials.py 搬进应用层, 脚本与应用共用这一份实现.
"""

from __future__ import annotations

import os
from pathlib import Path

DEFAULT_CREDENTIALS = Path.home() / ".dsh" / ".credentials.yaml"


def load_refs(path: Path) -> dict[str, str]:
    """解析 refs 段: 环境变量名到值. 其余段忽略."""
    refs: dict[str, str] = {}
    inside_refs = False
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        if not line.startswith((" ", "\t")):
            inside_refs = line.strip() == "refs:"
            continue
        if not inside_refs:
            continue
        key, _, value = line.strip().partition(":")
        cleaned = value.strip().strip('"').strip("'")
        if key.strip() and cleaned:
            refs[key.strip()] = cleaned
    return refs


def credentials_env(*, required: bool = False) -> dict[str, str]:
    """合并进程环境与凭据文件的 refs. 没有凭据文件时, 可由环境变量或模型配置提供密钥."""
    path = Path(os.environ.get("DSH_CREDENTIALS", str(DEFAULT_CREDENTIALS))).expanduser()
    if not path.exists():
        if not required:
            return dict(os.environ)
        raise SystemExit(f"找不到凭据文件 {path}; 用 DSH_CREDENTIALS 指定路径")
    return {**os.environ, **load_refs(path)}


__all__ = ("DEFAULT_CREDENTIALS", "credentials_env", "load_refs")
