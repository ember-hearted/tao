"""ToolRegistry 自检. 覆盖重复名、类别一致性、取用、副本与容器协议."""

from __future__ import annotations

import unittest

from workspace.tools.read import ReadTool
from workspace.tools.registry import ToolRegistry
from workspace.tools.write import WriteTool


class ToolRegistryTest(unittest.TestCase):
    def test_duplicate_name_errors(self) -> None:
        registry = ToolRegistry()
        registry.add(ReadTool())
        with self.assertRaises(ValueError):
            registry.add(ReadTool())

    def test_read_only_category_mismatch_errors(self) -> None:
        registry = ToolRegistry()
        tool = WriteTool()
        tool.read_only = True
        with self.assertRaises(ValueError):
            registry.add(tool)

    def test_get_hit_and_miss(self) -> None:
        registry = ToolRegistry()
        tool = ReadTool()
        registry.add(tool)
        self.assertIs(registry.get("read"), tool)
        self.assertIsNone(registry.get("nope"))

    def test_tools_returns_independent_copy(self) -> None:
        registry = ToolRegistry()
        registry.add(ReadTool())
        first = registry.tools()
        second = registry.tools()
        self.assertIsNot(first, second)
        first.clear()
        self.assertEqual(len(registry), 1)
        self.assertIsNotNone(registry.get("read"))

    def test_declarations_returns_independent_copy(self) -> None:
        registry = ToolRegistry()
        registry.add(ReadTool())
        first = registry.declarations()
        second = registry.declarations()
        self.assertIsNot(first, second)
        first.clear()
        self.assertEqual(len(registry.declarations()), 1)

    def test_len_and_contains(self) -> None:
        registry = ToolRegistry()
        self.assertEqual(len(registry), 0)
        registry.add(ReadTool())
        self.assertEqual(len(registry), 1)
        self.assertIn("read", registry)
        self.assertNotIn("nope", registry)


if __name__ == "__main__":
    unittest.main()
