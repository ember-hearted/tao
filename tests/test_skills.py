"""技能系统自检.

覆盖: SKILL.md 与根目录裸 .md 的发现规则, frontmatter 最简解析(单行,
| 与 > 多行值, 额外字段), .gitignore 跳过规则, 技能名校验,
同名覆盖(后者覆盖前者, 项目级覆盖用户级)与错误收集,
SkillTool 命中与未命中, skills 段渲染与空目录为空段,
force_skills 参数与 frontmatter 标记把正文拼进提示.
"""

from __future__ import annotations

import asyncio
import unittest
from collections.abc import Callable, Sequence
from pathlib import Path
from tempfile import TemporaryDirectory

from agent.prompt import (
    SECTION_ORDER,
    build_default_sections,
    forced_skills_section,
    skills_section,
)
from agent.skills import SkillCatalog, default_skill_roots, load_skills
from agent.skills.tool import SkillTool
from ai.message import JsonValue, TextContent
from ai.tool import ToolContext, ToolResult
from workspace.tools.registry import ToolRegistry


class Abort:
    def __init__(self, aborted: bool = False) -> None:
        self.aborted = aborted

    def add_listener(self, listener: Callable[[], None]) -> None:
        del listener


def result_text(result: ToolResult) -> str:
    return "".join(block.text for block in result.content if isinstance(block, TextContent))


def write_skill(root: Path, sub: str, content: str) -> Path:
    directory = root / sub
    directory.mkdir(parents=True)
    path = directory / "SKILL.md"
    path.write_bytes(content.encode("utf-8"))
    return path


def write_markdown(root: Path, relative: str, content: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode("utf-8"))
    return path


def run_skill(tool: SkillTool, cwd: Path, name: JsonValue) -> ToolResult:
    context = ToolContext(cwd=str(cwd), signal=Abort())
    return asyncio.run(tool.execute("call-skill", {"name": name}, context))


class SkillDiscoveryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_frontmatter_name_description_and_body(self) -> None:
        path = write_skill(
            self.root,
            "demo",
            "---\nname: \"demo-skill\"\ndescription: '演示技能'\n---\n\n# 正文\n按步骤做.\n",
        )
        catalog = load_skills([self.root])
        self.assertEqual(list(catalog.by_name), ["demo-skill"])
        skill = catalog.by_name["demo-skill"]
        self.assertEqual(skill.description, "演示技能")
        self.assertEqual(skill.body, "# 正文\n按步骤做.")
        self.assertEqual(skill.path, path)
        self.assertEqual(catalog.errors, ())
        self.assertEqual([item.name for item in catalog.skills], ["demo-skill"])

    def test_skill_without_frontmatter_uses_directory_name(self) -> None:
        write_skill(self.root, "plain", "# 无头技能\n直接生效.\n")
        catalog = load_skills([self.root])
        skill = catalog.by_name["plain"]
        self.assertEqual(skill.description, "")
        self.assertEqual(skill.body, "# 无头技能\n直接生效.")
        self.assertEqual(catalog.errors, ())

    def test_nested_directories_are_scanned(self) -> None:
        write_skill(self.root, "one/deep/alpha", "---\nname: alpha\ndescription: 甲\n---\n甲正文")
        write_skill(self.root, "two/beta", "---\nname: beta\ndescription: 乙\n---\n乙正文")
        catalog = load_skills([self.root])
        self.assertEqual([item.name for item in catalog.skills], ["alpha", "beta"])

    def test_skill_root_stops_recursion(self) -> None:
        write_skill(self.root, "outer", "---\nname: outer\ndescription: 外层\n---\n外层正文")
        write_skill(self.root, "outer/inner", "---\nname: inner\ndescription: 内层\n---\n内层正文")
        catalog = load_skills([self.root])
        self.assertEqual([item.name for item in catalog.skills], ["outer"])

    def test_unclosed_frontmatter_is_collected(self) -> None:
        path = write_skill(self.root, "broken", "---\nname: broken\n正文没有闭合\n")
        catalog = load_skills([self.root])
        self.assertEqual(catalog.skills, ())
        self.assertEqual(len(catalog.errors), 1)
        self.assertIn(str(path), catalog.errors[0])
        self.assertIn("闭合", catalog.errors[0])

    def test_malformed_frontmatter_line_is_collected(self) -> None:
        path = write_skill(self.root, "broken", "---\nname broken\n---\n正文\n")
        catalog = load_skills([self.root])
        self.assertEqual(catalog.skills, ())
        self.assertEqual(len(catalog.errors), 1)
        self.assertIn(str(path), catalog.errors[0])
        self.assertIn("key: value", catalog.errors[0])

    def test_bad_skill_does_not_hide_good_one(self) -> None:
        write_skill(self.root, "bad", "---\nname: bad\n")
        write_skill(self.root, "good", "---\nname: good\ndescription: 好技能\n---\n好正文")
        catalog = load_skills([self.root])
        self.assertEqual([item.name for item in catalog.skills], ["good"])
        self.assertEqual(len(catalog.errors), 1)

    def test_missing_root_is_silent(self) -> None:
        catalog = load_skills([self.root / "absent"])
        self.assertEqual(catalog.skills, ())
        self.assertEqual(catalog.errors, ())

    def test_default_roots_user_then_project(self) -> None:
        work = self.root / "work"
        roots = default_skill_roots(work)
        self.assertEqual(roots[0], Path.home() / ".agents" / "skills")
        self.assertEqual(roots[1], work.resolve() / ".agents" / "skills")

    def test_default_roots_skip_the_data_directory(self) -> None:
        work = self.root / "work"
        roots = default_skill_roots(work)
        self.assertFalse(any(root.as_posix().endswith(".tao/skills") for root in roots))

    def test_later_root_overrides_earlier_and_records_collision(self) -> None:
        user = self.root / "user"
        project = self.root / "project"
        write_skill(user, "calendar", "---\nname: calendar\ndescription: 用户版\n---\n用户正文")
        write_skill(project, "calendar", "---\nname: calendar\ndescription: 项目版\n---\n项目正文")
        catalog = load_skills([user, project])
        self.assertEqual(len(catalog.skills), 1)
        self.assertEqual(catalog.by_name["calendar"].description, "项目版")
        self.assertEqual(catalog.by_name["calendar"].body, "项目正文")
        self.assertEqual(len(catalog.errors), 1)
        self.assertIn("技能名重复", catalog.errors[0])
        self.assertIn("后者覆盖前者", catalog.errors[0])

        reversed_catalog = load_skills([project, user])
        self.assertEqual(reversed_catalog.by_name["calendar"].body, "用户正文")


class BareMarkdownTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_bare_markdown_in_root_without_skill_md_is_discovered(self) -> None:
        write_markdown(
            self.root,
            "bare-skill.md",
            "---\nname: bare-skill\ndescription: 裸文件技能\n---\n裸正文\n",
        )
        catalog = load_skills([self.root])
        self.assertEqual(list(catalog.by_name), ["bare-skill"])
        self.assertEqual(catalog.by_name["bare-skill"].body, "裸正文")
        self.assertEqual(catalog.errors, ())

    def test_bare_markdown_falls_back_to_file_stem(self) -> None:
        write_markdown(
            self.root,
            "stem-skill.md",
            "---\ndescription: 用文件名当技能名\n---\n正文\n",
        )
        catalog = load_skills([self.root])
        self.assertEqual(list(catalog.by_name), ["stem-skill"])

    def test_bare_markdown_without_description_is_skipped(self) -> None:
        write_markdown(self.root, "notes.md", "# 普通文档\n不代表一个技能.\n")
        catalog = load_skills([self.root])
        self.assertEqual(catalog.skills, ())
        self.assertEqual(catalog.errors, ())

    def test_bare_markdown_under_subdirectory_is_not_discovered(self) -> None:
        write_markdown(
            self.root,
            "deep/notes.md",
            "---\ndescription: 子目录裸文件\n---\n子目录正文\n",
        )
        write_skill(
            self.root,
            "deep/nested",
            "---\nname: nested\ndescription: 嵌套技能\n---\n嵌套正文",
        )
        catalog = load_skills([self.root])
        self.assertEqual([item.name for item in catalog.skills], ["nested"])


class GitignoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write_gitignore(self, relative: str, content: str) -> Path:
        return write_markdown(self.root, relative, content)

    def test_ignored_directory_is_skipped(self) -> None:
        self.write_gitignore(".gitignore", "ignored/\n")
        write_skill(self.root, "ignored/secret", "---\nname: secret\ndescription: 隐藏\n---\n隐")
        write_skill(self.root, "kept", "---\nname: kept\ndescription: 保留\n---\n留")
        catalog = load_skills([self.root])
        self.assertEqual([item.name for item in catalog.skills], ["kept"])

    def test_ignored_bare_markdown_is_skipped(self) -> None:
        self.write_gitignore(".gitignore", "secret.md\n")
        write_markdown(
            self.root,
            "secret.md",
            "---\ndescription: 被忽略的裸文件\n---\n秘密\n",
        )
        write_markdown(
            self.root,
            "kept.md",
            "---\ndescription: 保留的裸文件\n---\n公开\n",
        )
        catalog = load_skills([self.root])
        self.assertEqual([item.name for item in catalog.skills], ["kept"])

    def test_negation_reincludes_markdown(self) -> None:
        self.write_gitignore(".gitignore", "*.md\n!keep.md\n")
        write_markdown(self.root, "keep.md", "---\ndescription: 取反保留\n---\n留\n")
        write_markdown(self.root, "drop.md", "---\ndescription: 被忽略\n---\n丢\n")
        catalog = load_skills([self.root])
        self.assertEqual([item.name for item in catalog.skills], ["keep"])

    def test_nested_directory_pattern_is_relative_to_gitignore(self) -> None:
        self.write_gitignore(".gitignore", "nested/\n")
        write_skill(self.root, "nested/alpha", "---\nname: alpha\ndescription: 甲\n---\n甲")
        write_skill(self.root, "beta", "---\nname: beta\ndescription: 乙\n---\n乙")
        catalog = load_skills([self.root])
        self.assertEqual([item.name for item in catalog.skills], ["beta"])

    def test_nested_gitignore_applies_to_its_own_directory(self) -> None:
        self.write_gitignore("nested/.gitignore", "SKILL.md\n")
        write_skill(self.root, "nested/alpha", "---\nname: alpha\ndescription: 甲\n---\n甲")
        write_skill(self.root, "beta", "---\nname: beta\ndescription: 乙\n---\n乙")
        catalog = load_skills([self.root])
        self.assertEqual([item.name for item in catalog.skills], ["beta"])


class FrontmatterFieldsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_extra_fields_are_parsed(self) -> None:
        write_skill(
            self.root,
            "extra",
            "---\n"
            "name: extra\n"
            "description: 额外字段\n"
            "disable-model-invocation: true\n"
            "allowed-tools: read, bash\n"
            "force-skills: true\n"
            "---\n"
            "额外正文\n",
        )
        skill = load_skills([self.root]).by_name["extra"]
        self.assertTrue(skill.disable_model_invocation)
        self.assertEqual(skill.allowed_tools, ("read", "bash"))
        self.assertTrue(skill.force_skills)

    def test_extra_fields_default_to_empty(self) -> None:
        write_skill(self.root, "plain", "---\nname: plain\ndescription: 普通\n---\n正文")
        skill = load_skills([self.root]).by_name["plain"]
        self.assertFalse(skill.disable_model_invocation)
        self.assertEqual(skill.allowed_tools, ())
        self.assertFalse(skill.force_skills)

    def test_allowed_tools_accepts_inline_list(self) -> None:
        write_skill(
            self.root,
            "inline",
            "---\nname: inline\ndescription: 内联列表\nallowed-tools: [read, grep]\n---\n正文",
        )
        skill = load_skills([self.root]).by_name["inline"]
        self.assertEqual(skill.allowed_tools, ("read", "grep"))

    def test_invocation_flags_gate_user_lookup_model_catalog_and_skill_tool(self) -> None:
        for name, flags in {
            "both": 'user-invocable: YES\ndisable-model-invocation: "0"',
            "user-only": "disable-model-invocation: true",
            "model-only": "user-invocable: off",
            "neither": "user-invocable: false\ndisable-model-invocation: 1",
        }.items():
            write_skill(self.root, name, f"---\ndescription: 描述\n{flags}\n---\n{name} 正文")
        catalog = load_skills([self.root])
        self.assertEqual(catalog.errors, ())
        self.assertEqual(list(catalog.user_skills), ["both", "user-only"])
        self.assertEqual(list(catalog.model_skills), ["both", "model-only"])
        section = skills_section(catalog)
        tool = SkillTool(catalog)
        for name in catalog.by_name:
            result = run_skill(tool, self.root, name)
            if name in catalog.model_skills:
                self.assertIn(f"- {name}:", section)
                self.assertFalse(result.is_error)
                self.assertEqual(result_text(result), f"{name} 正文")
            else:
                self.assertNotIn(name, section)
                self.assertTrue(result.is_error)
                self.assertNotIn("正文", result_text(result))
        unknown = result_text(run_skill(tool, self.root, "unknown"))
        self.assertIn("both, model-only", unknown)
        self.assertNotIn("neither", unknown)
        self.assertNotIn("user-only", unknown)

    def test_rich_frontmatter_keeps_metadata_out_of_model_prompt(self) -> None:
        write_skill(
            self.root,
            "audit",
            """---
description: 审查
whenToUse: >
  变更涉及
  数据库时
argument-hint: "[表名]"
license: MIT
compatibility: Requires Python
metadata:
  owner: "owner: internal"
  version: '1.2'
allowed-tools:
  - read
  - "grep"
  - Bash(git diff:*)
user-invocable: yes
---
审查正文
""",
        )
        catalog = load_skills([self.root])
        self.assertEqual(catalog.errors, ())
        skill = catalog.user_skills["audit"]
        self.assertEqual(skill.when_to_use, "变更涉及 数据库时")
        self.assertEqual(skill.argument_hint, "[表名]")
        self.assertEqual(skill.compatibility, "Requires Python")
        self.assertEqual(skill.license, "MIT")
        self.assertEqual(skill.metadata, {"owner": "owner: internal", "version": "1.2"})
        self.assertEqual(skill.allowed_tools, ("read", "grep", "Bash(git diff:*)"))
        self.assertEqual(skill.body, "审查正文")
        prompt = skills_section(catalog)
        self.assertIn("变更涉及 数据库时", prompt)
        self.assertNotIn("internal", prompt)
        self.assertNotIn("审查正文", prompt)

    def test_inline_metadata_and_quoted_tool_patterns(self) -> None:
        write_skill(
            self.root,
            "inline",
            """---
metadata: {owner: "internal, ops", version: 1.0}
allowed-tools: ["Bash(git log:*)", read]
user-invocable: "off" # model only
---
正文
""",
        )
        skill = load_skills([self.root]).by_name["inline"]
        self.assertEqual(skill.metadata, {"owner": "internal, ops", "version": "1.0"})
        self.assertEqual(skill.allowed_tools, ("Bash(git log:*)", "read"))
        self.assertFalse(skill.user_invocable)

    def test_bad_metadata_and_malformed_tool_lists_do_not_hide_other_skills(self) -> None:
        for i, value in enumerate(
            (
                "metadata:\n  team:\n    owner: dev",
                "metadata: {owner: dev",
                'metadata: {owner: "dev}',
                "allowed-tools:\n  - read\n  grep",
            )
        ):
            write_skill(self.root, f"bad-{i}", f"---\n{value}\n---\n正文")
        write_skill(self.root, "ok", "正文")
        catalog = load_skills([self.root])
        self.assertEqual(list(catalog.by_name), ["ok"])
        self.assertEqual(len(catalog.errors), 4)

    def test_user_only_skills_do_not_auto_load(self) -> None:
        write_skill(
            self.root, "private", "---\ndisable-model-invocation: true\nforce-skills: on\n---\n正文"
        )
        catalog = load_skills([self.root])
        self.assertEqual(forced_skills_section(catalog), "")
        self.assertIn("private", catalog.user_skills)

    def test_tool_names_accept_spaces_and_unindented_lists(self) -> None:
        for name, value in (("space", "read grep bash"), ("list", "\n- read\n- grep\n- bash")):
            write_skill(
                self.root, name, f"---\nallowed-tools: {value}\nuser-invocable: off\n---\n正文"
            )
        catalog = load_skills([self.root])
        self.assertEqual(catalog.errors, ())
        self.assertEqual(catalog.user_skills, {})
        for name in ("space", "list"):
            self.assertEqual(catalog.by_name[name].allowed_tools, ("read", "grep", "bash"))

    def test_invalid_invocation_flags_are_diagnosed_and_do_not_enable_skills(self) -> None:
        invalid = (
            "user-invocable: maybe",
            "disable-model-invocation: null",
            "userInvocable: false",
            "disableModelInvocation: true",
            "modelInvocable: false",
            "user-invocable: off\nuser-invocable: on",
        )
        for i, fields in enumerate(invalid):
            write_skill(self.root, f"bad-{i}", f"---\n{fields}\n---\n正文")
        write_skill(self.root, "ok", "---\nuser-invocable: 1\n---\n有效")
        catalog = load_skills([self.root])
        self.assertEqual(list(catalog.by_name), ["ok"])
        self.assertEqual(len(catalog.errors), len(invalid))
        for i, fields in enumerate(invalid):
            self.assertIn(f"bad-{i}", catalog.errors[i])
            self.assertIn(fields.partition(":")[0], catalog.errors[i])


class MultilineValueTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_literal_block_preserves_newlines(self) -> None:
        write_skill(
            self.root,
            "literal",
            "---\nname: literal\ndescription: |\n  第一行\n  第二行\n---\n正文\n",
        )
        skill = load_skills([self.root]).by_name["literal"]
        self.assertEqual(skill.description, "第一行\n第二行")
        self.assertEqual(skill.body, "正文")

    def test_folded_block_joins_lines_with_spaces(self) -> None:
        write_skill(
            self.root,
            "folded",
            "---\nname: folded\ndescription: >\n  第一行\n  第二行\n---\n正文\n",
        )
        skill = load_skills([self.root]).by_name["folded"]
        self.assertEqual(skill.description, "第一行 第二行")

    def test_block_value_does_not_swallow_later_fields(self) -> None:
        content = "\n".join(
            (
                "---",
                "name: multi",
                "description: |",
                "  甲",
                "  乙",
                "allowed-tools: read",
                "force-skills: true",
                "---",
                "正文",
            )
        )
        write_skill(self.root, "multi", content)
        skill = load_skills([self.root]).by_name["multi"]
        self.assertEqual(skill.description, "甲\n乙")
        self.assertEqual(skill.allowed_tools, ("read",))
        self.assertTrue(skill.force_skills)

    def test_indented_line_without_block_indicator_is_error(self) -> None:
        path = write_skill(
            self.root,
            "bad",
            "---\nname: bad\ndescription: 单行\n  续行\n---\n正文\n",
        )
        catalog = load_skills([self.root])
        self.assertEqual(catalog.skills, ())
        self.assertEqual(len(catalog.errors), 1)
        self.assertIn(str(path), catalog.errors[0])
        self.assertIn("缩进", catalog.errors[0])


class SkillNameValidationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_invalid_characters_are_rejected(self) -> None:
        path = write_skill(
            self.root,
            "bad-chars",
            "---\nname: Invalid_Name\ndescription: 非法字符\n---\n正文",
        )
        catalog = load_skills([self.root])
        self.assertEqual(catalog.skills, ())
        self.assertEqual(len(catalog.errors), 1)
        self.assertIn(str(path), catalog.errors[0])
        self.assertIn("小写字母", catalog.errors[0])

    def test_hyphen_position_and_repetition_are_rejected(self) -> None:
        cases = {
            "leading": "-leading",
            "trailing": "trailing-",
            "double": "double--hyphen",
        }
        for directory, name in cases.items():
            write_skill(
                self.root,
                directory,
                f"---\nname: {name}\ndescription: 连字符\n---\n正文",
            )
        catalog = load_skills([self.root])
        self.assertEqual(catalog.skills, ())
        self.assertEqual(len(catalog.errors), 3)

    def test_name_over_length_is_rejected(self) -> None:
        name = "a" * 65
        write_skill(
            self.root,
            "long",
            f"---\nname: {name}\ndescription: 过长\n---\n正文",
        )
        catalog = load_skills([self.root])
        self.assertEqual(catalog.skills, ())
        self.assertEqual(len(catalog.errors), 1)
        self.assertIn("过长", catalog.errors[0])

    def test_valid_name_with_digits_and_hyphens_loads(self) -> None:
        write_skill(
            self.root,
            "valid",
            "---\nname: skill-2-ok\ndescription: 合法\n---\n正文",
        )
        catalog = load_skills([self.root])
        self.assertEqual(list(catalog.by_name), ["skill-2-ok"])
        self.assertEqual(catalog.errors, ())


class ForceSkillsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        write_skill(self.root, "alpha", "---\nname: alpha\ndescription: 甲技能\n---\n甲正文")
        write_skill(self.root, "beta", "---\nname: beta\ndescription: 乙技能\n---\n乙正文")
        self.catalog = load_skills([self.root])

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def sections(self, force_skills: Sequence[str] = ()) -> dict[str, str]:
        return build_default_sections(
            cwd=str(self.root),
            tools=(),
            skills=self.catalog,
            force_skills=force_skills,
        )

    def test_force_skills_parameter_appends_body(self) -> None:
        text = self.sections(("alpha",))["skills"]
        self.assertIn("<skills>", text)
        self.assertIn("<forced_skills>", text)
        self.assertIn("甲正文", text)
        self.assertNotIn("乙正文", text)

    def test_unknown_forced_name_is_ignored(self) -> None:
        plain = self.sections()["skills"]
        forced = self.sections(("missing",))["skills"]
        self.assertEqual(forced, plain)

    def test_force_wins_over_disable_model_invocation(self) -> None:
        write_skill(
            self.root,
            "manual",
            "---\nname: manual\ndescription: 手动\ndisable-model-invocation: true\n---\n手动正文",
        )
        catalog = load_skills([self.root])
        sections = build_default_sections(
            cwd=str(self.root),
            tools=(),
            skills=catalog,
            force_skills=("manual",),
        )
        text = sections["skills"]
        self.assertIn("手动正文", text)
        self.assertNotIn("- manual:", text)

    def test_frontmatter_force_skills_is_loaded_without_parameter(self) -> None:
        write_skill(
            self.root,
            "marked",
            "---\nname: marked\ndescription: 标记\nforce-skills: true\n---\n标记正文",
        )
        catalog = load_skills([self.root])
        sections = build_default_sections(cwd=str(self.root), tools=(), skills=catalog)
        text = sections["skills"]
        self.assertIn("<forced_skills>", text)
        self.assertIn("标记正文", text)

    def test_empty_selection_is_empty_section(self) -> None:
        self.assertEqual(forced_skills_section(None), "")
        empty = SkillCatalog(skills=(), by_name={}, errors=())
        self.assertEqual(forced_skills_section(empty), "")
        self.assertEqual(forced_skills_section(self.catalog, ()), "")


class SkillToolTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        write_skill(self.root, "alpha", "---\nname: alpha\ndescription: 甲技能\n---\n甲正文")
        write_skill(self.root, "beta", "---\nname: beta\ndescription: 乙技能\n---\n乙正文")
        self.catalog = load_skills([self.root])
        self.tool = SkillTool(self.catalog)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_protocol_fields(self) -> None:
        self.assertEqual(self.tool.name, "skill")
        self.assertEqual(self.tool.category, "read")
        self.assertTrue(self.tool.read_only)
        self.assertEqual(self.tool.execution_mode, "parallel")
        self.assertIn("name", self.tool.parameters.required)
        self.assertIsInstance(self.tool.prompt_guidelines, str)
        registry = ToolRegistry()
        registry.add(self.tool)
        self.assertIs(registry.get("skill"), self.tool)

    def test_known_name_returns_body(self) -> None:
        result = run_skill(self.tool, self.root, "alpha")
        self.assertFalse(result.is_error)
        self.assertEqual(result_text(result), "甲正文")

    def test_unknown_name_is_error_and_lists_available(self) -> None:
        result = run_skill(self.tool, self.root, "missing")
        self.assertTrue(result.is_error)
        text = result_text(result)
        self.assertIn("未知技能: missing", text)
        self.assertIn("alpha", text)
        self.assertIn("beta", text)

    def test_empty_name_is_error(self) -> None:
        result = run_skill(self.tool, self.root, "  ")
        self.assertTrue(result.is_error)
        self.assertIn("name", result_text(result))

    def test_empty_catalog_lists_none(self) -> None:
        tool = SkillTool(SkillCatalog(skills=(), by_name={}, errors=()))
        result = run_skill(tool, self.root, "alpha")
        self.assertTrue(result.is_error)
        self.assertIn("(无)", result_text(result))


class PromptSkillsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        write_skill(
            self.root,
            "alpha",
            "---\nname: alpha\ndescription: 第一条技能描述\n---\n甲正文",
        )
        write_skill(self.root, "plain", "# 无 frontmatter\n直接生效.\n")
        self.catalog = load_skills([self.root])

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_empty_catalog_is_empty_section(self) -> None:
        self.assertEqual(skills_section(None), "")
        self.assertEqual(skills_section(SkillCatalog(skills=(), by_name={}, errors=())), "")

    def test_section_lists_names_and_descriptions(self) -> None:
        section = skills_section(self.catalog)
        self.assertIn("<skills>", section)
        self.assertIn("load that skill by name with the skill tool", section)
        self.assertIn("- alpha: 第一条技能描述", section)
        self.assertIn("- plain", section)
        lines = section.splitlines()
        self.assertEqual(lines[0], "<skills>")
        self.assertLess(
            section.index("load that skill by name with the skill tool"),
            section.index("- alpha:"),
        )
        self.assertEqual(lines[-1], "</skills>")

    def test_build_default_sections_renders_skills(self) -> None:
        sections = build_default_sections(
            cwd=str(self.root),
            tools=(),
            skills=self.catalog,
        )
        self.assertEqual(list(sections), list(SECTION_ORDER))
        self.assertIn("- alpha: 第一条技能描述", sections["skills"])

    def test_build_default_sections_without_skills_stays_empty(self) -> None:
        sections = build_default_sections(cwd=str(self.root), tools=())
        self.assertEqual(list(sections), list(SECTION_ORDER))
        self.assertEqual(sections["skills"], "")


if __name__ == "__main__":
    unittest.main()
