"""内置文件工具的访问边界。直接路径与递归枚举共用规则。"""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

from ai.providers.config import user_models_path

DENIED = "拒绝访问工作区外或受保护的文件"
_SOURCE = Path(__file__).resolve().parents[2]
_PACKAGES = tuple(_SOURCE / name for name in ("agent", "ai", "app", "workspace"))
_LOG = logging.getLogger("tao.security")


class FileAccess:
    def __init__(self, cwd: str) -> None:
        self.root = Path(cwd).resolve()
        credentials = Path(os.environ.get("DSH_CREDENTIALS", "~/.dsh/.credentials.yaml"))
        self.configs = {user_models_path().resolve(), credentials.expanduser().resolve()}
        self.private = (*_PACKAGES, Path.home() / ".tao", self.root / ".agents" / "agents")

    def allows(self, path: str, *, direct: bool = False) -> bool:
        try:
            target = Path(path)
            if direct:
                target = target.resolve()
            elif target.is_symlink() or target.is_junction():
                return False
            if self._public(target):
                return True
        except (OSError, ValueError, RuntimeError):
            pass
        if direct:
            _LOG.warning("拒绝文件访问")
        return False

    def _public(self, path: Path) -> bool:
        if not path.is_relative_to(self.root) or path in self.configs:
            return False
        if any(path.is_relative_to(directory) for directory in self.private):
            return False
        if any(
            part.casefold() in {".tao", ".git", ".env", ".credentials.yaml"} for part in path.parts
        ):
            return False
        if os.name == "nt" and any(":" in part for part in path.parts[1:]):
            return False
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return True
        return stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
