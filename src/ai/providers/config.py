"""供应商配置表. 配置来自 models.json: 包内 models.json 是内置表(默认空),
~/.tao/models.json (可用 TAO_MODELS_FILE 指向别的文件) 按 id 覆盖内置表.

兼容 OpenAI chat completions 的端点只在 JSON 里加一项, 不改 Python.
不兼容的协议才需要新适配器, 注册在 registry.py.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal, cast

from ..message import JsonValue, RunIssue

Protocol = Literal["openai", "anthropic"]
API_NAMES: dict[Protocol, str] = {"openai": "openai-completions", "anthropic": "anthropic-messages"}

# 模型自己能收哪些模态. 判断收不收图只问 "image" 在不在里面, 不另设布尔.
InputModality = Literal["text", "image"]

BUILTIN_MODELS_FILE = Path(__file__).with_name("models.json")
MODELS_FILE_ENV = "TAO_MODELS_FILE"
DEFAULT_CONTEXT_WINDOW = 128_000
DEFAULT_MAX_OUTPUT = 16_384
_ERROR_DETAIL_LIMIT = 200

_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PROVIDER_KEYS = frozenset({"baseUrl", "api", "apiKey", "models", "compat", "disabled"})
_MODEL_KEYS = frozenset(
    {
        "id",
        "name",
        "contextWindow",
        "maxTokens",
        "tools",
        "input",
        "cost",
        "thinkingLevelMap",
        "inputLimits",
        "compat",
        "disabled",
        "extraBody",
    }
)
_COST_KEYS = frozenset({"input", "output"})
_INPUT_LIMITS_KEYS = frozenset({"maxRequestBytes", "images"})
_IMAGE_LIMITS_KEYS = frozenset({"resize", "maxPerMessage", "maxPerRequest"})
_RESIZE_KEYS = frozenset({"maxWidth", "maxHeight", "maxBytes", "jpegQuality"})
_THINKING_LEVELS = frozenset({"off", "low", "medium", "high"})
_MODEL_COMPAT_DEFAULTS: dict[tuple[str, str], dict[str, object]] = {
    ("tai-test", "deepseek-v4.1-flash-1017"): {"reasoning_field": "reasoning_content"},
}
_COMPAT_BOOL_KEYS = {
    "developerRole": "developer_role",
    "maxCompletionTokens": "max_completion_tokens",
    "streamUsage": "stream_usage",
    "promptCacheKey": "prompt_cache_key",
}
_COMPAT_STRING_KEYS = {
    "reasoningField": "reasoning_field",
    "reasoningEffortField": "reasoning_effort_field",
    "reasoningDeltaField": "reasoning_delta_field",
}


def _error_detail(body: str) -> str:
    """从错误体取一句话给界面看: JSON 的 error.message 优先, 否则压平成一行。"""
    text = body.strip()
    if not text:
        return ""
    parsed: object = None
    with contextlib.suppress(json.JSONDecodeError):
        parsed = json.loads(text)
    if isinstance(parsed, dict):
        data = cast("dict[str, object]", parsed)
        error = data.get("error")
        message: object = error
        if isinstance(error, dict):
            message = cast("dict[str, object]", error).get("message")
        if isinstance(message, str):
            text = message
        elif isinstance(data.get("message"), str):
            text = cast(str, data.get("message"))
    return " ".join(text.split())[:_ERROR_DETAIL_LIMIT]


def _failure(status: int | None, detail: str = "") -> RunIssue:
    if status is None:
        code, message = "CONFIG", "模型配置有误"
    elif status in (401, 403):
        code, message = "AUTH", "模型服务鉴权失败"
    elif status == 408:
        code, message = "TIMEOUT", "模型请求超时"
    elif status == 429:
        code, message = "RATE_LIMIT", "模型服务限流"
    elif 500 <= status <= 599:
        code, message = "SERVER", "模型服务暂时不可用"
    else:
        code, message = "REQUEST", "模型服务拒绝了请求"
    if detail:
        message = f"{message}: {detail}"
    return RunIssue(phase="failed", code=code, message=message, status=status)


class ProviderError(Exception):
    """供应商层的一切失败. 配置缺失, 连不上, 响应不合形状都归一到这里."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        body: str = "",
        retry_after: float | None = None,
        issue: RunIssue | None = None,
    ) -> None:
        super().__init__(message)
        self.issue: RunIssue = issue if issue is not None else _failure(status, _error_detail(body))
        self.status = status
        self.body = body
        self.retry_after = retry_after


@dataclass(frozen=True, slots=True, kw_only=True)
class Compat:
    """兼容开关. 用于对齐不同 OpenAI 兼容端点的差异."""

    # 用 developer 还是 system 角色发送提示.
    developer_role: bool = False
    # True 用 max_completion_tokens, False 用 max_tokens.
    max_completion_tokens: bool = False
    # 流式请求是否加 stream_options.include_usage.
    stream_usage: bool = True
    # 思考块回放字段. None 表示折叠进助手正文; 字符串表示写进助手消息的该字段.
    reasoning_field: str | None = None
    # 流式思考增量的字段名. None 表示该端点的流里没有思考内容, 不解析.
    reasoning_delta_field: str | None = "reasoning_content"
    # 思考档位写进请求体的字段名. None 表示该端点不支持档位参数.
    reasoning_effort_field: str | None = "reasoning_effort"
    # 打开时把 session_id 作为 OpenAI 的 prompt_cache_key 放进请求体.
    prompt_cache_key: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class ImageResizeOptions:
    """图片进入请求前的缩放目标. 字段缺省时按 pi 文档的保守默认值处理."""

    max_width: int | None = None
    max_height: int | None = None
    # base64 编码后的载荷上限, 不是原始图片字节.
    max_bytes: int | None = None
    jpeg_quality: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ImageInputLimits:
    """模型对图片的张数与缩放声明. 张数只是记录端点硬限制, 当前不改写也不拒绝."""

    resize: ImageResizeOptions | None = None
    max_per_message: int | None = None
    max_per_request: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class InputLimits:
    """模型声明的输入硬限制. 当前只有图片的 resize 被消费."""

    max_request_bytes: int | None = None
    images: ImageInputLimits | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelInfo:
    """模型元数据. 上下文窗口决定压缩阈值, 输入模态决定请求里放不放图片."""

    id: str
    context_window: int
    max_output: int
    # 可选的显示名; None 时界面与日志用 id.
    name: str | None = None
    tools: bool = True
    # 模型自己能收哪些模态. 空元组或不含 "image" 都表示只收文本.
    input: tuple[InputModality, ...] = ("text",)
    input_limits: InputLimits | None = None
    # 每百万 token 的美元价, 用于成本估算.
    price_in: float = 0.0
    price_out: float = 0.0
    # 思考档位到供应商值的映射. None 表示该模型不支持档位; 表里值为 None 表示
    # 这一档不写参数 (例如 off).
    reasoning_efforts: Mapping[str, str | None] | None = None
    compat: Compat = field(default_factory=Compat)
    # 任意请求体字段. 发出前递归合并进 HTTP JSON; None 表示不追加.
    extra_body: Mapping[str, JsonValue] | None = None

    @property
    def supports_image(self) -> bool:
        """是否收图. 适配器与 Web 层只问这一个判断, 不再读布尔字段."""
        return "image" in self.input


@dataclass(frozen=True, slots=True, kw_only=True)
class ProviderConfig:
    """一家供应商. key_env 和 api_key 均为空时不需要鉴权."""

    id: str
    protocol: Protocol
    base_url: str
    key_env: str | None
    models: tuple[ModelInfo, ...]
    api_key: str | None = field(default=None, repr=False)


def user_models_path() -> Path:
    """用户级 models.json 的保存位置; 默认 ~/.tao/models.json, 可用 TAO_MODELS_FILE 覆盖."""
    override = os.environ.get(MODELS_FILE_ENV)
    if override is not None and override.strip():
        return Path(override.strip()).expanduser()
    return Path.home() / ".tao" / "models.json"


def models_file_path() -> Path | None:
    """要读取的用户级 models.json; 默认文件不存在时返回 None."""
    override = os.environ.get(MODELS_FILE_ENV)
    if override is not None and override.strip():
        path = user_models_path()
        if not path.is_file():
            raise ProviderError(f"找不到模型配置文件 {path} (来自 {MODELS_FILE_ENV})")
        return path
    path = user_models_path()
    return path if path.is_file() else None


def builtin_providers() -> dict[str, ProviderConfig]:
    """只读包内 models.json, 不叠加用户级文件."""
    return _read_models_file(BUILTIN_MODELS_FILE, {})


def load_providers(path: Path | None = None) -> dict[str, ProviderConfig]:
    """读内置 models.json, 再叠加用户级 models.json.

    内置表在包内 models.json; 用户文件默认 ~/.tao/models.json, 可用
    TAO_MODELS_FILE 指定. 供应商按 id 覆盖, 模型按 id 覆盖且未写的字段沿用旧值.
    """
    providers = builtin_providers()
    user_path = models_file_path() if path is None else path
    if path is not None and not path.is_file():
        raise ProviderError(f"找不到模型配置文件 {path}")
    if user_path is not None:
        providers = _read_models_file(user_path, providers)
    return providers


def find_provider(
    provider_id: str,
    providers: Mapping[str, ProviderConfig] | None = None,
) -> ProviderConfig:
    catalog = load_providers() if providers is None else providers
    config = catalog.get(provider_id)
    if config is None:
        raise ProviderError(f"没有名为 {provider_id} 的供应商")
    return config


def find_model(config: ProviderConfig, model_id: str) -> ModelInfo:
    for model in config.models:
        if model.id == model_id:
            return model
    raise ProviderError(f"{config.id} 没有模型 {model_id}")


def _read_models_file(
    path: Path,
    base: Mapping[str, ProviderConfig],
) -> dict[str, ProviderConfig]:
    """读一份 models.json, 按 pi 的语义叠加到 base 上."""
    raw = _read_json(path)
    unknown = sorted(set(raw) - {"providers"})
    if unknown:
        raise ProviderError(f"{path}: 未知顶层字段 {', '.join(unknown)} (支持: providers)")
    raw_providers = raw.get("providers", {})
    if not isinstance(raw_providers, dict):
        raise ProviderError(f"{path}: providers 必须是对象")
    providers = cast("dict[str, object]", raw_providers)
    catalog = dict(base)
    for provider_id, raw_provider in providers.items():
        where = f"{path}: providers.{provider_id}"
        parsed = _parse_provider(
            provider_id,
            raw_provider,
            where,
            catalog.get(provider_id),
        )
        if parsed is None:
            catalog.pop(provider_id, None)
        else:
            catalog[provider_id] = parsed
    return catalog


def _read_json(path: Path) -> dict[str, object]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as error:
        raise ProviderError(f"读不了模型配置文件 {path}: {error}") from error
    try:
        raw: object = json.loads(text)
    except json.JSONDecodeError as error:
        raise ProviderError(
            f"{path}: JSON 语法错误, 第 {error.lineno} 行第 {error.colno} 列: {error.msg}"
        ) from error
    if not isinstance(raw, dict):
        raise ProviderError(f"{path}: 顶层必须是对象")
    return cast("dict[str, object]", raw)


def _parse_provider(
    provider_id: str,
    raw: object,
    where: str,
    base: ProviderConfig | None,
) -> ProviderConfig | None:
    if not provider_id.strip():
        raise ProviderError(f"{where}: 供应商 id 不能为空")
    obj = _object(raw, where)
    _check_keys(obj, _PROVIDER_KEYS, where)
    if "disabled" in obj:
        if _bool(obj["disabled"], f"{where}.disabled"):
            return None
        base = None

    base_url = base.base_url if base is not None else None
    if "baseUrl" in obj:
        base_url = _string(obj["baseUrl"], f"{where}.baseUrl")
    protocol = base.protocol if base is not None else None
    if "api" in obj:
        protocol = parse_protocol(obj["api"], f"{where}.api")
    if base_url is None:
        raise ProviderError(f"{where}.baseUrl: 新供应商缺少必填字段")
    if protocol is None:
        raise ProviderError(f"{where}.api: 新供应商缺少必填字段")

    key_env = base.key_env if base is not None else None
    api_key = base.api_key if base is not None else None
    if "apiKey" in obj:
        key_env, api_key = _parse_api_key(obj["apiKey"], f"{where}.apiKey")
    provider_compat = _parse_compat(obj["compat"], f"{where}.compat") if "compat" in obj else {}

    base_models = (
        {model.id: _with_provider_compat(model, provider_compat) for model in base.models}
        if base is not None
        else {}
    )
    ordered = dict(base_models)
    entries: list[object] | None = None
    if "models" in obj:
        raw_models = obj["models"]
        if not isinstance(raw_models, list):
            raise ProviderError(f"{where}.models: 必须是数组")
        entries = cast("list[object]", raw_models)
    if base is None and entries is None:
        raise ProviderError(f"{where}.models: 新供应商缺少必填字段")
    if entries is not None:
        for index, item in enumerate(entries):
            entry_where = f"{where}.models[{index}]"
            entry = _object(item, entry_where)
            raw_id = entry.get("id")
            if not isinstance(raw_id, str) or not raw_id.strip():
                raise ProviderError(f"{entry_where}.id: 必填且必须是非空字符串")
            model_id = raw_id.strip()
            defaults = _MODEL_COMPAT_DEFAULTS.get((provider_id, model_id), {})
            previous = ordered.get(model_id)
            compat = provider_compat if previous else {**defaults, **provider_compat}
            model = _parse_model(entry, entry_where, compat, previous)
            if model is None:
                ordered.pop(model_id, None)
            else:
                ordered[model.id] = model
    if base is None and not ordered:
        raise ProviderError(f"{where}.models: 新供应商至少需要一个模型")

    return ProviderConfig(
        id=provider_id,
        protocol=protocol,
        base_url=base_url,
        key_env=key_env,
        api_key=api_key,
        models=tuple(ordered.values()),
    )


def parse_protocol(value: object, where: str) -> Protocol:
    text = _string(value, where)
    for protocol, api in API_NAMES.items():
        if text in (protocol, api):
            return protocol
    raise ProviderError(f"{where}: 不支持的协议 {text!r} (支持 {', '.join(API_NAMES.values())})")


def _parse_api_key(value: object, where: str) -> tuple[str | None, str | None]:
    """返回 (环境变量名, 直接配置的密钥). 显式 null 清除继承的鉴权."""
    if value is None:
        return None, None
    if not isinstance(value, str):
        raise ProviderError(f"{where}: 必须是字符串或 null")
    text = value.strip()
    if text.startswith("$"):
        name = text[2:-1] if text.startswith("${") and text.endswith("}") else text[1:]
        if not _ENV_NAME.fullmatch(name.strip()):
            raise ProviderError(f"{where}: 环境变量引用应为 $NAME 或 ${{NAME}}")
        return name.strip(), None
    if text.startswith("!"):
        raise ProviderError(f"{where}: 不支持命令引用")
    if not text or not text.isascii() or not text.isprintable() or " " in text:
        raise ProviderError(f"{where}: 密钥必须是非空且不含空白的可打印 ASCII 字符串")
    return None, text


def _parse_compat(value: object, where: str) -> dict[str, object]:
    obj = _object(value, where)
    allowed = frozenset(_COMPAT_BOOL_KEYS) | frozenset(_COMPAT_STRING_KEYS)
    _check_keys(obj, allowed, where)
    parsed: dict[str, object] = {}
    for json_key, field_name in _COMPAT_BOOL_KEYS.items():
        if json_key in obj:
            parsed[field_name] = _bool(obj[json_key], f"{where}.{json_key}")
    for json_key, field_name in _COMPAT_STRING_KEYS.items():
        if json_key in obj:
            raw = obj[json_key]
            value_text = None if raw is None else _string(raw, f"{where}.{json_key}")
            if json_key == "reasoningField" and value_text in {"role", "content", "tool_calls"}:
                raise ProviderError(f"{where}.{json_key}: 不能覆盖助手消息字段 {value_text}")
            parsed[field_name] = value_text
    return parsed


def _compat_fields(compat: Compat) -> dict[str, object]:
    return {
        "developer_role": compat.developer_role,
        "max_completion_tokens": compat.max_completion_tokens,
        "stream_usage": compat.stream_usage,
        "reasoning_field": compat.reasoning_field,
        "reasoning_effort_field": compat.reasoning_effort_field,
        "reasoning_delta_field": compat.reasoning_delta_field,
        "prompt_cache_key": compat.prompt_cache_key,
    }


def _build_compat(fields: Mapping[str, object]) -> Compat:
    return Compat(
        developer_role=cast("bool", fields.get("developer_role", False)),
        max_completion_tokens=cast("bool", fields.get("max_completion_tokens", False)),
        stream_usage=cast("bool", fields.get("stream_usage", True)),
        reasoning_field=cast("str | None", fields.get("reasoning_field")),
        reasoning_effort_field=cast(
            "str | None", fields.get("reasoning_effort_field", "reasoning_effort")
        ),
        reasoning_delta_field=cast(
            "str | None", fields.get("reasoning_delta_field", "reasoning_content")
        ),
        prompt_cache_key=cast("bool", fields.get("prompt_cache_key", False)),
    )


def _with_provider_compat(
    model: ModelInfo,
    provider_compat: Mapping[str, object],
) -> ModelInfo:
    if not provider_compat:
        return model
    fields = _compat_fields(model.compat)
    fields.update(provider_compat)
    return replace(model, compat=_build_compat(fields))


def _parse_model(
    raw: object,
    where: str,
    provider_compat: Mapping[str, object],
    base: ModelInfo | None,
) -> ModelInfo | None:
    obj = _object(raw, where)
    _check_keys(obj, _MODEL_KEYS, where)
    if "id" not in obj:
        raise ProviderError(f"{where}.id: 必填字段")
    model_id = _string(obj["id"], f"{where}.id")
    if "disabled" in obj and _bool(obj["disabled"], f"{where}.disabled"):
        return None

    name = base.name if base is not None else None
    if "name" in obj:
        raw_name = obj["name"]
        name = None if raw_name is None else _string(raw_name, f"{where}.name")
    context_window = (
        _int(obj["contextWindow"], f"{where}.contextWindow")
        if "contextWindow" in obj
        else (base.context_window if base is not None else DEFAULT_CONTEXT_WINDOW)
    )
    max_output = (
        _int(obj["maxTokens"], f"{where}.maxTokens")
        if "maxTokens" in obj
        else (base.max_output if base is not None else DEFAULT_MAX_OUTPUT)
    )
    tools = (
        _bool(obj["tools"], f"{where}.tools")
        if "tools" in obj
        else (base.tools if base is not None else True)
    )
    modalities = (
        _parse_input(obj["input"], f"{where}.input")
        if "input" in obj
        else (base.input if base is not None else ("text",))
    )
    price_in = base.price_in if base is not None else 0.0
    price_out = base.price_out if base is not None else 0.0
    if "cost" in obj:
        cost_where = f"{where}.cost"
        cost = _object(obj["cost"], cost_where)
        _check_keys(cost, _COST_KEYS, cost_where)
        if "input" in cost:
            price_in = _number(cost["input"], f"{cost_where}.input")
        if "output" in cost:
            price_out = _number(cost["output"], f"{cost_where}.output")
    reasoning_efforts = (
        _parse_thinking_levels(obj["thinkingLevelMap"], f"{where}.thinkingLevelMap")
        if "thinkingLevelMap" in obj
        else (base.reasoning_efforts if base is not None else None)
    )
    input_limits = (
        _parse_input_limits(
            obj["inputLimits"],
            f"{where}.inputLimits",
            base.input_limits if base is not None else None,
        )
        if "inputLimits" in obj
        else (base.input_limits if base is not None else None)
    )

    extra_body = (
        None if base is None or base.extra_body is None else _clone_json_object(base.extra_body)
    )
    if "extraBody" in obj:
        extra_body = _parse_extra_body(
            obj["extraBody"],
            f"{where}.extraBody",
            extra_body,
        )

    compat_fields = _compat_fields(base.compat) if base is not None else {}
    compat_fields.update(provider_compat)
    if "compat" in obj:
        compat_fields.update(_parse_compat(obj["compat"], f"{where}.compat"))
    return ModelInfo(
        id=model_id,
        name=name,
        context_window=context_window,
        max_output=max_output,
        tools=tools,
        input=modalities,
        input_limits=input_limits,
        price_in=price_in,
        price_out=price_out,
        reasoning_efforts=reasoning_efforts,
        compat=_build_compat(compat_fields),
        extra_body=extra_body,
    )


def merge_extra_body(
    body: dict[str, Any],
    extra_body: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """把模型 extra_body 递归合并进请求体. 两边都是对象时向下合并, 否则覆盖.

    写入的值都是深拷贝, 因此后续改请求体不会碰到 ModelInfo.extra_body.
    extra_body 为 None 或空对象时原样返回 body.
    """
    if not extra_body:
        return body
    _merge_mapping(body, extra_body)
    return body


def _parse_extra_body(
    value: object,
    where: str,
    base: Mapping[str, JsonValue] | None,
) -> dict[str, JsonValue] | None:
    if value is None:
        return None
    parsed = _json_object(value, where)
    if base is None:
        return parsed
    merged = _clone_json_object(base)
    _merge_json_object(merged, parsed)
    return merged


def _json_object(value: object, where: str) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise ProviderError(f"{where}: 必须是对象或 null, 实际是 {type(value).__name__}")
    parsed: dict[str, JsonValue] = {}
    for key, item in cast("dict[object, object]", value).items():
        if not isinstance(key, str):
            raise ProviderError(f"{where}: 对象的键必须是字符串")
        parsed[key] = _json_value(item, f"{where}.{key}")
    return parsed


def _json_value(value: object, where: str) -> JsonValue:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, list):
        return [
            _json_value(item, f"{where}[{index}]")
            for index, item in enumerate(cast("list[object]", value))
        ]
    if isinstance(value, dict):
        return _json_object(cast("dict[object, object]", value), where)
    raise ProviderError(f"{where}: 必须是 JSON 值, 实际是 {type(value).__name__}")


def _clone_json_object(value: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
    return {key: _clone_json(item) for key, item in value.items()}


def _clone_json(value: JsonValue) -> JsonValue:
    if isinstance(value, dict):
        return {key: _clone_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_clone_json(item) for item in value]
    return value


def _merge_json_object(body: dict[str, JsonValue], extra: Mapping[str, JsonValue]) -> None:
    for key, value in extra.items():
        current = body.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            nested = dict(current)
            _merge_json_object(nested, value)
            body[key] = nested
        else:
            body[key] = _clone_json(value)


def _merge_mapping(body: dict[str, Any], extra: Mapping[str, Any]) -> None:
    for key, value in extra.items():
        current = body.get(key)
        if isinstance(current, dict) and isinstance(value, Mapping):
            nested = dict(cast("dict[str, Any]", current))
            _merge_mapping(nested, cast("Mapping[str, Any]", value))
            body[key] = nested
        else:
            body[key] = _clone_any(value)


def _clone_any(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _clone_any(item) for key, item in cast("dict[object, Any]", value).items()}
    if isinstance(value, list):
        return [_clone_any(item) for item in cast("list[Any]", value)]
    return value


def _parse_input(value: object, where: str) -> tuple[InputModality, ...]:
    if not isinstance(value, list):
        raise ProviderError(f"{where}: 必须是数组")
    modalities: list[InputModality] = []
    for index, item in enumerate(cast("list[object]", value)):
        if item == "text":
            modalities.append("text")
        elif item == "image":
            modalities.append("image")
        else:
            raise ProviderError(f'{where}[{index}]: 只能是 "text" 或 "image"')
    return tuple(modalities)


def _parse_thinking_levels(
    value: object,
    where: str,
) -> Mapping[str, str | None] | None:
    if value is None:
        return None
    obj = _object(value, where)
    if not obj:
        raise ProviderError(f"{where}: 不能是空对象; 不支持思考档位请写 null 或省略")
    unknown = sorted(set(obj) - _THINKING_LEVELS)
    if unknown:
        raise ProviderError(
            f"{where}: 不支持的档位 {', '.join(unknown)} (只支持 off, low, medium, high)"
        )
    levels: dict[str, str | None] = {}
    for level, raw in obj.items():
        if raw is None:
            levels[level] = None
        else:
            levels[level] = _string(raw, f"{where}.{level}")
    return levels


def _parse_input_limits(
    value: object,
    where: str,
    base: InputLimits | None,
) -> InputLimits | None:
    if value is None:
        return None
    obj = _object(value, where)
    _check_keys(obj, _INPUT_LIMITS_KEYS, where)
    max_request = base.max_request_bytes if base is not None else None
    if "maxRequestBytes" in obj:
        max_request = _int(obj["maxRequestBytes"], f"{where}.maxRequestBytes")
    images = base.images if base is not None else None
    if "images" in obj:
        images = _parse_image_limits(
            obj["images"],
            f"{where}.images",
            images,
        )
    return InputLimits(max_request_bytes=max_request, images=images)


def _parse_image_limits(
    value: object,
    where: str,
    base: ImageInputLimits | None,
) -> ImageInputLimits | None:
    if value is None:
        return None
    obj = _object(value, where)
    _check_keys(obj, _IMAGE_LIMITS_KEYS, where)
    resize = base.resize if base is not None else None
    if "resize" in obj:
        resize = _parse_resize(obj["resize"], f"{where}.resize", resize)
    max_per_message = base.max_per_message if base is not None else None
    if "maxPerMessage" in obj:
        max_per_message = _int(obj["maxPerMessage"], f"{where}.maxPerMessage")
    max_per_request = base.max_per_request if base is not None else None
    if "maxPerRequest" in obj:
        max_per_request = _int(obj["maxPerRequest"], f"{where}.maxPerRequest")
    return ImageInputLimits(
        resize=resize,
        max_per_message=max_per_message,
        max_per_request=max_per_request,
    )


def _parse_resize(
    value: object,
    where: str,
    base: ImageResizeOptions | None,
) -> ImageResizeOptions | None:
    if value is None:
        return None
    obj = _object(value, where)
    _check_keys(obj, _RESIZE_KEYS, where)
    max_width = base.max_width if base is not None else None
    if "maxWidth" in obj:
        max_width = _int(obj["maxWidth"], f"{where}.maxWidth")
    max_height = base.max_height if base is not None else None
    if "maxHeight" in obj:
        max_height = _int(obj["maxHeight"], f"{where}.maxHeight")
    max_bytes = base.max_bytes if base is not None else None
    if "maxBytes" in obj:
        max_bytes = _int(obj["maxBytes"], f"{where}.maxBytes")
    jpeg_quality = base.jpeg_quality if base is not None else None
    if "jpegQuality" in obj:
        jpeg_quality = _int(
            obj["jpegQuality"],
            f"{where}.jpegQuality",
            minimum=1,
            maximum=100,
        )
    return ImageResizeOptions(
        max_width=max_width,
        max_height=max_height,
        max_bytes=max_bytes,
        jpeg_quality=jpeg_quality,
    )


def _object(value: object, where: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ProviderError(f"{where}: 必须是对象, 实际是 {type(value).__name__}")
    return cast("dict[str, object]", value)


def _check_keys(
    obj: Mapping[str, object],
    allowed: frozenset[str],
    where: str,
) -> None:
    unknown = sorted(set(obj) - allowed)
    if unknown:
        raise ProviderError(
            f"{where}: 未知字段 {', '.join(unknown)} (支持: {', '.join(sorted(allowed))})"
        )


def _string(value: object, where: str) -> str:
    if not isinstance(value, str):
        raise ProviderError(f"{where}: 必须是字符串")
    text = value.strip()
    if not text:
        raise ProviderError(f"{where}: 不能为空")
    return text


def _bool(value: object, where: str) -> bool:
    if not isinstance(value, bool):
        raise ProviderError(f"{where}: 必须是 true 或 false")
    return value


def _int(
    value: object,
    where: str,
    *,
    minimum: int = 1,
    maximum: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProviderError(f"{where}: 必须是整数")
    if value < minimum or (maximum is not None and value > maximum):
        if maximum is None:
            raise ProviderError(f"{where}: 必须不小于 {minimum}")
        raise ProviderError(f"{where}: 必须在 {minimum} 到 {maximum} 之间")
    return value


def _number(value: object, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProviderError(f"{where}: 必须是数字")
    number = float(value)
    if number < 0:
        raise ProviderError(f"{where}: 不能小于 0")
    return number
