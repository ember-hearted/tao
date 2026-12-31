"""事件协议。外面只能通过事件了解运行情况,不许读循环内部状态。

判别字段是 type。界面、日志、测试都订阅同一份事件,
所以界面不需要知道循环长什么样,循环也不需要知道界面长什么样。

一次 run 的固定顺序。
::

    agent_start
      turn_start(1)
        message_start(assistant)
          run_issue x N               等待重试或请求失败
          message_update x N          文字与思考逐个到达
          message_reset               重试前丢弃这条消息已流出的内容
          tool_args_progress x N      可与文字、思考交错
        message_end(assistant)
        tool_execution_start          每个调用一次
          tool_execution_update x N   可选,带部分结果
        tool_execution_end
        message_start(toolResult)     每个结果一次
        message_end(toolResult)
      turn_end                        一轮的助手消息与工具结果成对收尾
      turn_start(2)                   有工具结果或排队消息时才有下一轮
    agent_end

系统提示不产生事件。它是会话里的一条 SystemMessage,改提示只是追加条目,
下一条请求按回放生效;提示本身不是一次对话轮次。
用户消息也不产生事件。它由调用方写入会话后再调 run。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .message import AssistantMessage, JsonValue, Message, ToolResultMessage
from .stream import RunIssue as RunIssue
from .stream import ToolArgsProgress as ToolArgsProgress
from .tool import ToolResult

# 事件类型的规范集合。测试拿它和分派表对账。
EVENT_TYPES: tuple[str, ...] = (
    "agent_start",
    "turn_start",
    "message_start",
    "run_issue",
    "message_update",
    "message_reset",
    "tool_args_progress",
    "message_end",
    "tool_execution_start",
    "tool_execution_update",
    "tool_execution_end",
    "turn_end",
    "agent_end",
)


@dataclass(frozen=True, slots=True, kw_only=True)
class AgentStart:
    """一次 run 开始。此前不会有任何事件。"""

    type: Literal["agent_start"] = "agent_start"


@dataclass(frozen=True, slots=True, kw_only=True)
class TurnStart:
    """一轮开始。turn 从 1 开始计。"""

    turn: int
    type: Literal["turn_start"] = "turn_start"


@dataclass(frozen=True, slots=True, kw_only=True)
class MessageStart:
    """一条消息开始。消息可能来自助手,也可能是工具结果。"""

    message: Message
    type: Literal["message_start"] = "message_start"


@dataclass(frozen=True, slots=True, kw_only=True)
class MessageUpdate:
    """助手消息的增量. message 是当前快照, delta 是这次新增的文字.

    thinking_delta 是这次新增的思考文本; 不是思考增量时为 None. 两种增量可能
    先后到达, 但同一条事件只携带其中一种.
    """

    message: AssistantMessage
    delta: str
    thinking_delta: str | None = None
    type: Literal["message_update"] = "message_update"


@dataclass(frozen=True, slots=True, kw_only=True)
class MessageReset:
    """重试前丢弃这条消息已流出的文字与思考。之后同一消息从头开始。"""

    type: Literal["message_reset"] = "message_reset"


@dataclass(frozen=True, slots=True, kw_only=True)
class MessageEnd:
    """一条消息结束,已经定稿。之后它出现的形态不会再变。"""

    message: Message
    type: Literal["message_end"] = "message_end"
    entry_id: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolExecutionStart:
    tool_call_id: str
    tool_name: str
    args: dict[str, JsonValue]
    type: Literal["tool_execution_start"] = "tool_execution_start"


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolExecutionUpdate:
    """工具的中途进度。带 tool_call_id 与部分结果。"""

    tool_call_id: str
    tool_name: str
    args: dict[str, JsonValue]
    partial_result: ToolResult
    type: Literal["tool_execution_update"] = "tool_execution_update"


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolExecutionEnd:
    """一次工具调用结束。结果只在这里出现一次,不另设工具结果事件。"""

    tool_call_id: str
    tool_name: str
    result: ToolResult
    type: Literal["tool_execution_end"] = "tool_execution_end"


@dataclass(frozen=True, slots=True, kw_only=True)
class TurnEnd:
    """一轮结束. 助手消息与这一轮的全部工具结果一起带走,之后不会再变.

    turn 为 None 表示这次收尾发生在循环之外(失败与中止的兜底消息).
    """

    message: AssistantMessage
    tool_results: list[ToolResultMessage]
    turn: int | None = None
    type: Literal["turn_end"] = "turn_end"


@dataclass(frozen=True, slots=True, kw_only=True)
class AgentEnd:
    """一次 run 结束,带走这次 run 产生的全部消息。"""

    messages: list[Message]
    type: Literal["agent_end"] = "agent_end"


type AgentEvent = (
    AgentStart
    | TurnStart
    | MessageStart
    | RunIssue
    | MessageUpdate
    | MessageReset
    | ToolArgsProgress
    | MessageEnd
    | ToolExecutionStart
    | ToolExecutionUpdate
    | ToolExecutionEnd
    | TurnEnd
    | AgentEnd
)

__all__ = (
    "EVENT_TYPES",
    "AgentEnd",
    "AgentEvent",
    "AgentStart",
    "MessageEnd",
    "MessageReset",
    "MessageStart",
    "MessageUpdate",
    "RunIssue",
    "ToolArgsProgress",
    "ToolExecutionEnd",
    "ToolExecutionStart",
    "ToolExecutionUpdate",
    "TurnEnd",
    "TurnStart",
)
