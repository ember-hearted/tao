"""四包边界钉子: 用 ast 真扫源码, 防止分层回潮.

只允许 ai <- agent 与 ai <- workspace, app 坐在三层之上:
- ai 不能导入 agent, workspace 或 app
- agent 不能导入 workspace 或 app
- workspace 只依赖 ai
- app 允许导入 ai, agent 与 workspace
- 反向导入 app 从其它包不允许
- 跨包只准用公开名: 不能从别的包导入下划线开头的模块或符号

agent 包内部再分一层: 循环、权限、规则、自动审查与单轮判定模块只做循环与权限,
只允许相对导入彼此, 不导入会话、投影或 GeneralAgent. 扫描对象是 src 下
四个包的全部 .py 文件, 不维护模块清单.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGE_ROOTS = {
    "ai": REPO_ROOT / "src" / "ai",
    "agent": REPO_ROOT / "src" / "agent",
    "workspace": REPO_ROOT / "src" / "workspace",
    "app": REPO_ROOT / "src" / "app",
}
ALLOWED_IMPORTS: dict[str, frozenset[str]] = {
    "ai": frozenset(),
    "agent": frozenset({"ai"}),
    "workspace": frozenset({"ai"}),
    "app": frozenset({"ai", "agent", "workspace"}),
}
# 审查与规则同属循环层, 递归依赖会话与装配模块也不允许.
_LOOP_MODULES = ("agent.py", "decision.py", "loop.py", "permissions.py", "rules.py", "review.py")
_LOOP_RELATIVE = frozenset({".decision", ".loop", ".permissions", ".rules", ".review"})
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


def test_loop_modules_do_not_import_the_session_runtime() -> None:
    offenses: list[str] = []
    root = PACKAGE_ROOTS["agent"]
    for name in _LOOP_MODULES:
        path = root / name
        for node in ast.walk(_parse(path)):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0] == "agent":
                        offenses.append(f"{name}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module and node.module.split(".")[0] == "agent":
                    offenses.append(f"{name}: from {node.module} import ...")
                elif node.level == 1:
                    relative = "." + (node.module or "")
                    if relative not in _LOOP_RELATIVE:
                        offenses.append(f"{name}: from {relative} import ...")
                elif node.level > 1:
                    offenses.append(f"{name}: relative import level {node.level}")
    assert not offenses, "循环模块越进了会话运行时:\n" + "\n".join(offenses)


def test_cross_package_imports_use_public_names() -> None:
    offenses = [
        f"{_display(path)}: {use}"
        for package in sorted(PACKAGE_ROOTS)
        for path in _python_files(package)
        for use in _private_cross_package_uses(package, path)
    ]
    assert not offenses, "跨包导入了私有名:\n" + "\n".join(offenses)


def test_runtime_process_launches_use_shared_spawn() -> None:
    forbidden = {
        "Popen",
        "create_subprocess_exec",
        "create_subprocess_shell",
        "CreateProcess",
        "check_output",
        "check_call",
        "popen",
        "posix_spawn",
        "posix_spawnp",
    }
    offenses: list[str] = []
    for path in (REPO_ROOT / "src").rglob("*.py"):
        if path == PACKAGE_ROOTS["ai"] / "process.py":
            continue
        for node in ast.walk(_parse(path)):
            if not isinstance(node, ast.Call):
                continue
            call = ast.unparse(node.func)
            if call.rsplit(".", 1)[-1] in forbidden or call in (
                "subprocess.run",
                "subprocess.call",
                "os.system",
            ):
                offenses.append(f"{_display(path)}:{node.lineno} {call}")
    assert not offenses, offenses
