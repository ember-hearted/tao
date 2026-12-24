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

    @classmethod
    def parse(cls, params: dict[str, JsonValue]) -> Question:
        text = params.get("question")
        if not isinstance(text, str) or not text.strip() or params.keys() - {"question", "options"}:
            raise ValueError("ask_user 只接受非空 question 和可选的 options")
        if "options" not in params:
            return cls(text.strip())
        raw = params["options"]
        if not isinstance(raw, list) or len(raw) < 2:
            raise ValueError("options 至少需要两个选项")
        options = tuple(item.strip() for item in raw if isinstance(item, str) and item.strip())
        if len(set(options)) != len(raw):
            raise ValueError("选项必须是非空且不重复的文本")
        return cls(text.strip(), options)


class Interaction(Protocol):
    @property
    def enabled(self) -> bool: ...

    async def ask_user(self, question: Question) -> str | None: ...

    async def confirm(self, name: str, args: dict[str, JsonValue]) -> bool: ...


class AskUserTool:
    name = "ask_user"
    label = "询问用户"
    description = (
        "Ask the user a question. Accepts free text without options, otherwise a single "
        "choice. Do not request permissions or secrets."
    )
    prompt_snippet: str | None = "Ask the user and wait for a text or single-choice answer"
    prompt_guidelines: str | None = (
        "Call ask_user separately only when a key condition is missing. "
        "Do not ask again after the user skips."
    )
    category: ToolCategory = "read"
    read_only = True
    execution_mode: Literal["sequential", "parallel"] = "sequential"
    requires_single_call = True
    constrained_sampling: ConstrainedSampling | None = None
    output_schema: JsonValue = None
    parameters = JsonSchemaObject(
        properties={
            "question": {"type": "string", "minLength": 1},
            "options": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 2,
                "uniqueItems": True,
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
