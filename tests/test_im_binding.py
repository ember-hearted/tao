"""`source.bind = "first"` 白名单自动绑定测试."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path
from typing import cast

import pytest

from agent.session import JsonlBackend
from ai.providers.faux import FauxStep, FauxStream
from ai.stream import StreamFn
from app.im.binding import ImFirstBind, write_source_users
from app.im.entry import ImEntryOptions, build_im_entry
from app.im.entry_config import ImEntryDefaults, load_im_config
from app.im.sources import ImSourceRegistry
from tests.test_im_entry import EntryHttp, FakeConnector, event_frame, wait_until


def write_bind_config(tmp_path: Path, bind: str = "first") -> Path:
    path = tmp_path / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "lark": {"app_id": "cli_a", "app_secret": "secret"},
                "source": {
                    "users": [],
                    "chats": [],
                    "bind": bind,
                    "dispatch": {
                        "agent_preset": "default",
                        "provider": "faux",
                        "model": "faux-1",
                        "cwd": str(tmp_path),
                    },
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


def test_bind_first_allows_empty_whitelist(tmp_path: Path) -> None:
    path = write_bind_config(tmp_path)
    bundle = load_im_config(path, defaults=ImEntryDefaults(cwd=str(tmp_path)))
    assert bundle.bind == "first"
    assert bundle.source.users == ()
    assert bundle.source.chats == ()


def test_bind_off_still_requires_whitelist(tmp_path: Path) -> None:
    path = write_bind_config(tmp_path, bind="off")
    with pytest.raises(ValueError, match="白名单") as exc_info:
        load_im_config(path, defaults=ImEntryDefaults(cwd=str(tmp_path)))
    assert "bind" in str(exc_info.value)
    assert str(path) in str(exc_info.value)


def test_bind_mode_is_validated(tmp_path: Path) -> None:
    path = write_bind_config(tmp_path, bind="anyone")
    with pytest.raises(ValueError, match=r"source\.bind"):
        load_im_config(path, defaults=ImEntryDefaults(cwd=str(tmp_path)))


def test_write_source_users_preserves_other_fields(tmp_path: Path) -> None:
    path = write_bind_config(tmp_path)
    write_source_users(path, ("ou_a", "ou_b"))
    raw = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
    source = cast(dict[str, object], raw["source"])
    assert source["users"] == ["ou_a", "ou_b"]
    assert source["bind"] == "first"
    dispatch = cast(dict[str, object], source["dispatch"])
    assert dispatch["provider"] == "faux"
    assert raw["lark"] == {"app_id": "cli_a", "app_secret": "secret"}
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not list(tmp_path.glob("*.tmp"))


def test_write_source_users_rejects_broken_config(tmp_path: Path) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text('{"lark": {}}', encoding="utf-8")
    with pytest.raises(ValueError, match="缺少 source 段"):
        write_source_users(broken, ("ou_a",))


def test_first_bind_claims_once_and_updates_registry(tmp_path: Path) -> None:
    path = write_bind_config(tmp_path)
    bundle = load_im_config(path, defaults=ImEntryDefaults(cwd=str(tmp_path)))
    registry = ImSourceRegistry(1_000)
    registry.provide(bundle.source)
    notices: list[str] = []
    binder = ImFirstBind(
        source=bundle.source,
        registry=registry,
        config_path=path,
        notify=notices.append,
    )
    assert binder.armed
    asyncio.run(binder.bind("ou_first"))
    assert not binder.armed
    provided = registry.list()
    assert [source.users for source in provided] == [("ou_first",)]
    assert json.loads(path.read_text(encoding="utf-8"))["source"]["users"] == ["ou_first"]

    asyncio.run(binder.bind("ou_second"))
    assert [source.users for source in registry.list()] == [("ou_first",)]
    assert json.loads(path.read_text(encoding="utf-8"))["source"]["users"] == ["ou_first"]
    assert any("ou_first" in notice for notice in notices)


def test_first_bind_survives_unwritable_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = write_bind_config(tmp_path)
    bundle = load_im_config(path, defaults=ImEntryDefaults(cwd=str(tmp_path)))
    registry = ImSourceRegistry(1_000)
    registry.provide(bundle.source)
    notices: list[str] = []
    binder = ImFirstBind(
        source=bundle.source,
        registry=registry,
        config_path=tmp_path / "gone" / "config.json",
        notify=notices.append,
    )
    asyncio.run(binder.bind("ou_first"))
    assert [source.users for source in registry.list()] == [("ou_first",)]
    assert any("写不进" in notice for notice in notices)


def test_bound_entry_answers_first_sender_and_ignores_others(tmp_path: Path) -> None:
    async def scenario() -> None:
        config_path = write_bind_config(tmp_path)
        http = EntryHttp()
        connector = FakeConnector()
        calls = [0]

        def factory(_provider: str, _model: str) -> StreamFn:
            calls[0] += 1
            return cast(StreamFn, FauxStream([FauxStep(text="已绑定并回复")]))

        entry = build_im_entry(
            ImEntryOptions(
                config_path=config_path,
                provider="faux",
                model="faux-1",
                cwd=str(tmp_path),
                approval="read-only",
                skills=(),
                session_backend=JsonlBackend(tmp_path / "sessions"),
            ),
            stream_factory=factory,
            http=http,
            connector=connector,
        )
        await entry.start()
        await wait_until(lambda: bool(connector.sockets))
        socket = connector.sockets[0]
        await wait_until(lambda: bool(socket.sent))
        socket.push(event_frame(chat_id="oc_direct", sender="ou_first"))
        await wait_until(lambda: "已绑定并回复" in http.sent_text(), timeout=3.0)
        assert json.loads(config_path.read_text(encoding="utf-8"))["source"]["users"] == [
            "ou_first"
        ]

        socket.push(event_frame(message_id="om_2", event_id="ev_2", sender="ou_other"))
        await asyncio.sleep(0.2)
        assert calls[0] == 1
        await entry.stop()

    asyncio.run(scenario())


def test_first_bind_rechecks_saved_deliveries_before_recovery(tmp_path: Path) -> None:
    from unittest.mock import patch

    from agent.permissions import ConfirmationUnavailable

    async def scenario() -> None:
        options = ImEntryOptions(
            config_path=write_bind_config(tmp_path),
            provider="faux",
            model="faux-1",
            cwd=str(tmp_path),
            approval="read-only",
            skills=(),
            session_backend=JsonlBackend(tmp_path / "sessions"),
        )
        connector = FakeConnector()
        first = build_im_entry(
            options,
            http=EntryHttp(),
            connector=connector,
            stream_factory=lambda _provider, _model: cast(StreamFn, FauxStream([])),
        )
        await first.start()
        try:
            await wait_until(lambda: bool(connector.sockets))
            with patch.object(first.im_host.sessions, "admit"):
                connector.sockets[0].push(event_frame(sender="ou_previous"))
                await wait_until(lambda: first.im_host.sessions.pending_deliveries() == 1)
                await first.im_host.intake.idle()
        finally:
            await first.stop()

        # 清空名单后重新绑定, 旧发送人的待投递记录不能抢在新绑定之前运行。
        write_bind_config(tmp_path)
        connector = FakeConnector()
        http = EntryHttp()
        stream = FauxStream([FauxStep(text="new reply")])
        entry = build_im_entry(
            options,
            http=http,
            connector=connector,
            stream_factory=lambda _provider, _model: cast(StreamFn, stream),
        )
        await entry.start()
        try:
            await entry.im_host.sessions.when_recovered()
            old = entry.im_host.sessions.list()[0]
            assert entry.agents.live(old.session_id) is None
            await wait_until(lambda: bool(connector.sockets))
            connector.sockets[0].push(
                event_frame(
                    message_id="om_2",
                    event_id="ev_2",
                    chat_id="oc_2",
                    sender="ou_new",
                )
            )
            await wait_until(lambda: "new reply" in http.sent_text(), timeout=3)
            assert len(stream.requests) == 1
            assert entry.im_host.sessions.pending_deliveries(old.session_id) == 1
            token = entry.interaction.bind("lark:cli_a|oc_1", None, user_id="ou_previous")
            try:
                with pytest.raises(ConfirmationUnavailable):
                    await asyncio.wait_for(entry.interaction.confirm("bash", {}), timeout=1)
            finally:
                entry.interaction.reset(token)
        finally:
            await entry.stop()

    asyncio.run(scenario())
