"""同一端口下每个目录拥有独立的会话、事件流和执行线程。"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path

from agent.session import workspace_key, workspace_path, workspace_sessions_dir
from ai.message import JsonValue

from .folder_dialog import FolderDialogError, pick_folder
from .handlers import WebApp, WebRequestError


class Workspaces:
    def __init__(self, main: WebApp) -> None:
        self.main = main
        self.build: Callable[[Path], WebApp] | None = None
        self._apps = {"main": main}
        self._creation = threading.Lock()
        self._closed = False

    @property
    def directory(self) -> Path:
        return self.main.sessions_root / "workspaces"

    def get(self, key: str) -> WebApp:
        app = self._apps.get(key)
        if app is None:
            raise WebRequestError(404, "工作区未打开, 请从侧栏重新打开")
        return app

    def listing(self) -> dict[str, JsonValue]:
        apps = self._apps
        paths = {key: workspace_path(app.cwd) for key, app in apps.items()}
        if self.build:
            seen = set(paths.values())
            for marker in sorted(self.directory.glob("*/path.txt")):
                try:
                    path = Path(marker.read_text(encoding="utf-8"))
                    if not path.is_absolute() or workspace_key(path) != marker.parent.name:
                        continue
                    resolved = workspace_path(path)
                    if resolved not in seen:
                        paths[marker.parent.name] = resolved
                        seen.add(resolved)
                except (OSError, ValueError):
                    continue
        rows: list[JsonValue] = [
            {
                "id": key,
                "name": path.name or str(path),
                "path": str(path),
                "open": key in apps,
                "running": key in apps and apps[key].running,
            }
            for key, path in paths.items()
        ]
        return {"workspaces": rows, "can_add": self.build is not None}

    def open(self, raw: JsonValue) -> dict[str, JsonValue]:
        if not isinstance(raw, str) or not raw.strip():
            raise WebRequestError(400, "请输入工作区的绝对路径")
        try:
            path = Path(raw.strip()).expanduser()
            if not path.is_absolute() or not path.is_dir():
                raise ValueError
            path = workspace_path(path, strict=True)
        except (OSError, ValueError, RuntimeError) as error:
            raise WebRequestError(400, "需要服务器上已存在的目录绝对路径") from error
        with self._creation:
            if self._closed or self.build is None:
                raise WebRequestError(409, "此服务未启用多工作区")
            if path == workspace_path(self.main.cwd):
                return {"id": "main"}
            directory = workspace_sessions_dir(self.main.sessions_root, path)
            key = directory.name
            if key not in self._apps:
                try:
                    directory.mkdir(parents=True, exist_ok=True)
                    if directory.resolve() != directory:
                        raise ValueError("工作区会话目录不能是符号链接")
                    marker = directory / "path.txt"
                    app = self.build(path)
                    try:
                        if not marker.exists():
                            with marker.open("x", encoding="utf-8") as file:
                                file.write(str(path))
                    except OSError:
                        app.close()
                        raise
                    # 发布新快照, 已打开的工作区不必等待新目录的 MCP 握手。
                    self._apps = {**self._apps, key: app}
                except Exception as error:
                    raise WebRequestError(400, f"无法打开工作区: {error}") from error
        return {"id": key}

    def pick(self) -> dict[str, JsonValue]:
        """打开本机文件夹选择框. 用户取消时返回空路径, 不算失败."""
        with self._creation:
            if self._closed or self.build is None:
                raise WebRequestError(409, "此服务未启用多工作区")
        try:
            chosen = pick_folder()
        except FolderDialogError as error:
            raise WebRequestError(503, str(error)) from error
        if chosen.cancelled or not chosen.path:
            return {"cancelled": True, "path": None}
        return {"cancelled": False, "path": chosen.path}

    def close(self) -> None:
        with self._creation:
            self._closed = True
            apps = list(self._apps.values())
        for app in apps:
            app.close()
