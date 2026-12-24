"""前台提问工具。回答只作为工具结果, 不授予任何权限。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

from ai.message import JsonValue
from ai.tool import (
    ConstrainedSampling,
    JsonSchemaObject,
    ToolCategory,
    ToolContext,
    ToolResult,
    ToolUpdate,
    make_result,
)


@dataclass(frozen=True, slots=True)
class Question:
    text: str
    options: tuple[str, ...] = ()
    recommended: str | None = None

    @classmethod
    def parse(cls, params: dict[str, JsonValue]) -> Question:
        text = params.get("question")
        allowed = {"question", "options", "recommended"}
        if not isinstance(text, str) or not text.strip() or params.keys() - allowed:
            raise ValueError("ask_user 只接受非空 question、可选的 options 和 recommended")
        if "options" not in params:
            if "recommended" in params:
                raise ValueError("recommended 只能配合 options 使用")
            return cls(text.strip())
        raw = params["options"]
        if not isinstance(raw, list) or not 2 <= len(raw) <= 4:
            raise ValueError("options 需要 2 到 4 个选项")
        options = tuple(item.strip() for item in raw if isinstance(item, str) and item.strip())
        if len(set(options)) != len(raw):
            raise ValueError("选项必须是非空且不重复的文本")
        recommended = params.get("recommended")
        if not isinstance(recommended, str) or recommended.strip() not in options:
            raise ValueError("options 需要用 recommended 标注其中一个选项")
        return cls(text.strip(), options, recommended.strip())


class Interaction(Protocol):
    @property
    def enabled(self) -> bool: ...

    async def ask_user(self, question: Question) -> str | None: ...

    async def confirm(self, name: str, args: dict[str, JsonValue]) -> bool: ...


class AskUserTool:
    name = "ask_user"
    label = "询问用户"
    description = (
        "Ask the user a question. When options help, pass 2 to 4 suggested answers and mark "
        "one with recommended; the user can always type a custom answer instead. Do not "
        "request permissions or secrets."
    )
    prompt_snippet: str | None = (
        "Ask the user and wait for an answer; options are suggestions with one recommended, "
        "and the user can always type a custom answer"
    )
    prompt_guidelines: str | None = (
        "Call ask_user separately only when a key condition is missing. "
        "When options help, pass 2 to 4 likely answers and mark one with recommended; "
        "the user may still reply with custom text. Do not ask again after the user skips."
    )
    category: ToolCategory = "read"
    read_only = True
    execution_mode: Literal["sequential", "parallel"] = "sequential"
    requires_single_call = True
    constrained_sampling: ConstrainedSampling | None = None
    output_schema: JsonValue = None
    parameters = JsonSchemaObject(
        properties={
            "question": {"type": "string", "minLength": 1, "description": "Question for the user"},
            "options": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 2,
                "maxItems": 4,
                "uniqueItems": True,
                "description": "2 to 4 suggested answers; the user can also type a custom answer",
            },
            "recommended": {
                "type": "string",
                "description": "The option you recommend; must match one of options",
            },
        },
        required=("question",),
    )

    def __init__(self, interaction: Interaction) -> None:
        self.interaction = interaction

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]:
        if not isinstance(args, dict):
            raise ValueError("ask_user 参数必须是对象")
        return args

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult:
        question = Question.parse(params)
        answer = await self.interaction.ask_user(question)
        if context.signal.aborted:
            return make_result("操作已中止", is_error=True, details={"code": "TOOL_ABORTED"})
        if answer is None:
            return make_result(
                "The user skipped this question; do not ask it again.",
                details={"status": "skipped"},
            )
        return make_result(
            f"User answer: {answer}",
            details={"status": "answered", "answer": answer},
        )
