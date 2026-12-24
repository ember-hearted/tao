"""工具类型。声明面与执行面分开。

声明面是模型和系统提示能看到的一切,可以按权限和场景裁剪。
执行面只在本进程里跑,永远只有一份。

Python 用 Protocol 表达“形状”,不用继承。任何对象只要字段和方法对上,
就是工具,不需要写 implements。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol, Self, cast

from .message import ImageContent, JsonValue, TextContent, ToolResultContent, Usage
from .path import PathContext
from .sandbox import ArgvWrapper

# 约束采样配置。{"type": "json_schema", "strict": "prefer"|"require"}
# 或 {"type": "grammar", "variants": {...}}。False 表示关掉。
type ConstrainedSampling = dict[str, JsonValue] | bool


@dataclass(frozen=True, slots=True, kw_only=True)
class JsonSchemaObject:
    """参数描述。只支持 JSON Schema 的 object 形态,够用且不会跑偏。"""

    properties: dict[str, JsonValue]
    required: tuple[str, ...] = ()
    additional_properties: bool = False
    type: Literal["object"] = "object"

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "properties": self.properties,
            "required": list(self.required),
            "additional_properties": self.additional_properties,
            "type": self.type,
        }

    @classmethod
    def from_dict(cls, data: dict[str, JsonValue], lineno: int = 0) -> Self:
        return cls(
            properties=_expect_object(data, "properties", lineno),
            required=_optional_str_tuple(data, "required", lineno),
            additional_properties=_bool_or(data, "additional_properties", False, lineno),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolDeclaration:
    """声明面,纯数据。它才是要序列进请求、存进会话的那个东西。"""

    name: str
    description: str
    parameters: JsonSchemaObject
    constrained_sampling: ConstrainedSampling | None = None

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters.to_dict(),
            "constrained_sampling": self.constrained_sampling,
        }

    @classmethod
    def from_dict(cls, data: dict[str, JsonValue], lineno: int = 0) -> Self:
        raw_sampling = data.get("constrained_sampling")
        sampling: ConstrainedSampling | None
        if raw_sampling is None:
            sampling = None
        elif isinstance(raw_sampling, bool):
            sampling = raw_sampling
        elif isinstance(raw_sampling, dict):
            sampling = cast(dict[str, JsonValue], raw_sampling)
        else:
            raise _decode_error(lineno, "字段 constrained_sampling 形状不对")
        parameters = data.get("parameters")
        if not isinstance(parameters, dict):
            raise _decode_error(lineno, "字段 parameters 应为对象")
        return cls(
            name=_expect_str(data, "name", lineno),
            description=_expect_str(data, "description", lineno),
            parameters=JsonSchemaObject.from_dict(cast(dict[str, JsonValue], parameters), lineno),
            constrained_sampling=sampling,
        )


class AbortHandle(Protocol):
    """中止信号的最小形状,只写工具真正会用到的两个成员。

    真实实现由外壳层提供,这里不依赖 asyncio 或线程的任何具体类型。
    """

    @property
    def aborted(self) -> bool: ...

    def add_listener(self, listener: Callable[[], None]) -> None: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolResult:
    # 给模型看的文本与图片。
    content: list[ToolResultContent]
    is_error: bool = False
    # 给界面与存储用的结构化数据,不发给模型。
    details: JsonValue = None
    # 给程序化调用者用的机器可读结果,对应 output_schema。
    structured_content: JsonValue = None
    usage: Usage | None = None
    # 提前终止:本批工具都结束后就停。
    terminate: bool = False
    # 执行耗时,毫秒。工具自己测;循环若发现为空可补。
    duration_ms: int | None = None


def make_result(
    content: str | list[ToolResultContent],
    *,
    is_error: bool = False,
    details: JsonValue = None,
    images: tuple[ImageContent, ...] = (),
    structured_content: JsonValue = None,
    duration_ms: int | None = None,
    usage: Usage | None = None,
    terminate: bool = False,
) -> ToolResult:
    """把文本与图片拼成 ToolResult, 带上工具实测耗时."""
    blocks: list[ToolResultContent] = (
        [TextContent(text=content)] if isinstance(content, str) else list(content)
    )
    blocks.extend(images)
    return ToolResult(
        content=blocks,
        is_error=is_error,
        details=details,
        structured_content=structured_content,
        usage=usage,
        terminate=terminate,
        duration_ms=duration_ms,
    )


# 工具进度回调。执行中把部分结果推给循环,循环再转成事件。
type ToolUpdate = Callable[[ToolResult], None]

# 工具类别。读永远允许,写与执行由权限策略决定。
type ToolCategory = Literal["read", "write", "exec"]


@dataclass(slots=True)
class ExecutionDeadline:
    """宿主给的执行期限. 可变, 工具可在执行中改写."""

    seconds: float


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolContext:
    # 工具的工作目录。与 path.root 一致; 保留字段以免旧调用方改签名。
    cwd: str
    # 长命令必须监听它。
    signal: AbortHandle
    # 中途进度。产生一行就调一次,会变成 tool_execution_update 事件。
    on_update: ToolUpdate | None = None
    # 会话身份。有值时工具会注入给子进程,例如 bash 的 TAO_SESSION_*。
    session_id: str | None = None
    provider: str | None = None
    model: str | None = None
    # 会话路径上下文。缺省时由 cwd 构造, 工具只从这里解析相对路径。
    path: PathContext | None = None
    # 可选的 argv 包装。沙箱关闭时为 None, 工具按原命令启动。
    wrap_argv: ArgvWrapper | None = None
    # 宿主托管的执行期限。有值时工具按它截止, 而不是自己的默认期限。
    deadline: ExecutionDeadline | None = None

    def workspace_root(self) -> str:
        """本次调用的工作目录. 优先 PathContext, 否则退回 cwd 字段."""
        if self.path is not None:
            return self.path.root
        return self.cwd


class Tool(Protocol):
    """一个工具 = 声明面 + 执行面 + 一条调度提示。"""

    name: str
    label: str
    description: str
    parameters: JsonSchemaObject
    constrained_sampling: ConstrainedSampling | None
    # 只读工具,不写文件不改状态。循环靠它决定同批工具能否并行。
    read_only: bool
    # 权限类别。read 要求 read_only 为真,两者必须一致。
    category: ToolCategory
    # 执行方式。缺省由循环决定。
    execution_mode: Literal["sequential", "parallel"]
    # 成功结果的结构化 schema。省略则不声明。
    output_schema: JsonValue
    # 一行指引,进系统提示的规则段。
    prompt_guidelines: str | None
    # 一行摘要,进 tools 段。
    prompt_snippet: str | None

    def prepare_arguments(self, args: JsonValue) -> dict[str, JsonValue]: ...

    async def execute(
        self,
        tool_call_id: str,
        params: dict[str, JsonValue],
        context: ToolContext,
        on_update: ToolUpdate | None = None,
    ) -> ToolResult: ...


def _decode_error(lineno: int, reason: str) -> ValueError:
    if lineno:
        return ValueError(f"第 {lineno} 行: {reason}")
    return ValueError(reason)


def _expect_str(data: dict[str, JsonValue], key: str, lineno: int) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise _decode_error(lineno, f"字段 {key} 应为字符串")
    return value


def _expect_object(data: dict[str, JsonValue], key: str, lineno: int) -> dict[str, JsonValue]:
    value = data.get(key)
    if not isinstance(value, dict):
        raise _decode_error(lineno, f"字段 {key} 应为对象")
    return cast(dict[str, JsonValue], value)


def _bool_or(data: dict[str, JsonValue], key: str, default: bool, lineno: int) -> bool:
    value = data.get(key)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise _decode_error(lineno, f"字段 {key} 应为布尔值")
    return value


def _optional_str_tuple(data: dict[str, JsonValue], key: str, lineno: int) -> tuple[str, ...]:
    value = data.get(key)
    if value is None:
        return ()
    if not isinstance(value, list):
        raise _decode_error(lineno, f"字段 {key} 应为字符串列表")
    items: list[str] = []
    for item in cast(list[JsonValue], value):
        if not isinstance(item, str):
            raise _decode_error(lineno, f"字段 {key} 的元素应为字符串")
        items.append(item)
    return tuple(items)


__all__ = (
    "AbortHandle",
    "ConstrainedSampling",
    "ExecutionDeadline",
    "JsonSchemaObject",
    "PathContext",
    "Tool",
    "ToolCategory",
    "ToolContext",
    "ToolDeclaration",
    "ToolResult",
    "ToolUpdate",
    "make_result",
)
