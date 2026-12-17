import re
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from .permissions import Mode


class AgentProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    name: str = "general"
    prompt: str = "You are Tao, a general purpose assistant."
    rules: str = ""
    docs: str = ""
    addendum: str = ""
    tools: tuple[str, ...] | None = None
    skills: tuple[str, ...] | None = None
    approvals: dict[str, Mode] = {}
    force_system_prompt: str | None = None

    @classmethod
    def discover(cls, name, root="."):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            raise ValueError("invalid agent name")
        for base in (
            Path(root) / ".agents" / "profiles",
            Path.home() / ".tao" / "agents",
        ):
            path = base / (name + ".json")
            if path.is_file():
                if path.resolve() != path.absolute():
                    raise ValueError("profile symlink")
                profile = cls.model_validate_json(path.read_bytes())
                if name != profile.name:
                    raise ValueError("profile name mismatch")
                return profile
        if name == "general":
            return cls()
        raise ValueError("unknown agent profile")
