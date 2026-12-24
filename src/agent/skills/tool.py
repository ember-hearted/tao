"""skill 工具. 按名字取技能正文.

技能清单在系统提示的 skills 段; 模型看到清单后, 只在任务匹配某条描述时
才用本工具加载完整指令, 避免把全部技能正文一次性塞进提示.
"""

from __future__ import annotations

from typing import Literal, cast

from ai.message import JsonValue, TextContent
from ai.tool import (
    ConstrainedSampling,
    JsonSchemaObject,
    ToolCategory,
    ToolContext,
    ToolResult,
    ToolUpdate,
)

from .catalog import SkillCatalog


def _text_result(text: str, *, is_error: bool = False) -> ToolResult:
    """技能工具只产出文本结果. 不依赖 workspace 包的结果构造器."""
    return ToolResult(content=[TextContent(text=text)], is_error=is_error)


class SkillTool:
    """加载一个已发现技能的正文. 未知名返回错误并列出可用技能."""

    name = "skill"
    label = "skill"
    description = (
        "Load a skill body by name. Call only when a task matches a skill's description; "
        "unknown names list the available skills."
    )
    prompt_snippet: str | None = "Load a skill body by name"
    prompt_guidelines: str | None = (
        "Use skill to load a skill's full instructions before acting on its trigger."
    )
    constrained_sampling: ConstrainedSampling | None = None
    read_only = True
    execution_mode: Literal["sequential", "parallel"] = "parallel"
    category: ToolCategory = "read"
    output_schema: JsonValue = None
    parameters = JsonSchemaObject(
        properties={
            "name": {
                "type": "string",
                "description": "Skill name, see the skills section of the system prompt",
            },
        },
        required=("name",),
    )

    def __init__(self, catalog: SkillCatalog) -> None:
        self.catalog = catalog

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        if not isinstance(args, dict):
            raise ValueError("skill 参数必须是对象")
        return cast("dict[str, JsonValue]", args)

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        del tool_call_id, context, on_update
        raw_name = params.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            return _text_result("name 必须是非空字符串", is_error=True)
        name = raw_name.strip()
        skill = self.catalog.model_skills.get(name)
        if skill is None:
            available = ", ".join(sorted(self.catalog.model_skills)) or "(无)"
            return _text_result(f"未知技能: {name}. 可用技能: {available}", is_error=True)
        return _text_result(skill.body)


__all__ = ("SkillTool",)
