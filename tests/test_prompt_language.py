"""English model-facing prompts and the output-language setting."""

from __future__ import annotations

import re
import unittest
from typing import cast

from agent.prompt import (
    DEFAULT_DOCS,
    DEFAULT_PREAMBLE,
    DEFAULT_SECTION_ORDERS,
    build_default_sections,
    output_language_section,
)
from app.settings import output_language_choice, output_language_mode
from workspace.tools.bash import BashTool
from workspace.tools.edit import EditTool
from workspace.tools.find import FindTool
from workspace.tools.grep import GrepTool
from workspace.tools.ls import LsTool
from workspace.tools.read import ReadTool
from workspace.tools.write import WriteTool

_CJK = re.compile(r"[\u4e00-\u9fff]")


def _strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        values = cast("dict[str, object]", value)
        return [item for entry in values.values() for item in _strings(entry)]
    if isinstance(value, (list, tuple)):
        values = cast("list[object] | tuple[object, ...]", value)
        return [item for entry in values for item in _strings(entry)]
    return []


class OutputLanguageSectionTest(unittest.TestCase):
    def test_language_section_is_last_and_follows_the_requested_language(self) -> None:
        sections = build_default_sections(cwd=".", tools=(), output_language="zh")
        self.assertEqual(list(sections)[-1], "output_language")
        self.assertEqual(sections["output_language"], output_language_section("zh"))
        self.assertIn("Chinese", sections["output_language"])
        self.assertIn("English", output_language_section("en"))
        self.assertIn("same language", output_language_section("auto"))
        self.assertGreater(DEFAULT_SECTION_ORDERS["output_language"], DEFAULT_SECTION_ORDERS["cwd"])

    def test_settings_accept_language_tokens(self) -> None:
        self.assertEqual(output_language_choice("auto"), "auto")
        self.assertEqual(output_language_choice("中文"), "zh")
        self.assertEqual(output_language_choice("english"), "en")
        self.assertEqual(output_language_mode("en"), "en")
        with self.assertRaises(ValueError):
            output_language_choice("klingon")
        with self.assertRaises(ValueError):
            output_language_mode("klingon")


class EnglishModelFacingPromptsTest(unittest.TestCase):
    def test_default_prompt_text_is_english(self) -> None:
        for text in (DEFAULT_PREAMBLE, DEFAULT_DOCS):
            self.assertIsNone(_CJK.search(text), text)

    def test_builtin_tool_descriptions_and_schemas_are_english(self) -> None:
        tools = (ReadTool(), FindTool(), GrepTool(), LsTool(), EditTool(), WriteTool(), BashTool())
        for tool in tools:
            for value in (
                tool.description,
                getattr(tool, "prompt_snippet", ""),
                getattr(tool, "prompt_guidelines", "") or "",
            ):
                self.assertIsNone(_CJK.search(str(value)), f"{tool.name}: {value}")
            for text in _strings(tool.parameters.properties):
                self.assertIsNone(_CJK.search(text), f"{tool.name}: {text}")
            for text in _strings(tool.output_schema):
                self.assertIsNone(_CJK.search(text), f"{tool.name}: {text}")


if __name__ == "__main__":
    unittest.main()
