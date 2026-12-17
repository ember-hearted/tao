import ast
from pathlib import Path


def test_import_directions():
    root = Path("src/tao")
    allowed = {
        "ai": set(),
        "tools": {"ai"},
        "coding": {"tools"},
        "agent": {"ai"},
        "runtime": {"ai", "tools", "agent"},
        "app": {"runtime", "agent", "ai", "tools"},
    }
    for layer, dependencies in allowed.items():
        for file in (root / layer).rglob("*.py"):
            for node in ast.walk(ast.parse(file.read_text())):
                if isinstance(node, ast.ImportFrom):
                    parts = (node.module or "").split(".")
                    if node.level == 2:
                        target = parts[0]
                    elif parts[0] == "tao":
                        target = parts[1] if len(parts) > 1 else ""
                    else:
                        continue
                    assert target == layer or target in dependencies, (
                        file,
                        node.lineno,
                        target,
                    )
