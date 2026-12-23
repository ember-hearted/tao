"""扩展加载器. 扫描目录里的 *.py, 每个文件当独立模块加载并调用 activate.

一个扩展失败只记进 registry.errors, 其它扩展照常加载. 扩展模块不进普通包
命名空间: 用 importlib 从文件路径建独立模块名, 因此不要求目录是 Python 包.
"""

from __future__ import annotations

import importlib.util
import itertools
import sys
from pathlib import Path
from typing import cast

from .registry import ExtensionDraft, ExtensionRegistry
from .types import ActivateFunction, ExtensionError, ExtensionHost

# 模块名前缀, 避免和真实包撞名.
MODULE_PREFIX = "tao_extension_"
_counter = itertools.count(1)


def load_extensions(paths: list[Path], *, host: ExtensionHost | None = None) -> ExtensionRegistry:
    """按给定目录顺序加载扩展. 不存在的目录跳过, 空目录得到空注册表."""
    registry = ExtensionRegistry()
    for directory in paths:
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.py")):
            if path.name.startswith("_"):
                continue
            _load_one(registry, path, host)
    return registry


def _load_one(registry: ExtensionRegistry, path: Path, host: ExtensionHost | None) -> None:
    """加载单个扩展文件. 任何异常都变成一条错误, 不影响后续文件."""
    module_name = f"{MODULE_PREFIX}{path.stem}_{next(_counter)}"
    try:
        spec = importlib.util.spec_from_file_location(module_name, path)
        if spec is None or spec.loader is None:
            registry.errors.append(ExtensionError(path=str(path), error="无法建立模块加载器"))
            return
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        raw_activate = getattr(module, "activate", None)
        if not callable(raw_activate):
            registry.errors.append(
                ExtensionError(path=str(path), error="模块缺少 activate(api) 函数")
            )
            return
        activate = cast(ActivateFunction, raw_activate)
        draft = ExtensionDraft(host)
        activate(draft)
        registry.commit(draft)
    except Exception as error:  # 扩展是外部代码, 单个失败不拖垮其它
        registry.errors.append(
            ExtensionError(path=str(path), error=f"{type(error).__name__}: {error}")
        )


__all__ = ("load_extensions",)
