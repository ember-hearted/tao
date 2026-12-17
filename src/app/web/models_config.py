"""Web 模型配置接口: 读合并后的模型表, 把编辑结果写回用户级 models.json.

只编辑每个模型在界面上给出的几项: id, name, contextWindow, maxTokens, input,
thinkingLevelMap 是否启用. 供应商的 baseUrl/apiKey/compat 以及模型的 cost、
inputLimits 等未暴露字段保留原值. 删除内置模型写 {"id": ..., "disabled": true}
标记; 删除用户新增的模型直接去掉条目.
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
    InputModality,
    ProviderError,
    builtin_providers,
    load_providers,
    user_models_path,
)

_MODEL_FIELDS = frozenset({"id", "name", "context_window", "max_output", "input", "reasoning"})
_PROVIDER_FIELDS = frozenset({"id", "models"})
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


def catalog() -> dict[str, JsonValue]:
    """合并后的供应商与模型, 只带界面需要且不含密钥的字段."""
    providers = load_providers()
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
            }
            for model in config.models
        ]
        rows.append({"id": config.id, "models": models})
    return {"providers": rows, "models_file": str(user_models_path())}


def save(
    payload: Mapping[str, JsonValue],
    *,
    current_provider: str,
    current_model: str,
) -> dict[str, JsonValue]:
    """把编辑后的模型列表写回用户级 models.json, 成功返回最新合并表."""
    submitted = _parse_payload(payload)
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

    for provider_id, edits in submitted.items():
        config = merged.get(provider_id)
        if config is None:
            raise ProviderError(f"没有名为 {provider_id} 的供应商")
        raw_entry = provider_entries.get(provider_id)
        if raw_entry is not None and not isinstance(raw_entry, dict):
            raise ProviderError(f"{target}: providers.{provider_id} 必须是对象")
        entry = dict(cast("dict[str, object]", raw_entry)) if isinstance(raw_entry, dict) else {}
        where = f"providers.{provider_id}"
        user_models = _user_model_entries(entry, where)
        merged_models = {model.id: model for model in config.models}
        builtin_models: set[str] = (
            {model.id for model in builtins[provider_id].models}
            if provider_id in builtins
            else set()
        )
        edit_ids = {edit.id for edit in edits}
        if (
            provider_id == current_provider
            and current_model in merged_models
            and current_model not in edit_ids
        ):
            raise ProviderError("当前正在使用的模型不能删除或改名, 请先在运行设置里切换模型")

        for model_id in list(merged_models):
            if model_id in edit_ids:
                continue
            if model_id in builtin_models:
                user_models[model_id] = {"id": model_id, "disabled": True}
            else:
                user_models.pop(model_id, None)

        for edit in edits:
            base = merged_models.get(edit.id)
            previous = user_models.get(edit.id)
            if previous is not None and previous.get("disabled") is True:
                previous = None
            changed = base is None or (
                edit.name != base.name
                or edit.context_window != base.context_window
                or edit.max_output != base.max_output
                or edit.inputs != base.input
                or edit.reasoning != (base.reasoning_efforts is not None)
            )
            if not changed and previous is None:
                continue
            entry_for_model: dict[str, object] = (
                dict(previous) if previous is not None else {"id": edit.id}
            )
            entry_for_model.pop("disabled", None)
            entry_for_model["id"] = edit.id
            entry_for_model["name"] = edit.name
            entry_for_model["contextWindow"] = edit.context_window
            entry_for_model["maxTokens"] = edit.max_output
            entry_for_model["input"] = list(edit.inputs)
            if not edit.reasoning:
                entry_for_model["thinkingLevelMap"] = None
            elif base is None or base.reasoning_efforts is None:
                entry_for_model["thinkingLevelMap"] = dict(_DEFAULT_THINKING_LEVELS)
            user_models[edit.id] = entry_for_model

        entry["models"] = list(user_models.values())
        provider_entries[provider_id] = entry

    _write_document(target, document)
    return catalog()


def _parse_payload(payload: Mapping[str, JsonValue]) -> dict[str, list[_ModelEdit]]:
    raw_providers = payload.get("providers")
    if not isinstance(raw_providers, list):
        raise ProviderError("providers 必须是数组")
    result: dict[str, list[_ModelEdit]] = {}
    for provider_index, raw_provider in enumerate(cast("list[object]", raw_providers)):
        where = f"providers[{provider_index}]"
        obj = _object(raw_provider, where)
        _check_keys(obj, _PROVIDER_FIELDS, where)
        raw_id = obj.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise ProviderError(f"{where}.id: 必须是非空字符串")
        provider_id = raw_id.strip()
        if provider_id in result:
            raise ProviderError(f"{where}.id: 供应商 {provider_id} 重复")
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
        result[provider_id] = edits
    return result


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
    return _ModelEdit(
        id=raw_id.strip(),
        name=name,
        context_window=_positive_int(obj.get("context_window"), f"{where}.context_window"),
        max_output=_positive_int(obj.get("max_output"), f"{where}.max_output"),
        inputs=tuple(inputs),
        reasoning=reasoning,
    )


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
