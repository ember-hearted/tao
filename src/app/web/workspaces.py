"""同一端口下每个目录拥有独立的会话、事件流和执行线程。"""

from __future__ import annotations

import re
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

    def _registered_path(self, key: str) -> Path | None:
        marker = self.directory / key / "path.txt"
        try:
            if (
                marker.is_symlink()
                or marker.parent.resolve() != marker.parent
                or not marker.is_file()
            ):
                return None
            path = Path(marker.read_text(encoding="utf-8"))
            if not path.is_absolute() or workspace_key(path) != key:
                return None
            resolved = workspace_path(path)
            # 旧版 macOS 记录可能只有大小写不同, 目录被改为指向别处的链接则拒绝恢复。
            if (
                resolved != path
                and workspace_sessions_dir(self.main.sessions_root, resolved).name != key
            ):
                return None
            return resolved
        except (OSError, ValueError, RuntimeError):
            return None

    def listing(self) -> dict[str, JsonValue]:
        apps = self._apps
        paths = {key: workspace_path(app.cwd) for key, app in apps.items()}
        if self.build:
            seen = set(paths.values())
            for marker in sorted(self.directory.glob("*/path.txt")):
                key = marker.parent.name
                if key in apps:
                    continue
                path = self._registered_path(key)
                if path is not None and path not in seen:
                    paths[key] = path
                    seen.add(path)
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

    def restore(self, raw: JsonValue) -> dict[str, JsonValue]:
        if not isinstance(raw, str) or (raw != "main" and not re.fullmatch(r"[0-9a-f]{24}", raw)):
            raise WebRequestError(400, "工作区标识无效")
        if self._closed or self.build is None:
            raise WebRequestError(409, "此服务未启用多工作区")
        if raw in self._apps:
            return {"id": raw}
        path = self._registered_path(raw)
        if path is None:
            raise WebRequestError(404, "找不到已登记的工作区, 请重新选择目录")
        return self._open(path, expected_id=raw)

    def open(self, raw: JsonValue) -> dict[str, JsonValue]:
        if not isinstance(raw, str) or not raw.strip():
            raise WebRequestError(400, "请输入工作区的绝对路径")
        return self._open(Path(raw.strip()))

    def _open(self, path: Path, *, expected_id: str | None = None) -> dict[str, JsonValue]:
        with self._creation:
            if self._closed or self.build is None:
                raise WebRequestError(409, "此服务未启用多工作区")
            try:
                path = path.expanduser()
                if not path.is_absolute() or not path.is_dir():
                    raise ValueError
                path = workspace_path(path, strict=True)
            except (OSError, ValueError, RuntimeError) as error:
                if expected_id is not None:
                    raise WebRequestError(
                        400, "工作区目录不存在或无法访问, 请重新选择目录"
                    ) from error
                raise WebRequestError(400, "需要服务器上已存在的目录绝对路径") from error
            directory = workspace_sessions_dir(self.main.sessions_root, path)
            key = directory.name
            if expected_id is not None and expected_id != key:
                raise WebRequestError(404, "工作区目录已变更, 请重新选择目录")
            if path == workspace_path(self.main.cwd):
                return {"id": "main"}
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
