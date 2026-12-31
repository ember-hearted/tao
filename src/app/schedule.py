"""定时任务前置检查。工作区文件不能自行授予后台命令执行权限。"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

from agent.permissions import ApprovalMode, Permissions
from agent.profile import AgentProfile
from agent.schedule import SchedulePrecheck
from ai.message import JsonValue
from ai.path import PathContext
from ai.process import spawn, tool_environment
from workspace.sandbox import sandbox_from_flag
from workspace.tools.bash import BashTool, find_bash


async def run_precheck(
    check: SchedulePrecheck,
    *,
    cwd: str,
    profile: AgentProfile,
    approval: ApprovalMode,
    sandbox: bool,
) -> str | None:
    root = str(Path(cwd).resolve())
    registry = Path.home() / ".tao" / "prechecks.json"
    try:
        raw: JsonValue = json.loads(registry.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "无法读取 ~/.tao/prechecks.json 中的授权命令"
    allowed = raw.get(root) if isinstance(raw, dict) else None
    if not isinstance(allowed, list) or check.command not in allowed:
        return "命令未在 ~/.tao/prechecks.json 中为此工作区授权"
    if not any(isinstance(tool, BashTool) for tool in profile.tools):
        return "当前代理未启用 Bash"
    permissions = Permissions(mode=approval, approvals=profile.approvals)
    args: dict[str, JsonValue] = {"command": check.command, "timeout": check.timeout_seconds}
    path = PathContext.from_cwd(root)
    adapter = sandbox_from_flag(sandbox, cwd=root)
    denied = await permissions.authorize("exec", "bash", args, path)
    if denied or adapter.check("exec", "bash", args, path):
        return "当前审批策略或沙箱拒绝执行命令"
    bash = find_bash()
    if not bash:
        return "未找到 Bash"
    argv = adapter.wrap_argv([bash, "--noprofile", "--norc", "-c", check.command], cwd=root)
    async with spawn(
        argv, cwd=root, env=tool_environment(), log=Path(os.devnull), grace=0.3
    ) as poll:
        while (code := poll()) is None:
            await asyncio.sleep(0.03)
    return None if code == 0 else f"前置检查退出码 {code}"
