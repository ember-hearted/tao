"""五包边界钉子: 用 ast 真扫源码, 防止分层回潮.

只允许 ai <- agent <- runtime 与 ai <- agent <- coding, app 坐在四层之上:
- ai 不能导入 agent, runtime 或 coding
- agent 不能导入 runtime 或 coding
- runtime 不能导入 coding
- coding 的 domain 模块 (tools/plugins/mcp) 不能导入 runtime
- coding 只依赖 ai 与 agent, 不导入 runtime; 通用 agent 门面在 runtime.general
- app 允许导入 ai, agent, runtime 与 coding
- 反向导入 app 从其它包不允许
- 跨包只准用公开名: 不能从别的包导入下划线开头的模块或符号

扫描对象是 src 下五个包的全部 .py 文件, 不维护模块清单.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGE_ROOTS = {
    "ai": REPO_ROOT / "src" / "ai",
    "agent": REPO_ROOT / "src" / "agent",
    "runtime": REPO_ROOT / "src" / "runtime",
    "coding": REPO_ROOT / "src" / "coding",
    "app": REPO_ROOT / "src" / "app",
}
ALLOWED_IMPORTS: dict[str, frozenset[str]] = {
    "ai": frozenset(),
    "agent": frozenset({"ai"}),
    "runtime": frozenset({"ai", "agent"}),
    "coding": frozenset({"ai", "agent"}),
    "app": frozenset({"ai", "agent", "runtime", "coding"}),
}
# 没有产品门面例外: coding 的任何文件都不能导入 runtime 或 app.
PRODUCT_FACADE_IMPORTS: dict[Path, frozenset[str]] = {}


def _python_files(package: str) -> list[Path]:
    root = PACKAGE_ROOTS[package]
    assert root.is_dir(), f"缺少包源码目录: {root}"
    files = sorted(root.rglob("*.py"))
    assert files, f"包 {package} 下没有 Python 源码: {root}"
    return files


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _display(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


def _absolute_imports(path: Path) -> list[str]:
    modules: list[str] = []
    for node in ast.walk(_parse(path)):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules.append(node.module)
    return modules


def _allowed_for(package: str, path: Path) -> frozenset[str]:
    extra = PRODUCT_FACADE_IMPORTS.get(path, frozenset())
    return ALLOWED_IMPORTS[package] | extra


def _private_cross_package_uses(package: str, path: Path) -> list[str]:
    """列出该文件从另一个包拉取的私有模块或私有符号."""
    uses: list[str] = []
    for node in ast.walk(_parse(path)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if (
                    parts[0] in PACKAGE_ROOTS
                    and parts[0] != package
                    and any(part.startswith("_") for part in parts[1:])
                ):
                    uses.append(f"import {alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            parts = node.module.split(".")
            if parts[0] not in PACKAGE_ROOTS or parts[0] == package:
                continue
            if any(part.startswith("_") for part in parts[1:]):
                uses.append(f"from {node.module} import ...")
            for alias in node.names:
                if alias.name.startswith("_"):
                    uses.append(f"from {node.module} import {alias.name}")
    return uses


@pytest.mark.parametrize("package", sorted(PACKAGE_ROOTS))
def test_layering_only_allows_downward_imports(package: str) -> None:
    offenses = [
        f"{_display(path)}: {module}"
        for path in _python_files(package)
        for module in _absolute_imports(path)
        if module.split(".")[0] in PACKAGE_ROOTS
        and module.split(".")[0] != package
        and module.split(".")[0] not in _allowed_for(package, path)
    ]
    assert not offenses, f"{package} 出现越层导入:\n" + "\n".join(offenses)


def test_cross_package_imports_use_public_names() -> None:
    offenses = [
        f"{_display(path)}: {use}"
        for package in sorted(PACKAGE_ROOTS)
        for path in _python_files(package)
        for use in _private_cross_package_uses(package, path)
    ]
    assert not offenses, "跨包导入了私有名:\n" + "\n".join(offenses)
