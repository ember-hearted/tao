from ..agent.loop import Agent
from .permissions import Permissions
from .prompt import render
from .store import SessionStore, Store


class Runtime(Agent):
    def __init__(
        self,
        provider,
        store: SessionStore | None = None,
        session=None,
        *,
        permissions=None,
        extensions=(),
        force_system_prompt=None,
        **options,
    ):
        self.permissions = permissions or Permissions()
        self.sections = {}
        self.force_system_prompt = force_system_prompt
        super().__init__(
            provider,
            store if store is not None else Store(),
            session,
            authorize=self.permissions,
            **options,
        )
        self.preamble = self.prompt
        for extension in extensions:
            extension.install(self)
        self._sync_session_id(self.session)

    @property
    def session_id(self):
        return self.session

    def _sync_session_id(self, session_id):
        self.set_session_id(session_id)

    def set_session_info(self, name):
        self.store.set_session_info(self.session_id, name)

    def prompt_values(self):
        return {"preamble": self.preamble}

    async def request(self):
        self.prompt = render(
            self.prompt_values(), self.sections, self.force_system_prompt
        )
        return await super().request()
