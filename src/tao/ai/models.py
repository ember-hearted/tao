"""Model settings with atomic, user-scoped overrides and builtin tombstones."""

import json
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    field_validator,
    model_validator,
)


class _Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class InputLimits(_Settings):
    max_images: int = Field(default=4, ge=1, le=20)
    max_edge: int = Field(default=1568, ge=1, le=8192)
    max_bytes: int = Field(default=5 * 1024**2, ge=1024, le=16 * 1024**2)


type ModelID = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:/-]{1,128}$")]


class Model(_Settings):
    id: ModelID
    provider: Literal["openai", "anthropic"]
    model: ModelID
    base_url: str = Field(max_length=2048, pattern=r"^https?://[^\s]+$")
    window: int = Field(default=128000, ge=1, le=100_000_000)
    input: list[Literal["text", "image"]] = ["text"]
    input_limits: InputLimits = Field(default_factory=InputLimits)

    @field_validator("base_url")
    @classmethod
    def validate_url(cls, raw):
        url = HttpUrl(raw)
        if any(
            value is not None
            for value in (url.username, url.password, url.query, url.fragment)
        ):
            raise ValueError(
                "model base URL must not include credentials, query or fragment"
            )
        return str(url).rstrip("/")

    @field_validator("input")
    @classmethod
    def validate_modalities(cls, kinds):
        if "text" not in kinds or len(kinds) != len(set(kinds)):
            raise ValueError("input requires text and unique modalities")
        return kinds


class _File(_Settings):
    models: list[Model] = []
    deleted: list[ModelID] = []

    @model_validator(mode="after")
    def unique_models(self):
        ids = [m.id for m in self.models] + self.deleted
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate model or tombstone")
        return self


_lock = RLock()


class ModelCatalog:
    def __init__(self, path=None):
        self.path = (
            Path(path).expanduser()
            if path is not None
            else Path.home() / ".tao" / "models.json"
        )
        defaults = _File.model_validate_json(
            Path(__file__).with_name("models.json").read_bytes()
        )
        self.defaults = {m.id: m for m in defaults.models}

    def _load(self):
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return _File()
        return _File.model_validate_json(raw)

    def _effective(self, user):
        active = {k: v for k, v in self.defaults.items() if k not in user.deleted}
        active.update({m.id: m for m in user.models})
        return active

    def _write(self, user):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = json.dumps(user.model_dump(), indent=2, ensure_ascii=False) + "\n"
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self.path.parent, delete_on_close=False
        ) as tmp:
            tmp.write(data)
            tmp.close()
            Path(tmp.name).replace(self.path)

    def list(self):
        return [m.model_dump() for m in self._effective(self._load()).values()]

    def get(self, id):
        return self._effective(self._load())[id].model_dump()

    def save(self, config):
        model = Model.model_validate(config)
        with _lock:
            user = self._load()
            user.models = [m for m in user.models if m.id != model.id] + [model]
            user.deleted = [k for k in user.deleted if k != model.id]
            self._write(user)
        return model.model_dump()

    def delete(self, id):
        with _lock:
            user = self._load()
            if id not in self._effective(user):
                raise KeyError(id)
            user.models = [m for m in user.models if m.id != id]
            if id in self.defaults:
                user.deleted.append(id)
            self._write(user)
