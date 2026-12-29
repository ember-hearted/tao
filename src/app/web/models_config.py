"""Web 模型配置接口: 读合并后的模型表, 把编辑结果写回用户级 models.json.

只编辑每个模型在界面上给出的几项: id, name, contextWindow, maxTokens, input,
thinkingLevelMap 是否启用、compat.reasoningField 和 extraBody. 供应商可改 api/baseUrl/apiKey,
新增或删除自定义供应商. 未暴露的 compat、cost、inputLimits 等字段保留原值.
密钥只写不回显. 删除内置模型写 {"id": ..., "disabled": true} 标记; 删除
用户新增的模型直接去掉条目.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from ai.message import JsonValue
from ai.providers.config import (
    API_NAMES,
    InputModality,
    Protocol,
    ProviderError,
    builtin_providers,
    load_providers,
    parse_protocol,
    user_models_path,
)

_MODEL_FIELDS = frozenset(
    {
        "id",
        "name",
        "context_window",
        "max_output",
        "input",
        "reasoning",
        "reasoning_field",
        "extra_body",
    }
)
# 只读字段由 catalog 返回; 前端把 catalog 原样回传时忽略它们.
_PROVIDER_FIELDS = frozenset(
    {
        "id",
        "models",
        "api",
        "base_url",
        "api_key",
        "has_api_key",
        "api_key_env",
        "builtin",
    }
)
_DEFAULT_THINKING_LEVELS: dict[str, JsonValue] = {
    "off": None,
    "low": "low",
    "medium": "medium",
    "high": "high",
}


@dataclass(frozen=True, slots=True)
class _ModelEdit:
    id: str
    name: str | None
    context_window: int
    max_output: int
    inputs: tuple[InputModality, ...]
    reasoning: bool
    reasoning_field: str | None
    reasoning_field_given: bool
    extra_body: dict[str, JsonValue] | None
    extra_body_given: bool


@dataclass(frozen=True, slots=True)
class _ProviderEdit:
    id: str
    protocol: Protocol | None
    base_url: str | None
    api_key: str | None
    api_key_given: bool
    models: tuple[_ModelEdit, ...]


@dataclass(frozen=True, slots=True)
class _ParsedPayload:
    providers: dict[str, _ProviderEdit]
    removed_providers: tuple[str, ...]


def catalog() -> dict[str, JsonValue]:
    """合并后的供应商与模型, 只带界面需要且不含密钥的字段."""
    providers = load_providers()
    builtin_ids = set(builtin_providers())
    rows: list[JsonValue] = []
    for provider_id in sorted(providers):
        config = providers[provider_id]
        models: list[JsonValue] = [
            {
                "id": model.id,
                "name": model.name,
                "context_window": model.context_window,
                "max_output": model.max_output,
                "input": list(model.input),
                "reasoning": model.reasoning_efforts is not None,
                "reasoning_field": model.compat.reasoning_field,
                "extra_body": _catalog_extra_body(model.extra_body),
            }
            for model in config.models
        ]
        rows.append(
            {
                "id": config.id,
                "api": API_NAMES[config.protocol],
                "base_url": config.base_url,
                "api_key_env": config.key_env,
                "has_api_key": bool(config.key_env or config.api_key),
                "builtin": provider_id in builtin_ids,
                "models": models,
            }
        )
    return {"providers": rows, "models_file": str(user_models_path())}


def save(
    payload: Mapping[str, JsonValue],
    *,
    current_provider: str,
    current_model: str,
) -> dict[str, JsonValue]:
    """把编辑后的供应商与模型写回用户级 models.json, 成功返回最新合并表."""
    parsed = _parse_payload(payload)
    merged = load_providers()
    builtins = builtin_providers()
    target = user_models_path()
    document = _read_document(target)
    raw_providers = document.get("providers")
    if raw_providers is None:
        provider_entries: dict[str, object] = {}
        document["providers"] = provider_entries
    elif isinstance(raw_providers, dict):
        provider_entries = cast("dict[str, object]", raw_providers)
    else:
        raise ProviderError(f"{target}: providers 必须是对象")

    removed = set(parsed.removed_providers)
    overlap = sorted(removed & set(parsed.providers))
    if overlap:
        raise ProviderError(f"供应商 {overlap[0]} 不能同时出现在 providers 和 removed_providers 中")
    for provider_id in parsed.removed_providers:
        if provider_id not in merged:
            raise ProviderError(f"没有名为 {provider_id} 的供应商")
        if provider_id == current_provider:
            raise ProviderError(
                f"当前正在使用的供应商 {provider_id} 不能删除, 请先在「模型」设置页切换当前模型"
            )
        raw_entry = provider_entries.get(provider_id)
        if raw_entry is not None and not isinstance(raw_entry, dict):
            raise ProviderError(f"{target}: providers.{provider_id} 必须是对象")
    for provider_id in parsed.removed_providers:
        if provider_id in builtins:
            provider_entries[provider_id] = {"disabled": True}
        else:
            provider_entries.pop(provider_id, None)

    for provider_id, edit in parsed.providers.items():
        config = merged.get(provider_id)
        raw_entry = provider_entries.get(provider_id)
        if raw_entry is not None and not isinstance(raw_entry, dict):
            raise ProviderError(f"{target}: providers.{provider_id} 必须是对象")
        if config is None:
            if edit.base_url is None:
                raise ProviderError(
                    f"providers.{provider_id}.base_url: 新建供应商必须填写 Base URL"
                )
            if not edit.models:
                raise ProviderError(f"providers.{provider_id}.models: 新建供应商至少需要一个模型")
            entry: dict[str, object] = {
                "baseUrl": edit.base_url,
                "api": API_NAMES[edit.protocol or "openai"],
            }
            if provider_id in builtins:
                entry["disabled"] = False
            if edit.api_key_given and edit.api_key is not None:
                entry["apiKey"] = edit.api_key
        else:
            entry = dict(cast("dict[str, object]", raw_entry)) if raw_entry is not None else {}
            if edit.protocol is not None and edit.protocol != config.protocol:
                entry["api"] = API_NAMES[edit.protocol]
            if edit.base_url is not None and edit.base_url != config.base_url:
                entry["baseUrl"] = edit.base_url
            if edit.api_key_given:
                entry["apiKey"] = edit.api_key

        where = f"providers.{provider_id}"
        user_models = _user_model_entries(entry, where)
        merged_models = {model.id: model for model in config.models} if config is not None else {}
        builtin_models: set[str] = (
            {model.id for model in builtins[provider_id].models}
            if provider_id in builtins
            else set()
        )
        edit_ids = {model_edit.id for model_edit in edit.models}
        if (
            provider_id == current_provider
            and current_model in merged_models
            and current_model not in edit_ids
        ):
            raise ProviderError(
                "当前正在使用的模型不能删除或改名, 请先在「模型」设置页切换当前模型"
            )

        for model_id in list(merged_models):
            if model_id in edit_ids:
                continue
            if model_id in builtin_models:
                user_models[model_id] = {"id": model_id, "disabled": True}
            else:
                user_models.pop(model_id, None)

        for model_edit in edit.models:
            base = merged_models.get(model_edit.id)
            previous = user_models.get(model_edit.id)
            if previous is not None and previous.get("disabled") is True:
                previous = None
            replay_changed = model_edit.reasoning_field_given and (
                base is None or model_edit.reasoning_field != base.compat.reasoning_field
            )
            extra_changed = model_edit.extra_body_given and (
                base is None or not _same_extra_body(model_edit.extra_body, base.extra_body)
            )
            changed = (
                base is None
                or replay_changed
                or extra_changed
                or model_edit.name != base.name
                or model_edit.context_window != base.context_window
                or model_edit.max_output != base.max_output
                or model_edit.inputs != base.input
                or model_edit.reasoning != (base.reasoning_efforts is not None)
            )
            if not changed and previous is None:
                continue
            entry_for_model: dict[str, object] = (
                dict(previous) if previous is not None else {"id": model_edit.id}
            )
            entry_for_model.pop("disabled", None)
            entry_for_model["id"] = model_edit.id
            entry_for_model["name"] = model_edit.name
            entry_for_model["contextWindow"] = model_edit.context_window
            entry_for_model["maxTokens"] = model_edit.max_output
            entry_for_model["input"] = list(model_edit.inputs)
            if replay_changed:
                compat = _object(entry_for_model.get("compat", {}), f"{where}.models.compat")
                entry_for_model["compat"] = {**compat, "reasoningField": model_edit.reasoning_field}
            if extra_changed:
                entry_for_model["extraBody"] = (
                    None if model_edit.extra_body is None else dict(model_edit.extra_body)
                )
            if not model_edit.reasoning:
                entry_for_model["thinkingLevelMap"] = None
            elif base is None or base.reasoning_efforts is None:
                entry_for_model["thinkingLevelMap"] = dict(_DEFAULT_THINKING_LEVELS)
            user_models[model_edit.id] = entry_for_model

        entry["models"] = list(user_models.values())
        provider_entries[provider_id] = entry

    _write_document(target, document)
    return catalog()


def _parse_payload(payload: Mapping[str, JsonValue]) -> _ParsedPayload:
    raw_providers = payload.get("providers")
    if not isinstance(raw_providers, list):
        raise ProviderError("providers 必须是数组")
    providers: dict[str, _ProviderEdit] = {}
    for provider_index, raw_provider in enumerate(cast("list[object]", raw_providers)):
        where = f"providers[{provider_index}]"
        obj = _object(raw_provider, where)
        _check_keys(obj, _PROVIDER_FIELDS, where)
        raw_id = obj.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise ProviderError(f"{where}.id: 必须是非空字符串")
        provider_id = raw_id.strip()
        if provider_id in providers:
            raise ProviderError(f"{where}.id: 供应商 {provider_id} 重复")
        base_url: str | None = None
        if "base_url" in obj:
            base_url = _non_empty_string(obj["base_url"], f"{where}.base_url")
        api_key: str | None = None
        api_key_given = "api_key" in obj
        if api_key_given:
            raw_key = obj["api_key"]
            if raw_key is None:
                api_key = None
            elif isinstance(raw_key, str):
                api_key = raw_key.strip()
                if not api_key:
                    raise ProviderError(f"{where}.api_key: 不能为空; 不需要密钥请传 null 或省略")
            else:
                raise ProviderError(f"{where}.api_key: 必须是字符串或 null")
        raw_models = obj.get("models")
        if not isinstance(raw_models, list):
            raise ProviderError(f"{where}.models: 必须是数组")
        edits: list[_ModelEdit] = []
        seen: set[str] = set()
        for model_index, raw_model in enumerate(cast("list[object]", raw_models)):
            edit = _parse_model_edit(raw_model, f"{where}.models[{model_index}]")
            if edit.id in seen:
                raise ProviderError(f"{where}.models[{model_index}].id: 模型 {edit.id} 重复")
            seen.add(edit.id)
            edits.append(edit)
        providers[provider_id] = _ProviderEdit(
            id=provider_id,
            protocol=parse_protocol(obj["api"], f"{where}.api") if "api" in obj else None,
            base_url=base_url,
            api_key=api_key,
            api_key_given=api_key_given,
            models=tuple(edits),
        )
    return _ParsedPayload(
        providers=providers,
        removed_providers=_parse_removed_providers(payload),
    )


def _parse_removed_providers(payload: Mapping[str, JsonValue]) -> tuple[str, ...]:
    if "removed_providers" not in payload:
        return ()
    raw = payload["removed_providers"]
    if not isinstance(raw, list):
        raise ProviderError("removed_providers 必须是数组")
    result: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(cast("list[object]", raw)):
        if not isinstance(item, str) or not item.strip():
            raise ProviderError(f"removed_providers[{index}]: 必须是非空字符串")
        provider_id = item.strip()
        if provider_id in seen:
            raise ProviderError(f"removed_providers[{index}]: 供应商 {provider_id} 重复")
        seen.add(provider_id)
        result.append(provider_id)
    return tuple(result)


def _parse_model_edit(raw: object, where: str) -> _ModelEdit:
    obj = _object(raw, where)
    _check_keys(obj, _MODEL_FIELDS, where)
    raw_id = obj.get("id")
    if not isinstance(raw_id, str) or not raw_id.strip():
        raise ProviderError(f"{where}.id: 必须是非空字符串")
    name: str | None = None
    if "name" in obj and obj["name"] is not None:
        raw_name = obj["name"]
        if not isinstance(raw_name, str):
            raise ProviderError(f"{where}.name: 必须是字符串或 null")
        name = raw_name.strip() or None
    raw_inputs = obj.get("input")
    if not isinstance(raw_inputs, list):
        raise ProviderError(f"{where}.input: 必须是数组")
    inputs: list[InputModality] = []
    for index, item in enumerate(cast("list[object]", raw_inputs)):
        if item == "text":
            inputs.append("text")
        elif item == "image":
            inputs.append("image")
        else:
            raise ProviderError(f'{where}.input[{index}]: 只能是 "text" 或 "image"')
    if not inputs:
        raise ProviderError(f"{where}.input: 至少选择一种输入类型")
    reasoning = obj.get("reasoning")
    if not isinstance(reasoning, bool):
        raise ProviderError(f"{where}.reasoning: 必须是 true 或 false")
    replay = obj.get("reasoning_field")
    replay_field = None if replay is None else _non_empty_string(replay, f"{where}.reasoning_field")
    extra_body_given = "extra_body" in obj
    extra_body = _parse_extra_body_edit(obj.get("extra_body"), f"{where}.extra_body")
    return _ModelEdit(
        id=raw_id.strip(),
        name=name,
        context_window=_positive_int(obj.get("context_window"), f"{where}.context_window"),
        max_output=_positive_int(obj.get("max_output"), f"{where}.max_output"),
        inputs=tuple(inputs),
        reasoning=reasoning,
        reasoning_field=replay_field,
        reasoning_field_given="reasoning_field" in obj,
        extra_body=extra_body,
        extra_body_given=extra_body_given,
    )


def _catalog_extra_body(value: Mapping[str, JsonValue] | None) -> JsonValue:
    if value is None:
        return None
    return _clone_json_object(value)


def _same_extra_body(
    left: Mapping[str, JsonValue] | None,
    right: Mapping[str, JsonValue] | None,
) -> bool:
    if left is None or right is None:
        return left is None and right is None
    return dict(left) == dict(right)


def _parse_extra_body_edit(value: object, where: str) -> dict[str, JsonValue] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ProviderError(f"{where}: 必须是对象或 null")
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
        parsed = _parse_extra_body_edit(cast("dict[object, object]", value), where)
        return {} if parsed is None else parsed
    raise ProviderError(f"{where}: 必须是 JSON 值")


def _clone_json_object(value: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
    return {key: _clone_json(item) for key, item in value.items()}


def _clone_json(value: JsonValue) -> JsonValue:
    if isinstance(value, dict):
        return {key: _clone_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_clone_json(item) for item in value]
    return value


def _user_model_entries(
    provider_entry: Mapping[str, object],
    where: str,
) -> dict[str, dict[str, object]]:
    raw_models = provider_entry.get("models")
    if raw_models is None:
        return {}
    if not isinstance(raw_models, list):
        raise ProviderError(f"{where}.models: 必须是数组")
    entries: dict[str, dict[str, object]] = {}
    for index, raw_model in enumerate(cast("list[object]", raw_models)):
        obj = _object(raw_model, f"{where}.models[{index}]")
        raw_id = obj.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise ProviderError(f"{where}.models[{index}].id: 必须是非空字符串")
        entries[raw_id.strip()] = dict(obj)
    return entries


def _read_document(path: Path) -> dict[str, object]:
    if not path.is_file():
        return {"providers": {}}
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as error:
        raise ProviderError(f"读不了模型配置文件 {path}: {error}") from error
    try:
        raw: object = json.loads(text)
    except json.JSONDecodeError as error:
        raise ProviderError(f"{path}: JSON 语法错误: {error.msg}") from error
    if not isinstance(raw, dict):
        raise ProviderError(f"{path}: 顶层必须是对象")
    return cast("dict[str, object]", raw)


def _write_document(target: Path, document: Mapping[str, object]) -> None:
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        handle, name = tempfile.mkstemp(
            prefix=target.name + ".",
            suffix=".tmp",
            dir=target.parent,
        )
    except OSError as error:
        raise ProviderError(f"写不了模型配置文件 {target}: {error}") from error
    temp = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as file:
            json.dump(document, file, ensure_ascii=False, indent=2)
            file.write("\n")
        try:
            load_providers(temp)
        except ProviderError as error:
            raise ProviderError(str(error).replace(str(temp), str(target))) from error
        try:
            os.replace(temp, target)
        except OSError as error:
            raise ProviderError(f"写不了模型配置文件 {target}: {error}") from error
    finally:
        temp.unlink(missing_ok=True)


def _object(value: object, where: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ProviderError(f"{where}: 必须是对象")
    return cast("dict[str, object]", value)


def _check_keys(obj: Mapping[str, object], allowed: frozenset[str], where: str) -> None:
    unknown = sorted(set(obj) - allowed)
    if unknown:
        raise ProviderError(f"{where}: 未知字段 {', '.join(unknown)}")


def _positive_int(value: object, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ProviderError(f"{where}: 必须是正整数")
    return value


def _non_empty_string(value: object, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProviderError(f"{where}: 必须是非空字符串")
    return value.strip()
