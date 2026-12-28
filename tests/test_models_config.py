"""models.json 配置自检.

覆盖内置表、用户级覆盖、按 id 合并、字段映射、环境变量密钥引用与错误定位。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import cast
from unittest import mock

import pytest

from ai.providers import config as provider_config
from ai.providers.config import (
    BUILTIN_MODELS_FILE,
    MODELS_FILE_ENV,
    ModelInfo,
    ProviderError,
    find_model,
    find_provider,
    load_providers,
    merge_extra_body,
)
from ai.providers.registry import create_stream, list_providers
from app.main import DEFAULT_MODEL, DEFAULT_PROVIDER, main, resolve_model_selection
from app.web import ServeOptions


def _write_models(path: Path, providers: dict[str, object]) -> Path:
    path.write_text(
        json.dumps({"providers": providers}, ensure_ascii=False),
        encoding="utf-8",
    )
    return path


def _minimal_provider(**overrides: object) -> dict[str, object]:
    provider: dict[str, object] = {
        "baseUrl": "https://api.example.com/v1",
        "api": "openai-completions",
        "apiKey": "$EXAMPLE_API_KEY",
        "models": [{"id": "example-1"}],
    }
    provider.update(overrides)
    return provider


def test_builtin_models_file_keeps_current_catalog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty = tmp_path / "models.json"
    empty.write_text('{"providers": {}}', encoding="utf-8")
    monkeypatch.setenv(MODELS_FILE_ENV, str(empty))

    providers = load_providers()

    assert BUILTIN_MODELS_FILE.is_file()
    assert sorted(providers) == ["deepseek", "moonshot", "ollama", "tai-test"]
    tai = providers["tai-test"]
    assert tai.protocol == "openai"
    assert tai.base_url == "https://tai.it.taikang.com/v1"
    assert tai.key_env == "TAI_TEST_API_KEY"
    model = find_model(tai, "deepseek-v4.1-flash-1017")
    assert model.context_window == 1_000_000
    assert model.max_output == 393_216
    assert model.input == ("text", "image")
    assert model.reasoning_efforts == {
        "off": None,
        "low": "low",
        "medium": "medium",
        "high": "high",
    }
    limits = model.input_limits
    assert limits is not None
    images = limits.images
    assert images is not None
    resize = images.resize
    assert resize is not None
    assert (resize.max_width, resize.max_height, resize.max_bytes, resize.jpeg_quality) == (
        2000,
        2000,
        4_500_000,
        80,
    )
    assert (images.max_per_message, images.max_per_request) == (4, 100)
    assert limits.max_request_bytes == 32 * 1024 * 1024
    assert providers["ollama"].key_env is None
    assert find_model(providers["deepseek"], "deepseek-chat").price_in == 0.28


def test_user_file_adds_provider_with_mapped_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _write_models(
        tmp_path / "models.json",
        {
            "mycompat": {
                "baseUrl": "https://api.example.com/v1",
                "api": "openai-completions",
                "apiKey": "${MYCOMPAT_API_KEY}",
                "models": [
                    {
                        "id": "m1",
                        "contextWindow": 32_000,
                        "maxTokens": 4_096,
                        "tools": False,
                        "input": ["text", "image"],
                        "cost": {"input": 0.5, "output": 1.5},
                        "thinkingLevelMap": {"off": None, "low": "low"},
                        "compat": {
                            "developerRole": True,
                            "maxCompletionTokens": True,
                            "streamUsage": False,
                            "reasoningField": "reasoning_content",
                            "reasoningEffortField": "effort",
                            "reasoningDeltaField": "delta",
                            "promptCacheKey": True,
                        },
                        "inputLimits": {
                            "maxRequestBytes": 1024,
                            "images": {
                                "resize": {
                                    "maxWidth": 800,
                                    "maxHeight": 600,
                                    "maxBytes": 500,
                                    "jpegQuality": 70,
                                },
                                "maxPerMessage": 2,
                                "maxPerRequest": 3,
                            },
                        },
                    }
                ],
            }
        },
    )
    monkeypatch.setenv(MODELS_FILE_ENV, str(path))

    config = find_provider("mycompat")
    assert config.id == "mycompat"
    assert config.protocol == "openai"
    assert config.base_url == "https://api.example.com/v1"
    assert config.key_env == "MYCOMPAT_API_KEY"
    model = find_model(config, "m1")
    assert model.context_window == 32_000
    assert model.max_output == 4_096
    assert model.tools is False
    assert model.input == ("text", "image")
    assert (model.price_in, model.price_out) == (0.5, 1.5)
    assert model.reasoning_efforts == {"off": None, "low": "low"}
    assert model.compat.developer_role is True
    assert model.compat.max_completion_tokens is True
    assert model.compat.stream_usage is False
    assert model.compat.reasoning_field == "reasoning_content"
    assert model.compat.reasoning_effort_field == "effort"
    assert model.compat.reasoning_delta_field == "delta"
    assert model.compat.prompt_cache_key is True
    limits = model.input_limits
    assert limits is not None
    assert limits.max_request_bytes == 1024
    images = limits.images
    assert images is not None
    assert (images.max_per_message, images.max_per_request) == (2, 3)
    resize = images.resize
    assert resize is not None
    assert (resize.max_width, resize.max_height, resize.max_bytes, resize.jpeg_quality) == (
        800,
        600,
        500,
        70,
    )


def test_new_model_uses_pi_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _write_models(
        tmp_path / "models.json",
        {"mycompat": _minimal_provider(models=[{"id": "just-an-id"}])},
    )
    monkeypatch.setenv(MODELS_FILE_ENV, str(path))

    model = find_model(find_provider("mycompat"), "just-an-id")

    assert model.context_window == 128_000
    assert model.max_output == 16_384
    assert model.tools is True
    assert model.input == ("text",)
    assert model.input_limits is None
    assert model.reasoning_efforts is None
    assert (model.price_in, model.price_out) == (0.0, 0.0)
    assert model.compat.developer_role is False
    assert model.compat.reasoning_delta_field == "reasoning_content"


def test_provider_and_model_entries_merge_by_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _write_models(
        tmp_path / "models.json",
        {
            "tai-test": {
                "baseUrl": "https://proxy.example/v1",
                "compat": {"developerRole": True, "streamUsage": False},
                "models": [
                    {
                        "id": "deepseek-v4.1-flash-1017",
                        "contextWindow": 500_000,
                        "compat": {"developerRole": False},
                    },
                    {"id": "new-model", "maxTokens": 2_048},
                ],
            }
        },
    )
    monkeypatch.setenv(MODELS_FILE_ENV, str(path))

    tai = find_provider("tai-test")
    assert tai.base_url == "https://proxy.example/v1"
    assert tai.key_env == "TAI_TEST_API_KEY"
    assert tai.protocol == "openai"
    assert len(tai.models) == 4

    old = find_model(tai, "deepseek-v4.1-flash-1017")
    assert old.context_window == 500_000
    assert old.max_output == 393_216
    assert old.input == ("text", "image")
    assert old.reasoning_efforts == {
        "off": None,
        "low": "low",
        "medium": "medium",
        "high": "high",
    }
    assert old.input_limits is not None
    assert old.compat.developer_role is False
    assert old.compat.stream_usage is False
    assert old.compat.reasoning_delta_field == "reasoning_content"

    new = find_model(tai, "new-model")
    assert new.context_window == 128_000
    assert new.max_output == 2_048
    assert new.input == ("text",)
    assert new.compat.developer_role is True
    assert new.compat.stream_usage is False

    others = load_providers()
    assert others["deepseek"].base_url == "https://api.deepseek.com/v1"
    assert load_providers(path)["tai-test"].base_url == "https://proxy.example/v1"


def test_partial_input_limits_override_keeps_nested_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _write_models(
        tmp_path / "models.json",
        {
            "tai-test": {
                "models": [
                    {
                        "id": "deepseek-v4.1-flash-1017",
                        "inputLimits": {"images": {"resize": {"jpegQuality": 70}}},
                    }
                ]
            }
        },
    )
    monkeypatch.setenv(MODELS_FILE_ENV, str(path))

    model = find_model(find_provider("tai-test"), "deepseek-v4.1-flash-1017")

    limits = model.input_limits
    assert limits is not None
    assert limits.max_request_bytes == 32 * 1024 * 1024
    images = limits.images
    assert images is not None
    assert (images.max_per_message, images.max_per_request) == (4, 100)
    resize = images.resize
    assert resize is not None
    assert (resize.max_width, resize.max_height, resize.max_bytes) == (
        2000,
        2000,
        4_500_000,
    )
    assert resize.jpeg_quality == 70


def test_null_clears_existing_key_and_thinking_map(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _write_models(
        tmp_path / "models.json",
        {
            "deepseek": {"apiKey": None},
            "tai-test": {
                "models": [
                    {
                        "id": "deepseek-v4.1-flash-1017",
                        "thinkingLevelMap": None,
                        "inputLimits": None,
                    }
                ]
            },
        },
    )
    monkeypatch.setenv(MODELS_FILE_ENV, str(path))

    providers = load_providers()

    assert providers["deepseek"].key_env is None
    model = find_model(providers["tai-test"], "deepseek-v4.1-flash-1017")
    assert model.reasoning_efforts is None
    assert model.input_limits is None


def test_api_key_accepts_environment_references_literals_and_null(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _write_models(
        tmp_path / "models.json",
        {
            "a": _minimal_provider(apiKey="$ONE"),
            "b": _minimal_provider(apiKey="${TWO}"),
            "c": _minimal_provider(apiKey=None),
            "tai-test": {"apiKey": "inline-test-value"},
        },
    )
    monkeypatch.setenv(MODELS_FILE_ENV, str(path))

    providers = load_providers()

    assert providers["a"].key_env == "ONE"
    assert providers["b"].key_env == "TWO"
    assert providers["c"].key_env is None

    assert providers["tai-test"].key_env is None
    assert "inline-test-value" not in repr(providers)

    for bad in ("", "   ", "bad\nkey", "$", "${}", "!command", "$BAD-NAME", 123):
        path = _write_models(
            tmp_path / "bad.json",
            {"bad": _minimal_provider(apiKey=bad)},
        )
        monkeypatch.setenv(MODELS_FILE_ENV, str(path))
        with pytest.raises(ProviderError) as caught:
            load_providers()
        message = str(caught.value)
        assert "apiKey" in message
        assert str(path) in message


def test_invalid_json_and_shapes_report_file_and_field(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bad_json = tmp_path / "bad-json.json"
    bad_json.write_text('{"providers": {', encoding="utf-8")
    monkeypatch.setenv(MODELS_FILE_ENV, str(bad_json))
    with pytest.raises(ProviderError, match="JSON 语法错误") as caught:
        load_providers()
    assert str(bad_json) in str(caught.value)

    cases: list[tuple[dict[str, object], str]] = [
        ({"bad": {"baseUrl": 1, "api": "openai-completions", "models": [{"id": "m"}]}}, "baseUrl"),
        ({"bad": _minimal_provider(api="unknown-api")}, "不支持的协议"),
        ({"bad": _minimal_provider(unknownField=1)}, "未知字段"),
        (
            {"bad": _minimal_provider(models=[{"id": "m", "contextWindow": "32000"}])},
            "contextWindow",
        ),
        (
            {"bad": _minimal_provider(models=[{"id": "m", "thinkingLevelMap": {"max": "x"}}])},
            "thinkingLevelMap",
        ),
        (
            {"bad": _minimal_provider(models=[{"id": "m", "input": ["video"]}])},
            "input[0]",
        ),
        (
            {
                "bad": _minimal_provider(
                    models=[{"id": "m", "inputLimits": {"images": {"resize": {"jpegQuality": 0}}}}]
                )
            },
            "jpegQuality",
        ),
        ({"bad": {"baseUrl": "https://x", "api": "openai-completions"}}, "models"),
        ({"bad": _minimal_provider(models=[])}, "至少需要一个模型"),
    ]
    for providers, expected in cases:
        path = _write_models(tmp_path / "bad-shape.json", providers)
        monkeypatch.setenv(MODELS_FILE_ENV, str(path))
        with pytest.raises(ProviderError) as caught:
            load_providers()
        message = str(caught.value)
        assert expected in message
        assert str(path) in message


def test_missing_env_file_errors_but_default_file_is_optional(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing = tmp_path / "missing.json"
    monkeypatch.setenv(MODELS_FILE_ENV, str(missing))
    with pytest.raises(ProviderError, match=MODELS_FILE_ENV):
        load_providers()

    monkeypatch.delenv(MODELS_FILE_ENV, raising=False)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    assert "tai-test" in load_providers()

    user_dir = tmp_path / ".tao"
    user_dir.mkdir()
    _write_models(
        user_dir / "models.json",
        {"local": _minimal_provider(models=[{"id": "local-1"}])},
    )
    providers = load_providers()
    assert find_provider("local", providers).id == "local"
    assert "tai-test" in providers


def test_registry_loads_user_file_live_and_resolves_env_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _write_models(
        tmp_path / "models.json",
        {"mycompat": _minimal_provider(apiKey="$MYCOMPAT_API_KEY")},
    )
    monkeypatch.setenv(MODELS_FILE_ENV, str(path))

    stream = create_stream(provider="mycompat", model="example-1", env={"MYCOMPAT_API_KEY": "k"})
    assert callable(stream)
    assert "mycompat" in [config.id for config in list_providers()]
    with pytest.raises(ProviderError, match="MYCOMPAT_API_KEY"):
        create_stream(provider="mycompat", model="example-1", env={})

    _write_models(
        path,
        {
            "mycompat": _minimal_provider(
                apiKey="$MYCOMPAT_API_KEY", models=[{"id": "example-1"}, {"id": "example-2"}]
            )
        },
    )
    assert callable(
        create_stream(
            provider="mycompat",
            model="example-2",
            env={"MYCOMPAT_API_KEY": "k"},
        )
    )


def test_builtin_json_is_valid_without_user_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(MODELS_FILE_ENV, raising=False)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    providers = load_providers()
    for config in providers.values():
        assert config.models
        for model in config.models:
            assert isinstance(model, ModelInfo)


def test_model_name_and_disabled_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _write_models(
        tmp_path / "models.json",
        {
            "tai-test": {
                "models": [
                    {"id": "glm-5.3-flash", "disabled": True},
                    {"id": "named-model", "name": "显示名"},
                ]
            }
        },
    )
    monkeypatch.setenv(MODELS_FILE_ENV, str(path))

    providers = load_providers()
    tai = providers["tai-test"]

    assert [model.id for model in tai.models] == [
        "deepseek-v4.1-flash-1017",
        "kimi-k3.1-highspeed",
        "named-model",
    ]
    named = find_model(tai, "named-model")
    assert named.name == "显示名"
    assert find_model(tai, "deepseek-v4.1-flash-1017").name is None


def test_disabled_must_be_bool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _write_models(
        tmp_path / "models.json",
        {"tai-test": {"models": [{"id": "glm-5.3-flash", "disabled": "yes"}]}},
    )
    monkeypatch.setenv(MODELS_FILE_ENV, str(path))

    with pytest.raises(ProviderError, match="disabled"):
        load_providers()


def test_default_selection_falls_back_when_model_is_renamed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    builtin = _write_models(
        tmp_path / "builtin.json",
        {
            "tai-test": _minimal_provider(
                models=[
                    {"id": "renamed-model", "contextWindow": 1000, "maxTokens": 100},
                    {"id": "second-model", "contextWindow": 1000, "maxTokens": 100},
                ]
            )
        },
    )
    monkeypatch.setattr(provider_config, "BUILTIN_MODELS_FILE", builtin)

    provider, model = resolve_model_selection(None, None)

    assert (provider, model) == ("tai-test", "renamed-model")
    assert (provider, model) != (DEFAULT_PROVIDER, DEFAULT_MODEL)


def test_default_selection_falls_back_when_provider_is_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    builtin = _write_models(
        tmp_path / "builtin.json",
        {
            "other": _minimal_provider(
                models=[{"id": "other-model", "contextWindow": 1000, "maxTokens": 100}]
            )
        },
    )
    monkeypatch.setattr(provider_config, "BUILTIN_MODELS_FILE", builtin)

    assert resolve_model_selection(None, None) == ("other", "other-model")
    assert resolve_model_selection(None, "other-model") == ("other", "other-model")


def test_selection_keeps_explicit_pair_and_completes_half_pair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    builtin = _write_models(
        tmp_path / "builtin.json",
        {
            "tai-test": _minimal_provider(
                models=[{"id": "first-model", "contextWindow": 1000, "maxTokens": 100}]
            )
        },
    )
    monkeypatch.setattr(provider_config, "BUILTIN_MODELS_FILE", builtin)

    assert resolve_model_selection("custom", "custom-model") == ("custom", "custom-model")
    assert resolve_model_selection("tai-test", None) == ("tai-test", "first-model")
    with pytest.raises(ProviderError, match="没有名为 nope 的供应商"):
        resolve_model_selection("nope", None)


def test_startup_with_no_available_models_returns_two_for_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    builtin = _write_models(tmp_path / "builtin.json", {})
    monkeypatch.setattr(provider_config, "BUILTIN_MODELS_FILE", builtin)

    code = main(["print", "你好"])

    assert code == 2
    assert "models.json 里没有可用的模型" in capsys.readouterr().err


def test_serve_without_models_starts_with_empty_selection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    builtin = _write_models(tmp_path / "builtin.json", {})
    monkeypatch.setattr(provider_config, "BUILTIN_MODELS_FILE", builtin)
    captured: list[ServeOptions] = []

    def fake_serve(options: ServeOptions) -> int:
        captured.append(options)
        return 0

    with mock.patch("app.main.run_web", fake_serve):
        code = main(["serve"])

    assert code == 0
    assert (captured[0].provider, captured[0].model) == ("", "")


def test_tai_replay_default_is_scoped_to_the_existing_model_and_respects_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model_id = "deepseek-v4.1-flash-1017"
    path = tmp_path / "models.json"
    models = [{"id": model_id}]
    _write_models(
        path,
        {"tai-test": {"models": models}, "other": _minimal_provider(models=models)},
    )
    providers = load_providers(path)
    tai = providers["tai-test"]
    assert find_model(tai, model_id).compat.reasoning_field == "reasoning_content"
    assert find_model(providers["other"], model_id).compat.reasoning_field is None

    for field in ("reasoning", None):
        tai_entry = {"models": models, "compat": {"reasoningField": field}}
        _write_models(path, {"tai-test": tai_entry})
        assert (
            find_model(load_providers(path)["tai-test"], model_id).compat.reasoning_field == field
        )


def test_extra_body_parses_json_values_and_rejects_non_objects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    extra = {
        "enable_thinking": True,
        "seed": 7,
        "top_p": 0.9,
        "service_tier": "flex",
        "note": None,
        "tags": ["a", 1, False, None],
        "chat_template_kwargs": {"enable_thinking": True, "nested": {"k": "v"}},
    }
    path = _write_models(
        tmp_path / "models.json",
        {"mycompat": _minimal_provider(models=[{"id": "example-1", "extraBody": extra}])},
    )
    monkeypatch.setenv(MODELS_FILE_ENV, str(path))

    model = find_model(find_provider("mycompat"), "example-1")
    assert model.extra_body == extra
    assert model.extra_body is not extra
    nested = extra["chat_template_kwargs"]
    assert isinstance(nested, dict)
    nested["enable_thinking"] = False
    reloaded = find_model(find_provider("mycompat"), "example-1")
    assert reloaded.extra_body is not None
    assert reloaded.extra_body["chat_template_kwargs"] == {
        "enable_thinking": True,
        "nested": {"k": "v"},
    }

    bad_values: list[object] = [[], "x", 1, True]
    for bad in bad_values:
        path = _write_models(
            tmp_path / "bad-extra.json",
            {"bad": _minimal_provider(models=[{"id": "m", "extraBody": bad}])},
        )
        monkeypatch.setenv(MODELS_FILE_ENV, str(path))
        with pytest.raises(ProviderError) as caught:
            load_providers()
        message = str(caught.value)
        assert "extraBody" in message
        assert str(path) in message


def test_user_override_extra_body_inherits_clears_and_deep_merges(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    builtin = tmp_path / "builtin.json"
    builtin.write_text(
        json.dumps(
            {
                "providers": {
                    "mycompat": _minimal_provider(
                        models=[
                            {
                                "id": "example-1",
                                "extraBody": {
                                    "seed": 1,
                                    "chat_template_kwargs": {
                                        "enable_thinking": True,
                                        "keep": "base",
                                    },
                                },
                            }
                        ]
                    )
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(provider_config, "BUILTIN_MODELS_FILE", builtin)

    omitted = _write_models(
        tmp_path / "omit.json",
        {"mycompat": {"models": [{"id": "example-1", "name": "kept"}]}},
    )
    inherited = find_model(load_providers(omitted)["mycompat"], "example-1")
    assert inherited.name == "kept"
    assert inherited.extra_body == {
        "seed": 1,
        "chat_template_kwargs": {"enable_thinking": True, "keep": "base"},
    }

    cleared = _write_models(
        tmp_path / "clear.json",
        {"mycompat": {"models": [{"id": "example-1", "extraBody": None}]}},
    )
    assert find_model(load_providers(cleared)["mycompat"], "example-1").extra_body is None

    merged_path = _write_models(
        tmp_path / "merge.json",
        {
            "mycompat": {
                "models": [
                    {
                        "id": "example-1",
                        "extraBody": {
                            "seed": 9,
                            "top_p": 0.8,
                            "chat_template_kwargs": {"enable_thinking": False, "added": 1},
                        },
                    }
                ]
            }
        },
    )
    merged = find_model(load_providers(merged_path)["mycompat"], "example-1")
    assert merged.extra_body == {
        "seed": 9,
        "top_p": 0.8,
        "chat_template_kwargs": {
            "enable_thinking": False,
            "keep": "base",
            "added": 1,
        },
    }


def test_merge_extra_body_deep_copies_and_overrides() -> None:
    extra = {
        "seed": 3,
        "stream_options": {"include_usage": False, "custom": True},
        "tags": ["a"],
    }
    body: dict[str, object] = {
        "model": "m",
        "stream_options": {"include_usage": True},
        "temperature": 0.2,
    }

    merged = merge_extra_body(body, extra)

    assert merged["seed"] == 3
    assert merged["temperature"] == 0.2
    assert merged["stream_options"] == {"include_usage": False, "custom": True}
    tags = merged["tags"]
    assert tags == ["a"]
    assert isinstance(tags, list)
    tagged = cast("list[object]", tags)
    tagged.append("b")
    extra_tags = extra["tags"]
    assert extra_tags == ["a"]
    stream_options = extra["stream_options"]
    assert isinstance(stream_options, dict)
    stream_options["custom"] = False
    assert merged["stream_options"] == {"include_usage": False, "custom": True}
    assert merge_extra_body({"model": "m"}, None) == {"model": "m"}


def test_repository_models_json_ships_without_providers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    builtin = Path(provider_config.__file__).with_name("models.json")
    monkeypatch.setattr(provider_config, "BUILTIN_MODELS_FILE", builtin)

    assert provider_config.builtin_providers() == {}
    assert load_providers() == {}


def test_provider_disabled_marker_hides_builtin_entry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _write_models(tmp_path / "models.json", {"tai-test": {"disabled": True}})

    providers = load_providers(path)

    assert "tai-test" not in providers
    assert "deepseek" in providers


def test_provider_disabled_must_be_bool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _write_models(tmp_path / "models.json", {"tai-test": {"disabled": "yes"}})

    with pytest.raises(ProviderError, match="disabled"):
        load_providers(path)
