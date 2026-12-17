"""GeneralAgent extends Runtime with opt-in capabilities and workspace defaults."""

from dataclasses import replace
from hashlib import sha256
from pathlib import Path

from ..ai.images import offload_images
from ..ai.types import Message
from ..tools.search import search_tools
from ..tools.tools import shell, workspace
from .context import prune
from .permissions import MODES, Permissions
from .profile import AgentProfile
from .runtime import Runtime
from .skills import discover_skills
from .team import Team, collaboration_tools


class GeneralAgent(Runtime):
    def __init__(
        self,
        provider,
        store=None,
        session=None,
        *,
        profile=None,
        model_config=None,
        permissions=None,
        root=None,
        tools=(),
        files=False,
        write=False,
        execute=False,
        host=None,
        team=False,
        extensions=(),
        force_system_prompt=None,
        **kwargs,
    ):
        self.profile = profile or AgentProfile()
        self.model_config = model_config
        policy = permissions or Permissions()
        overrides = policy.overrides.copy()
        for name, mode in self.profile.approvals.items():
            overrides[name] = min(
                mode, overrides.get(name, policy.mode), key=MODES.index
            )
        self.root = Path(root).resolve() if root is not None else None
        self.context_fingerprint = None
        self.project_message = None
        super().__init__(
            provider,
            store,
            session,
            permissions=replace(policy, overrides=overrides),
            prompt=self.profile.prompt,
            force_system_prompt=force_system_prompt
            if force_system_prompt is not None
            else self.profile.force_system_prompt,
            **kwargs,
        )
        builtins = []
        if (files or write or execute) and self.root is None:
            raise ValueError("workspace required")
        if files or write:
            read, *mutations = workspace(self.root)
            builtins.extend([read, *search_tools(self.root)])
            if write:
                builtins.extend(mutations)
        if execute:
            builtins.append(shell(self.root))
        if host:
            builtins.extend(host.tools(lambda: self.session_id))
        if team:

            def child(key):
                return Runtime(
                    provider,
                    self.store,
                    key,
                    window=self.window,
                    max_tokens=self.max_tokens,
                )

            self.team = Team(self, child)
            builtins.extend(collaboration_tools(self, self.team))
        for tool in [*builtins, *tools]:
            if self.profile.tools is None or tool.name in self.profile.tools:
                self.register(tool)
        if self.root and (
            self.profile.tools is None or "load_skill" in self.profile.tools
        ):
            discover_skills(self, self.root, self.profile.skills)
        self.on("transform_context", prune)
        for ext in extensions:
            ext.install(self)

    def register(self, tool):
        if self.profile.tools is not None and tool.name not in self.profile.tools:
            raise PermissionError(tool.name)
        super().register(tool)

    def prompt_values(self):
        skills = self.tools.get("load_skill")
        return dict(
            preamble=self.preamble,
            tools="\n".join(
                f"- {t.name}: {t.prompt_snippet or t.description}"
                for t in self.tools.values()
                if t != skills
            ),
            rules=self.profile.rules
            or "Use only available tools. Respect approval decisions.",
            docs=self.profile.docs,
            addendum=self.profile.addendum,
            project_context="Project context is supplied as user data."
            if self.project_message
            else "",
            skills=skills.description if skills else "",
            cwd=str(self.root or ""),
        )

    def refresh_project(self):
        if not self.root:
            return
        path = self.root / "AGENTS.md"
        text = ""
        if path.is_file() and not path.is_symlink():
            with path.open(encoding="utf8") as f:
                text = f.read(32000)
        fingerprint = sha256(text.encode()).hexdigest()
        if self.context_fingerprint != fingerprint:
            self.context_fingerprint = fingerprint
            self.project_message = (
                Message(
                    role="user",
                    content=f"<project_context>\n{text}\n</project_context>",
                )
                if text
                else None
            )

    async def request(self):
        self.refresh_project()
        return await super().request()

    def prepare_input(self, request):
        if self.project_message:
            pos = int(request.messages[0].role == "system")
            request = replace(
                request,
                messages=request.messages[:pos]
                + (self.project_message,)
                + request.messages[pos:],
            )
        if self.model_config is None:
            return offload_images(request)
        limit = (
            self.model_config["input_limits"]["max_images"]
            if "image" in self.model_config["input"]
            else 0
        )
        return offload_images(request, keep=limit)
