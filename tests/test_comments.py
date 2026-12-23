"""注释卫生检查器的测试。

真实仓库必须零错误; 临时目录注入装饰分隔注释或过高密度时必须报出来。
文档字符串、字符串字面量、工具指令和小文件应被放过。
"""

from __future__ import annotations

from pathlib import Path

from scripts.check_comments import check_file, check_repo

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _many_code_lines(count: int) -> str:
    return "\n".join(f"value_{index} = {index}" for index in range(count))


def test_repository_comments_are_clean() -> None:
    assert check_repo(REPO_ROOT) == []


def test_python_divider_banner_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "src" / "banner.py"
    _write(path, "value = 1\n# ==========\nvalue = 2\n")

    errors = check_file(path, tmp_path)

    assert any("装饰分隔注释" in error for error in errors)


def test_js_and_css_divider_banners_are_rejected(tmp_path: Path) -> None:
    js_path = tmp_path / "src" / "banner.js"
    css_path = tmp_path / "src" / "banner.css"
    _write(js_path, "const value = 1;\n// ----------\n")
    _write(css_path, "body { color: red; }\n/* ********** */\n")

    js_errors = check_file(js_path, tmp_path)
    css_errors = check_file(css_path, tmp_path)

    assert any("装饰分隔注释" in error for error in js_errors)
    assert any("装饰分隔注释" in error for error in css_errors)


def test_density_cap_is_enforced(tmp_path: Path) -> None:
    path = tmp_path / "src" / "dense.py"
    comments = "\n".join(f"# note {index}" for index in range(10))
    code = _many_code_lines(30)
    _write(path, f"{comments}\n{code}\n")

    errors = check_file(path, tmp_path)

    assert any("注释密度" in error for error in errors)


def test_small_files_skip_density_cap(tmp_path: Path) -> None:
    path = tmp_path / "src" / "small.py"
    comments = "\n".join(f"# note {index}" for index in range(10))
    code = _many_code_lines(10)
    _write(path, f"{comments}\n{code}\n")

    assert check_file(path, tmp_path) == []


def test_docstrings_and_string_literals_are_not_comments(tmp_path: Path) -> None:
    path = tmp_path / "src" / "strings.py"
    docstring = "\n".join(
        [
            '"""模块说明。',
            "# ==========",
            "# note 1",
            "# note 2",
            "# note 3",
            "# note 4",
            "# note 5",
            "# note 6",
            "# note 7",
            "# note 8",
            '"""',
        ]
    )
    body = "\n".join(
        [
            'BANNER = "# ----------"',
            "TEXT = '''",
            "# ************",
            "# still a string",
            "'''",
            _many_code_lines(30),
        ]
    )
    _write(path, f"{docstring}\n{body}\n")

    assert check_file(path, tmp_path) == []


def test_tool_directives_are_exempt_from_density(tmp_path: Path) -> None:
    path = tmp_path / "src" / "directives.py"
    directives = "\n".join(
        [
            "#!/usr/bin/env python3",
            "# noqa: F401",
            "# pyright: ignore",
            "# type: ignore",
            "# pragma: no cover",
            "# noqa: F401",
            "# pyright: ignore",
            "# type: ignore",
        ]
    )
    _write(path, f"{directives}\n{_many_code_lines(30)}\n")

    assert check_file(path, tmp_path) == []


def test_js_eslint_directive_and_string_are_exempt(tmp_path: Path) -> None:
    path = tmp_path / "src" / "directives.js"
    lines = [
        "/* eslint-disable no-console */",
        'const banner = "// ----------";',
        "const block = '/* ********** */';",
        *[f"const value_{index} = {index};" for index in range(30)],
    ]
    _write(path, "\n".join(lines) + "\n")

    assert check_file(path, tmp_path) == []
