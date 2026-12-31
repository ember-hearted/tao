from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

import pytest

from agent.session import SessionStore
from ai.message import UserMessage
from ai.providers.faux import FauxStream
from app.settings import load_settings
from app.web import ServeOptions, WebApp, WebRequestError
from app.web.server import build_app


def test_inheritance_tracks_parent_until_explicitly_set(tmp_path: Path) -> None:
    with ExitStack() as stack:

        def open_app(name: str, *, locked: bool = False) -> WebApp:
            cwd = tmp_path / name
            cwd.mkdir(exist_ok=True)
            options = ServeOptions(
                provider="faux", model="faux-1", cwd=str(cwd), continue_latest=True
            )
            if locked:
                options = replace(options, approval_locked=True, approval="read-only")
            app = build_app(options, stream=FauxStream([]))
            stack.callback(app.close)
            return app

        a, b = open_app("a"), open_app("b")
        assert a.settings()["approval"] == "workspace-write"
        assert a.settings()["session_approval"] == a.settings()["workspace_approval"] == "inherit"
        assert a.update_settings({"workspace_approval": "read-only"})["approval"] == "read-only"
        assert b.settings()["approval"] == "workspace-write"
        assert a.update_settings({"default_approval": "bypass"})["approval"] == "read-only"
        assert b.settings()["approval"] == "bypass"
        assert a.update_settings({"approval": "read-only"})["session_approval"] == "read-only"
        assert a.update_settings({"workspace_approval": "inherit"})["approval"] == "read-only"
        assert a.update_settings({"approval": "inherit"})["approval"] == "bypass"
        assert (
            a.update_settings({"workspace_approval": "workspace-write"})["approval"]
            == "workspace-write"
        )
        assert a.update_settings({"approval": "read-only"})["approval"] == "read-only"
        assert open_app("a").runtime.approval_mode == "read-only"
        assert a.update_settings({"approval": "inherit"})["approval"] == "workspace-write"
        assert open_app("a").runtime.approval_mode == "workspace-write"
        assert open_app("b").runtime.approval_mode == "bypass"
        locked_app = open_app("a", locked=True)
        assert locked_app.runtime.approval_mode == "read-only"
        for key in ("approval", "workspace_approval", "default_approval"):
            with pytest.raises(WebRequestError) as exc:
                locked_app.update_settings({key: "bypass"})
            assert exc.value.status == 403
        assert load_settings()["approval"] == "bypass"


def test_workspace_and_session_commands(tmp_path: Path) -> None:
    options = ServeOptions(provider="faux", model="faux-1", cwd=str(tmp_path))
    app = build_app(options, stream=FauxStream([]))
    try:
        app.chat("/settings workspace_approval read-only")
        assert app.settings()["approval"] == "read-only"
        app.chat("/settings approval bypass")
        first = app.session_path
        assert first

        SessionStore(first, cwd=str(tmp_path)).append_message(
            UserMessage(content="one", timestamp=1)
        )
        app.new_session()
        assert app.runtime.approval_mode == "read-only"
        app.chat("/settings default_approval workspace-write")
        app.chat("/settings workspace_approval inherit")
        assert app.runtime.approval_mode == "workspace-write"
        app.open_session({"path": first})
        assert app.runtime.approval_mode == "bypass"
        app.chat("/settings approval inherit")
        assert app.runtime.approval_mode == "workspace-write"
        for update in ({"workspace_approval": "invalid"}, {"default_approval": "inherit"}):
            with pytest.raises(WebRequestError) as exc:
                app.update_settings({**update})
            assert exc.value.status == 400
    finally:
        app.close()


def test_approval_before_model_configuration(tmp_path: Path) -> None:
    app = build_app(ServeOptions(provider="", model="", cwd=str(tmp_path)), env={})
    try:
        app.update_settings({"workspace_approval": "read-only"})
        assert app.runtime.approval_mode == "read-only"
        app.update_settings({"approval": "workspace-write"})
        assert app.runtime.approval_mode == "workspace-write"
        app.new_session()
        assert app.runtime.approval_mode == "read-only"
    finally:
        app.close()
