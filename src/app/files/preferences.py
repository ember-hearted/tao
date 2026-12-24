"""User-level file associations. Only local picker results can add new applications."""

import threading
from collections import deque

from ai.message import JsonValue

from ..settings import load_settings, save_defaults
from . import opener


def preferences() -> dict[str, JsonValue]:
    try:
        return opener.validate_settings(load_settings().get("file_viewer", {}))
    except (OSError, ValueError):
        return opener.validate_settings({})


def _apps(settings: dict[str, JsonValue]) -> set[str]:
    rules = settings["rules"]
    assert isinstance(rules, dict)
    values = [settings["default"], settings["fallback"], *rules.values()]
    return {str(value) for value in values} - {"system", "preview", "ask"}


class AppSelection:
    def __init__(self) -> None:
        self._picked: deque[str] = deque(maxlen=64)
        self._lock = threading.Lock()
        self._dialog = threading.Lock()

    def pick(self, *, remember: bool = True) -> str | None:
        if not self._dialog.acquire(blocking=False):
            raise ValueError("请先完成当前的应用选择")
        try:
            path = opener.pick_application()
            if path and remember:
                with self._lock:
                    self._picked.append(path)
            return path
        finally:
            self._dialog.release()

    def save(self, value: object) -> dict[str, JsonValue]:
        settings = opener.validate_settings(value)
        with self._lock:
            if _apps(settings) - _apps(preferences()) - set(self._picked):
                raise ValueError("请通过本机应用选择框指定应用")
            save_defaults(file_viewer=settings)
            self._picked.clear()
        return settings
