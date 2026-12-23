"""协议注册表. 协议名 -> 适配器工厂; 供应商名 -> models.json 里的一项.

循环只调 `create_stream`, 拿回一个 `StreamFn`. 它不知道协议名, 也不知道供应商名怎么拼.
加一家兼容 OpenAI 的供应商: 只改 models.json.
加一种新协议: 写一个适配器, 在 `_FACTORIES` 加一行.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping

from ..stream import RunIssue, StreamFn
from .config import (
    ModelInfo,
    ProviderConfig,
    ProviderError,
    find_model,
    find_provider,
    load_providers,
)
from .openai import DEFAULT_MAX_RETRIES, OpenAIChatStream, PayloadHook, ResponseHook

type AdapterFactory = Callable[
    [ProviderConfig, ModelInfo, str, float, int, PayloadHook | None, ResponseHook | None],
    StreamFn,
]


def _openai_factory(
    config: ProviderConfig,
    model: ModelInfo,
    api_key: str,
    timeout: float,
    max_retries: int,
    on_payload: PayloadHook | None,
    on_response: ResponseHook | None,
) -> StreamFn:
    return OpenAIChatStream(
        config=config,
        model=model,
        api_key=api_key,
        timeout=timeout,
        max_retries=max_retries,
        on_payload=on_payload,
        on_response=on_response,
    )


_FACTORIES: dict[str, AdapterFactory] = {"openai": _openai_factory}


def create_stream(
    *,
    provider: str,
    model: str,
    api_key: str | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float = 60.0,
    max_retries: int = DEFAULT_MAX_RETRIES,
    on_payload: PayloadHook | None = None,
    on_response: ResponseHook | None = None,
) -> StreamFn:
    """按配置组装一个流函数. 缺密钥, 缺模型, 缺协议都在这里报."""
    config = find_provider(provider)
    info = find_model(config, model)
    key = _resolve_api_key(config, api_key, env)
    factory = _FACTORIES.get(config.protocol)
    if factory is None:
        raise ProviderError(f"没有处理协议 {config.protocol} 的适配器")
    return factory(config, info, key, timeout, max_retries, on_payload, on_response)


def _resolve_api_key(
    config: ProviderConfig,
    api_key: str | None,
    env: Mapping[str, str] | None,
) -> str:
    """显式参数优先, 其次使用 models.json 中的密钥或环境变量引用."""
    if api_key is not None and api_key.strip():
        return api_key.strip()
    if config.api_key is not None:
        return config.api_key
    if config.key_env is None:
        return ""
    source: Mapping[str, str] = env if env is not None else os.environ
    key = source.get(config.key_env, "")
    if not key:
        raise ProviderError(
            f"缺少 API 密钥: 设置环境变量 {config.key_env}、在 models.json 配置 apiKey "
            "或显式传入 api_key",
            issue=RunIssue(
                phase="failed", code="CONFIG", message=f"未配置模型密钥 {config.key_env}"
            ),
        )
    return key


def list_providers() -> list[ProviderConfig]:
    """已配置的供应商, 按 id 排序."""
    return [config for _, config in sorted(load_providers().items())]
