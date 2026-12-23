"""前端 markdown 渲染的行为测试: 用 node 跑 tests/js/, 没装 node 就跳过.

渲染器是浏览器脚本, 真正的断言在 node 的测试里; 这里只把它挂进门禁,
让 pytest 一条命令既跑 Python 也跑前端渲染.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NODE = shutil.which("node")


@unittest.skipIf(NODE is None, "本机没有 node, 跳过前端渲染测试")
class MarkdownRenderTest(unittest.TestCase):
    def test_markdown_suite_passes(self) -> None:
        scripts = sorted(ROOT.joinpath("tests", "js").glob("*.js"))
        self.assertTrue(scripts, "tests/js 下应有前端测试")
        result = subprocess.run(
            [str(NODE), "--test", *(os.fspath(path) for path in scripts)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_app_loads_the_renderer(self) -> None:
        index = (ROOT / "src" / "app" / "static" / "index.html").read_text(encoding="utf-8")
        app = (ROOT / "src" / "app" / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn("/markdown.js", index)
        self.assertLess(
            index.index("/markdown.js"),
            index.index("/app.js"),
            "渲染器要先于 app.js 加载",
        )
        self.assertIn("/cot.js", index)
        self.assertLess(
            index.index("/cot.js"),
            index.index("/app.js"),
            "思考空白整理要先于 app.js 加载",
        )
        self.assertIn("/slash-menu.js", index)
        self.assertLess(
            index.index("/slash-menu.js"),
            index.index("/app.js"),
            "斜杠菜单要先于 app.js 加载",
        )
        self.assertIn("slashMatches", app)
        self.assertIn("slashInsert", app)
        self.assertIn("markdown.render", app)
        self.assertIn('href="/tau.svg"', index)
        self.assertIn('src="/tau.svg"', index)
        self.assertTrue((ROOT / "src" / "app" / "static" / "tau.svg").is_file())

    def test_assistant_markdown_collapses_source_whitespace(self) -> None:
        """助手正文靠 markdown 结构换行, 容器不能保留原始空白; 需要原样的表面显式保留."""
        css = (ROOT / "src" / "app" / "static" / "style.css").read_text(encoding="utf-8")
        normalized = re.sub(r"\s+", " ", css)
        agent_rules = re.findall(r"\.msg--agent \.text\s*\{([^}]*)\}", normalized)
        self.assertTrue(agent_rules, "找不到 .msg--agent .text 规则")
        for body in agent_rules:
            self.assertNotRegex(
                body,
                r"white-space\s*:\s*(?:pre|pre-wrap|pre-line|break-spaces)",
                "助手正文容器保留原始空白会把块间换行渲染成空行",
            )
        preserving = (
            ".msg--agent .text pre code",
            ".tool__in, .tool__out",
            ".thinking__body",
            ".msg--user .msg__body",
        )
        for selector in preserving:
            matches = re.findall(re.escape(selector) + r"\s*\{([^}]*)\}", normalized)
            self.assertTrue(matches, f"找不到 {selector} 规则")
            self.assertTrue(
                any(re.search(r"white-space\s*:\s*(?:pre|pre-wrap)", body) for body in matches),
                f"{selector} 应显式保留原始空白",
            )
