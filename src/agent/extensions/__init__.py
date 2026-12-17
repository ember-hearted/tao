"""扩展宿主. 加载外部扩展模块, 收集工具, 命令与钩子, 交给 Agent 使用."""

from .loader import load_extensions
from .registry import ComposedHooks, ExtensionDraft, ExtensionRegistry
from .types import (
    ActivateFunction,
    CommandHandler,
    CommandResult,
    Extension,
    ExtensionAPI,
    ExtensionError,
    HookHandler,
    HookName,
    QuickAction,
    QuickActionContext,
    QuickActionHandler,
    QuickActionKind,
    QuickActionResult,
    RegisteredCommand,
    RegisteredSection,
)

__all__ = (
    "ActivateFunction",
    "CommandHandler",
    "CommandResult",
    "ComposedHooks",
    "Extension",
    "ExtensionAPI",
    "ExtensionDraft",
    "ExtensionError",
    "ExtensionRegistry",
    "HookHandler",
    "HookName",
    "QuickAction",
    "QuickActionContext",
    "QuickActionHandler",
    "QuickActionKind",
    "QuickActionResult",
    "RegisteredCommand",
    "RegisteredSection",
    "load_extensions",
)
