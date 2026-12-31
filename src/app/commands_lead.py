"""终端和受信任私聊共用的领队命令。"""

from __future__ import annotations

from agent.lead import LeadStore
from agent.session import SessionStore
from ai.message import JsonValue

LEAD_HELP = (
    "/lead 进入领队 · /lead status 查看团队 · /lead promote 升格 · "
    "/lead mail 查看收件箱 · /lead demote 降格 · /lead pause 暂停派工 · /lead resume 恢复派工 · "
    "/lead group 归纳已完成任务 · /lead ungroup 取消归纳"
)
_RESULT = {
    "promote": "当前会话已升格为工作区领队",
    "demote": "当前会话已降格为普通会话",
    "pause": "已暂停派工",
    "resume": "已恢复派工",
    "group": "流转图已开启「归纳已完成」",
    "ungroup": "流转图已关闭「归纳已完成」",
}
_STATUS = {
    "waiting": "等待决定",
    "queued": "排队中",
    "running": "执行中",
    "completed": "已完成",
    "failed": "失败",
    "cancelled": "已取消",
}


def lead_action(raw: str) -> str:
    action = raw.strip() or "enter"
    if action not in (*_RESULT, "enter", "status", "mail"):
        raise ValueError(LEAD_HELP)
    return action


def lead_text(action: str, state: dict[str, JsonValue]) -> str:
    if action == "mail":
        rows = state.get("messages")
        if not isinstance(rows, list) or not rows:
            return "本轮暂无团队消息"
        return "\n\n".join(
            f"{row['sender']} · {row['priority']} · {row['kind']}\n{row['body']}"
            for row in rows
            if isinstance(row, dict)
        )
    if state.get("pending_action") == action:
        return "本轮结束后切换领队身份"
    if action in _RESULT:
        return _RESULT[action]
    if not state.get("leader_id"):
        return "工作区暂无领队, 输入 /lead promote 将当前会话升格"
    dispatch = "暂停派工" if state.get("paused") else "正常调度"
    grouping = "已开启" if state.get("group_completed", True) else "已关闭"
    lines = [f"工作区领队 {state['leader_id']} · {dispatch} · 「归纳已完成」{grouping}"]
    tasks = state.get("tasks")
    if isinstance(tasks, list):
        for item in tasks:
            if isinstance(item, dict):
                status = "待核验" if item.get("verification") else str(item.get("status"))
                label = item.get("label") or item.get("title")
                lines.append(f"{_STATUS.get(status, status)} · {label}  [{item.get('id')}]")
    if len(lines) == 1:
        lines.append("暂无团队任务")
    return "\n".join(lines)


def change_lead(session: SessionStore, action: str, *, im_origin: str | None = None) -> str:
    path = session.path.resolve()
    backend = session.backend
    if path.parent != backend.directory.resolve() or backend.is_archived(path):
        raise ValueError("请选择当前工作区内未归档的会话")
    store = LeadStore(backend.directory, backend=backend)
    state = store.command(
        session.ensure_id(), {"action": action, "path": str(path)}, im_origin=im_origin
    )
    return lead_text(action, state)
