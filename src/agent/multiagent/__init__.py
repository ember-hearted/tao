"""多代理与任务板工具.

subagent 派生, send_message 投递, list_agents / wait_agent 查询, 外加计划编排与七个
team_task_* 任务板工具. 执行面只认结构协议, 真实管理器与任务板由调用方注入;
本包不反向依赖 agent.runtime 或 agent.agents, 只按形状调用.
"""

from .list_agents import AgentLister, AgentRow, ListAgentsTool
from .send_message import SendMessageTool, SubagentMessenger
from .subagent import SubagentSpawner, SubagentTool
from .team_task import (
    TeamBoardPort,
    TeamClaimShape,
    TeamPlanTool,
    TeamTaskAddTool,
    TeamTaskClaimTool,
    TeamTaskCompleteTool,
    TeamTaskListTool,
    TeamTaskReassignTool,
    TeamTaskReleaseTool,
    TeamTaskReopenTool,
    TeamTaskShape,
)
from .wait_agent import AgentWaiter, AgentWaitRow, WaitAgentTool

__all__ = (
    "AgentLister",
    "AgentRow",
    "AgentWaitRow",
    "AgentWaiter",
    "ListAgentsTool",
    "SendMessageTool",
    "SubagentMessenger",
    "SubagentSpawner",
    "SubagentTool",
    "TeamBoardPort",
    "TeamClaimShape",
    "TeamPlanTool",
    "TeamTaskAddTool",
    "TeamTaskClaimTool",
    "TeamTaskCompleteTool",
    "TeamTaskListTool",
    "TeamTaskReassignTool",
    "TeamTaskReleaseTool",
    "TeamTaskReopenTool",
    "TeamTaskShape",
    "WaitAgentTool",
)
