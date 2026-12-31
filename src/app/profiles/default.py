"""内置默认 profile: 声明工作区读写、搜索与命令工具, 通用能力由 GeneralAgent 装配."""

from __future__ import annotations

from agent.profile import AgentProfile
from workspace.tools.bash import BashTool
from workspace.tools.edit import EditTool
from workspace.tools.find import FindTool
from workspace.tools.grep import GrepTool
from workspace.tools.ls import LsTool
from workspace.tools.read import ReadTool
from workspace.tools.write import WriteTool


def build_profile() -> AgentProfile:
    return AgentProfile(
        name="default",
        description="通用工作区: 读写文件, 执行命令与搜索内容.",
        workspace_notes=True,
        approvals={
            "read": "allow",
            "ls": "allow",
            "grep": "allow",
            "find": "allow",
            "skill": "allow",
            "job_list": "allow",
            "job_output": "allow",
            "workspace_note_read": "allow",
            "workspace_note_update": "allow",
            "lead_notify": "allow",
            "lead_review": "allow",
            "lead_spawn": "allow",
            "lead_ask": "allow",
            "lead_gate": "allow",
            "lead_decide": "allow",
            "lead_mailbox": "allow",
            "lead_ack": "allow",
            "lead_send": "allow",
            "lead_status": "allow",
            "lead_read_report": "allow",
            "lead_assign": "allow",
            "lead_message": "allow",
            "lead_cancel": "allow",
            "lead_retry": "allow",
            "list_agents": "allow",
            "team_plan": "allow",
            "team_task_list": "allow",
            "changeset_evidence": "allow",
            "changeset_record": "allow",
            "review_record": "allow",
            "pr_list": "allow",
        },
        tools=(
            ReadTool(),
            FindTool(),
            GrepTool(),
            LsTool(),
            EditTool(),
            WriteTool(),
            BashTool(),
        ),
    )


__all__ = ("build_profile",)
