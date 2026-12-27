"""Web 主对话只注册命令。旧会话的提示在请求副本中清理, 不改历史。"""

from dataclasses import replace

from agent.extensions import ExtensionAPI
from agent.loop import RequestContext, RequestUpdate
from ai.message import SystemMessage
from ai.tool import AbortHandle
from app.extensions.changeset import EvidenceTool, RecordTool, ReviewRecordTool, register_commands

_GUIDELINES = {
    f"- {line.strip()}"
    for tool in (EvidenceTool, RecordTool, ReviewRecordTool)
    for line in (tool.prompt_guidelines or "").splitlines()
}


def prepare_request(context: RequestContext, signal: AbortHandle) -> RequestUpdate | None:
    del signal
    messages = list(context.messages)
    changed = False
    for i, message in enumerate(messages):
        if not isinstance(message, SystemMessage) or not message.sections:
            continue
        sections = dict(message.sections)
        sections.pop("changeset_method", None)
        rules = sections.get("rules")
        if rules and any(line in _GUIDELINES for line in rules.splitlines()):
            sections["rules"] = "\n".join(
                line for line in rules.splitlines() if line not in _GUIDELINES
            )
        if sections != message.sections:
            messages[i] = replace(message, sections=sections)
            changed = True
    return RequestUpdate(messages=messages) if changed else None


def activate(api: ExtensionAPI) -> None:
    register_commands(api)
    api.on("prepare_request", prepare_request)
