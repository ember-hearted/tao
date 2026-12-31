"""测试公共夹具: 固定一份测试用内置模型表, 不读开发者本机的模型配置."""

from __future__ import annotations

from pathlib import Path

import pytest

from ai.providers import config as provider_config

FIXTURE_MODELS = Path(__file__).parent / "fixtures" / "models.json"


@pytest.fixture(autouse=True)
def _isolate_user_models_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(provider_config, "BUILTIN_MODELS_FILE", FIXTURE_MODELS)
    path = tmp_path / "models.json"
    path.write_text('{"providers": {}}', encoding="utf-8")
    monkeypatch.setenv("TAO_MODELS_FILE", str(path))
    monkeypatch.setattr("app.settings.settings_file", lambda: tmp_path / "settings.json")
    monkeypatch.setattr("agent.session.sessions_dir", lambda: tmp_path / ".tao" / "sessions")
    monkeypatch.setattr(
        "app.agents.global_extensions_dir", lambda: tmp_path / ".tao" / "extensions"
    )
    monkeypatch.setattr(
        "app.im.entry.default_im_config_path",
        lambda: tmp_path / ".tao" / "im" / "config.json",
    )
