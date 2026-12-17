import re
from pathlib import Path

import jsonschema
import yaml

from ..agent.loop import HOOKS
from ..ai.types import Tool
from .prompt import section


class Extension:
    def __init__(self):
        self.tools = []
        self.hooks = []
        self.sections = {}

    def register_section(self, name, text, *, order=None, complete=False):
        if name in self.sections:
            raise ValueError("duplicate section")
        self.sections[name] = section(name, text, order, complete)

    def install(self, agent):
        names = [t.name for t in self.tools]
        if len(set(names)) != len(names) or set(names) & agent.tools.keys():
            raise ValueError("tool conflict")
        for t in self.tools:
            jsonschema.Draft202012Validator.check_schema(t.parameters)
        if any(k not in HOOKS for k, _ in self.hooks):
            raise ValueError("unknown hook")
        if self.sections:
            merged = agent.sections | self.sections
            if sum(s.complete for s in merged.values()) > 1:
                raise ValueError("multiple complete prompts")
            agent.sections = merged
        for t in self.tools:
            agent.register(t)
        for name, fn in self.hooks:
            agent.on(name, fn)


def skills(agent, root, allowed):
    catalog = {}
    root = Path(root).resolve()
    for name, tools in allowed.items():
        if not re.fullmatch("[a-z0-9-]+", name):
            raise ValueError(name)
        file = root / name / "SKILL.md"
        if file.resolve() != file:
            raise ValueError("skill symlink")
        header, body = (
            file.read_text(encoding="utf8").removeprefix("---\n").split("\n---\n", 1)
        )
        meta = yaml.safe_load(header)
        if meta["name"] != name or meta.get("disable-model-invocation"):
            continue
        catalog[name] = (meta["description"], body, tools)
    loaded = set()

    async def load(args, update):
        name = args["name"]
        _, body, tools = catalog[name]
        if name not in loaded:
            ext = Extension()
            ext.tools = list(tools)
            ext.install(agent)
            loaded.add(name)
        return body

    if catalog:
        agent.register(
            Tool(
                name="load_skill",
                description="\n".join(f"{k}: {v[0]}" for k, v in catalog.items()),
                read_only=True,
                sequential=True,
                execute=load,
                parameters=dict(
                    type="object",
                    properties=dict(name=dict(enum=list(catalog))),
                    required=["name"],
                    additionalProperties=False,
                ),
            )
        )


def discover_skills(agent, root, allowed=None):
    directory = Path(root).resolve() / ".agents" / "skills"
    if not directory.is_dir():
        return
    if directory.resolve() != directory:
        raise ValueError("skill directory symlink")
    names = {
        f.parent.name: ()
        for f in sorted(directory.glob("*/SKILL.md"))
        if allowed is None or f.parent.name in allowed
    }
    skills(agent, directory, names)
