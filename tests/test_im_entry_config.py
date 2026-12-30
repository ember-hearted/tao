"""`tao im` 配置加载测试."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from agent.im import ImError
from app.im.entry_config import (
    ImEntryDefaults,
    create_im_config_template,
    load_im_config,
    load_im_lark_config,
)
from app.im.model import DEFAULT_DISPATCHER_PROMPT


def write_config(path: Path, data: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def base_config() -> dict[str, object]:
    return {
        "lark": {"app_id": "cli_a", "app_secret": "secret"},
        "source": {"users": ["ou_user"]},
    }


def test_load_minimal_config_with_default_single_dispatch(tmp_path: Path) -> None:
    path = write_config(tmp_path / "config.json", base_config())
    defaults = ImEntryDefaults(provider="faux", model="faux-1", cwd=str(tmp_path))
    bundle = load_im_config(path, defaults=defaults)
    assert bundle.lark.app_id == "cli_a"
    assert bundle.lark.app_secret == "secret"
    assert bundle.lark.platform == "feishu"
    assert bundle.lark.bot_id == "lark:cli_a"
    assert bundle.host.max_records == 10_000
    source = bundle.source
    assert source.id == "default"
    assert source.bot == "lark:cli_a"
    assert source.chats == ()
    assert source.users == ("ou_user",)
    assert source.writable is True
    assert source.store == "all"
    assert source.dispatch is not None
    dispatch = source.dispatch
    assert dispatch.agent_preset == "default"
    assert dispatch.provider == "faux"
    assert dispatch.model == "faux-1"
    assert dispatch.cwd == str(tmp_path.resolve())
    assert dispatch.output == "lark"
    assert dispatch.delivery == "steer"
    assert dispatch.prompt == DEFAULT_DISPATCHER_PROMPT
    assert dispatch.restrict is None


def test_load_full_config_with_overrides(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    raw = base_config()
    raw["lark"] = {
        "app_id": "cli_b",
        "app_secret": "secret-2",
        "platform": "lark",
        "base_url": "https://example.test/open-apis",
        "card_streaming": False,
        "callbacks": False,
        "callback_answer_ms": 900,
        "allow_at_all": False,
        "proxy": "system",
        "ws": {
            "retry_times": 0,
            "retry_interval_ms": 20,
            "retry_lazy_ms": 30,
            "max_frame_bytes": 2048,
            "max_frame_parts": 4,
            "max_pending_frames": 2,
            "max_pending_events": 3,
            "frame_timeout_ms": 40,
            "pong_timeout_ms": 50,
        },
    }
    raw["host"] = {
        "retention_ms": 3_600_000,
        "max_records": 20,
        "max_input_bytes": 4096,
        "retry_interval_ms": 10,
        "platform_timeout_ms": 11,
        "composition_warn_ms": 12,
        "source_wait_ms": 0,
    }
    raw["source"] = {
        "id": "ops",
        "bot": "lark:cli_b",
        "chats": ["oc_1"],
        "users": ["ou_1", "ou_2"],
        "writable": False,
        "store": "addressed",
        "dispatch": {
            "agent_preset": "kb",
            "provider": "p",
            "model": "m",
            "cwd": "work",
            "output": "post",
            "delivery": "followup",
            "restrict": {"allow": ["read"], "deny": ["bash"]},
            "prompt": "自定义指引",
        },
    }
    path = write_config(tmp_path / ".tao" / "im" / "config.json", raw)
    bundle = load_im_config(
        path,
        defaults=ImEntryDefaults(
            provider="faux",
            model="faux-1",
            cwd=str(tmp_path),
            agent_preset="default",
        ),
    )
    assert bundle.lark.platform == "lark"
    assert bundle.lark.base_url == "https://example.test/open-apis"
    assert bundle.lark.card_streaming is False
    assert bundle.lark.callbacks is False
    assert bundle.lark.callback_answer_ms == 900
    assert bundle.lark.allow_at_all is False
    assert bundle.lark.proxy == "system"
    assert bundle.lark.ws.retry_times == 0
    assert bundle.lark.ws.max_frame_bytes == 2048
    assert bundle.lark.ws.pong_timeout_ms == 50
    assert bundle.host.retention_ms == 3_600_000
    assert bundle.host.source_wait_ms == 0
    assert bundle.source.id == "ops"
    assert bundle.source.writable is False
    assert bundle.source.store == "addressed"
    assert bundle.source.chats == ("oc_1",)
    assert bundle.source.users == ("ou_1", "ou_2")
    dispatch = bundle.source.dispatch
    assert dispatch is not None
    assert dispatch.agent_preset == "kb"
    assert dispatch.cwd == str(work.resolve())
    assert dispatch.output == "post"
    assert dispatch.delivery == "followup"
    assert dispatch.prompt == "自定义指引"
    assert dispatch.restrict is not None
    assert dispatch.restrict.allow == ("read",)
    assert dispatch.restrict.deny == ("bash",)


def test_load_config_null_dispatch_and_absolute_cwd(tmp_path: Path) -> None:
    raw: dict[str, object] = {
        "lark": {"app_id": "cli_a", "app_secret": "secret"},
        "source": {"users": ["ou_user"], "dispatch": None},
    }
    path = write_config(tmp_path / "config.json", raw)
    bundle = load_im_config(
        path,
        defaults=ImEntryDefaults(provider="p", model="m", cwd=str(tmp_path)),
    )
    assert bundle.source.dispatch is not None
    assert bundle.source.dispatch.provider == "p"

    raw["source"] = {
        "users": ["ou_user"],
        "dispatch": {"cwd": str(tmp_path), "output": "lark"},
    }
    path = write_config(tmp_path / "config2.json", raw)
    bundle2 = load_im_config(
        path,
        defaults=ImEntryDefaults(provider="p", model="m", cwd=str(tmp_path)),
    )
    assert bundle2.source.dispatch is not None
    assert bundle2.source.dispatch.cwd == str(tmp_path.resolve())


def test_create_template_with_defaults_is_loadable_after_filling(tmp_path: Path) -> None:
    path = tmp_path / ".tao" / "im" / "config.json"
    defaults = ImEntryDefaults(
        agent_preset="kb",
        provider="faux",
        model="faux-1",
        cwd=str(tmp_path),
    )
    created = create_im_config_template(path, defaults=defaults)
    assert created == path
    assert path.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["lark"] == {
        "app_id": "",
        "app_secret": "",
        "platform": "feishu",
        "proxy": "",
    }
    assert raw["source"]["users"] == []
    assert raw["source"]["chats"] == []
    assert raw["source"]["bind"] == "first"
    assert raw["source"]["dispatch"] == {
        "agent_preset": "kb",
        "provider": "faux",
        "model": "faux-1",
        "cwd": ".",
        "output": "lark",
        "delivery": "steer",
    }
    assert create_im_config_template(path, defaults=defaults) == path
    raw["lark"]["app_id"] = "cli_a"
    raw["lark"]["app_secret"] = "secret"
    raw["source"]["users"] = ["ou_user"]
    write_config(path, raw)
    bundle = load_im_config(path, defaults=defaults)
    assert bundle.lark.app_id == "cli_a"
    assert bundle.source.dispatch is not None
    assert bundle.source.dispatch.agent_preset == "kb"
    assert bundle.source.dispatch.cwd == str(tmp_path.resolve())


def test_template_cwd_follows_launch_dir(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    create_im_config_template(
        path,
        defaults=ImEntryDefaults(provider="faux", model="faux-1", cwd=str(tmp_path / "a")),
    )
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["lark"]["app_id"] = "cli_a"
    raw["lark"]["app_secret"] = "secret"
    write_config(path, raw)
    for launch in (tmp_path / "a", tmp_path / "b"):
        launch.mkdir()
        bundle = load_im_config(
            path,
            defaults=ImEntryDefaults(provider="faux", model="faux-1", cwd=str(launch)),
        )
        assert bundle.source.dispatch is not None
        assert bundle.source.dispatch.cwd == str(launch.resolve())


def test_empty_whitelist_binds_first_by_default(tmp_path: Path) -> None:
    path = write_config(
        tmp_path / "config.json",
        {"lark": {"app_id": "cli_a", "app_secret": "secret"}, "source": {"users": [], "chats": []}},
    )
    bundle = load_im_config(
        path,
        defaults=ImEntryDefaults(provider="p", model="m", cwd=str(tmp_path)),
    )
    assert bundle.bind == "first"
    assert bundle.source.users == ()
    lark = load_im_lark_config(path)
    assert lark.app_id == "cli_a"
    assert lark.app_secret == "secret"
    assert lark.bot_id == "lark:cli_a"


def test_load_lark_only_reports_missing_section(tmp_path: Path) -> None:
    path = write_config(tmp_path / "config.json", {"source": {"users": ["ou_user"]}})
    with pytest.raises(ValueError, match="缺少 lark 段"):
        load_im_lark_config(path)
    blank = write_config(
        tmp_path / "blank.json",
        {"lark": {"app_id": "", "app_secret": ""}, "source": {}},
    )
    with pytest.raises(ValueError, match=r"lark\.app_id") as exc_info:
        load_im_lark_config(blank)
    assert str(blank) in str(exc_info.value)
    assert "--config" in str(exc_info.value)


def test_default_config_path_lives_under_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.im.entry_config import default_im_config_path

    if os.name != "nt":
        monkeypatch.setenv("HOME", str(tmp_path))
        assert default_im_config_path() == tmp_path / ".tao" / "im" / "config.json"


def test_field_errors_name_the_file_they_came_from(tmp_path: Path) -> None:
    path = write_config(
        tmp_path / "config.json",
        {
            "lark": {"app_id": "cli_a", "app_secret": "secret"},
            "source": {"bind": "off", "users": [], "chats": []},
        },
    )
    with pytest.raises(ValueError, match="白名单") as exc_info:
        load_im_config(path)
    assert str(path) in str(exc_info.value)


def test_missing_sections_name_the_file(tmp_path: Path) -> None:
    path = write_config(tmp_path / "no_lark.json", {"source": {"users": ["ou_user"]}})
    with pytest.raises(ValueError, match="缺少 lark 段") as exc_info:
        load_im_config(path)
    assert str(path) in str(exc_info.value)
    other = write_config(
        tmp_path / "no_source.json",
        {"lark": {"app_id": "cli_a", "app_secret": "secret"}},
    )
    with pytest.raises(ValueError, match="缺少 source 段") as exc_info:
        load_im_config(other)
    assert str(other) in str(exc_info.value)


def test_config_errors_are_specific(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="找不到"):
        load_im_config(tmp_path / "missing.json")

    broken = tmp_path / "broken.json"
    broken.write_text("{bad", encoding="utf-8")
    with pytest.raises(ValueError, match="读不了"):
        load_im_config(broken)

    path = write_config(tmp_path / "array.json", [])
    with pytest.raises(ValueError, match="JSON 对象"):
        load_im_config(path)

    def fails(raw: object, match: str) -> None:
        candidate = tmp_path / "case.json"
        write_config(candidate, raw)
        with pytest.raises(ValueError, match=match):
            load_im_config(
                candidate,
                defaults=ImEntryDefaults(provider="p", model="m", cwd=str(tmp_path)),
            )

    fails({**base_config(), "extra": 1}, "未知字段")
    fails({"source": {"users": ["u"]}}, "缺少 lark")
    fails({"lark": {"app_id": "a", "app_secret": "b"}}, "缺少 source")
    fails(
        {
            "lark": {"app_id": "a", "app_secret": "b", "bad": 1},
            "source": {"users": ["u"]},
        },
        "lark 包含未知字段",
    )
    fails(
        {
            "lark": {"app_id": "a", "app_secret": "b", "ws": {"bad": 1}},
            "source": {"users": ["u"]},
        },
        "lark.ws 包含未知字段",
    )
    fails(
        {
            "lark": {"app_id": "a", "app_secret": "b", "platform": "bad"},
            "source": {"users": ["u"]},
        },
        "platform",
    )
    fails(
        {
            "lark": {"app_id": "a", "app_secret": "b", "allow_at_all": "yes"},
            "source": {"users": ["u"]},
        },
        "allow_at_all",
    )
    fails(
        {
            "lark": {"app_id": "a", "app_secret": "b", "callbacks": 1},
            "source": {"users": ["u"]},
        },
        "callbacks",
    )
    fails(
        {
            "lark": {"app_id": "a", "app_secret": "b", "proxy": 1},
            "source": {"users": ["u"]},
        },
        "proxy",
    )
    fails(
        {
            "lark": {"app_id": "a", "app_secret": "b", "proxy": "socks5://p:1"},
            "source": {"users": ["u"]},
        },
        "proxy",
    )
    fails(
        {
            "lark": {"app_id": "a", "app_secret": "b"},
            "source": {"users": ["u"]},
            "host": {"bad": 1},
        },
        "host 包含未知字段",
    )
    fails(
        {
            "lark": {"app_id": "a", "app_secret": "b"},
            "source": {"bind": "off"},
        },
        "白名单",
    )
    fails(
        {
            "lark": {"app_id": "a", "app_secret": "b"},
            "source": {"bind": "anyone"},
        },
        "source.bind",
    )
    fails(
        {
            "lark": {"app_id": "a", "app_secret": "b"},
            "source": {"users": ["u"], "bad": 1},
        },
        "source 包含未知字段",
    )
    fails(
        {
            "lark": {"app_id": "a", "app_secret": "b"},
            "source": {"users": ["u"], "store": "bad"},
        },
        "store",
    )
    fails(
        {
            "lark": {"app_id": "a", "app_secret": "b"},
            "source": {"users": ["u"], "dispatch": {"delivery": "bad"}},
        },
        "delivery",
    )
    fails(
        {
            "lark": {"app_id": "a", "app_secret": "b"},
            "source": {
                "users": ["u"],
                "dispatch": {"restrict": {"bad": ["x"]}},
            },
        },
        "restrict 包含未知字段",
    )
    fails(
        {
            "lark": {"app_id": "a", "app_secret": "b"},
            "source": {"users": "u"},
        },
        "字符串列表",
    )
    fails(
        {
            "lark": {"app_id": "a", "app_secret": "b"},
            "source": {"users": [" "]},
        },
        "非空字符串",
    )
    fails(
        {
            "lark": {"app_id": "a", "app_secret": "b"},
            "source": {"users": ["u"], "writable": "yes"},
        },
        "布尔值",
    )
    fails(
        {
            "lark": {"app_id": "a", "app_secret": "b"},
            "source": {
                "users": ["u"],
                "dispatch": {"agent_preset": ""},
            },
        },
        "必须是非空字符串",
    )
    with pytest.raises(ValueError, match="不能为空"):
        candidate = write_config(
            tmp_path / "no-default-model.json",
            base_config(),
        )
        load_im_config(candidate, defaults=ImEntryDefaults(cwd=str(tmp_path)))
    with pytest.raises(ImError):
        candidate = write_config(
            tmp_path / "bad-host.json",
            {
                **base_config(),
                "host": {"max_records": 0},
            },
        )
        load_im_config(
            candidate,
            defaults=ImEntryDefaults(provider="p", model="m", cwd=str(tmp_path)),
        )
