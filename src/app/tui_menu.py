"""命令目录和可筛选的终端列表。显示文字与提交给服务端的标识分开保存。"""

from __future__ import annotations

from dataclasses import dataclass, field

from agent.permissions import PRIMARY_MODES

from .client import Client, ClientError, Row, Snapshot
from .repl import THINKING_LEVELS
from .tui_cells import cells, clip, paint
from .tui_editor import Editor

_LOCAL = {
    "/help": "快捷键与命令",
    "/commands": "全部命令与技能",
    "/resume": "搜索并切换会话",
    "/new": "新建会话",
    "/model": "选择模型  Ctrl+L",
    "/thinking": "选择思考档位  Shift+Tab 循环",
    "/approval": "选择会话审批模式",
    "/actions": "扩展快捷动作",
    "/fork": "从助手回复建立分支",
    "/copy": "复制上一条助手回复",
    "/queue": "编辑、插队或移除排队消息",
    "/session": "当前会话和用量",
    "/tasks": "查看任务",
    "/sessions": "列出会话编号",
    "/load": "切换到指定编号或 ID",
    "/settings": "查看或修改模型、审批、沙箱、输出语言、自动标题与自动审批",
    "/compact": "立即压缩上下文",
    "/cancel": "中止当前轮次  Ctrl+C",
    "/quit": "断开终端  Ctrl+D",
}


def catalog(entries: list[Row]) -> list[Row]:
    commands: list[Row] = [
        {"name": name, "description": desc, "kind": "builtin"} for name, desc in _LOCAL.items()
    ]
    for entry in entries:
        name = str(entry["name"])
        if entry["kind"] == "skill" and name in (
            *_LOCAL,
            "/allow",
            "/deny",
            "/skip",
            "/exit",
            "/hotkeys",
        ):
            entry = {**entry, "name": "/skill:" + name[1:]}
        elif entry["kind"] == "builtin" and name in _LOCAL:
            continue
        commands.append(entry)
    return commands


@dataclass(frozen=True)
class Choice:
    value: str
    label: str
    detail: str = ""


@dataclass
class Picker:
    command: str
    choices: list[Choice]
    query: Editor = field(default_factory=Editor)
    index: int = 0
    target: Choice | None = None

    def matches(self) -> list[Choice]:
        terms = self.query.text.casefold().split()
        return [
            item
            for item in self.choices
            if all(term in f"{item.label} {item.value} {item.detail}".casefold() for term in terms)
        ]

    def key(self, key: str) -> None:
        if key in ("down", "up", "\t"):
            self.index = (self.index + (-1 if key == "up" else 1)) % max(1, len(self.matches()))
        elif key != "\n" and self.query.key(key.replace("\n", " "), []):
            self.index = 0

    def selected(self) -> Choice:
        rows = self.matches()
        if not rows:
            raise ClientError("没有匹配项")
        return rows[self.index]

    def lines(self, width: int, limit: int) -> list[str]:
        if not limit:
            return []
        matches = self.matches()
        if not matches:
            return [clip("  没有匹配项", width)]
        start = max(0, self.index + 1 - limit)
        return [
            option(i == self.index, item.label, item.detail, width)
            for i, item in enumerate(matches[start : start + limit], start)
        ]


def option(selected: bool, name: str, description: str, width: int) -> str:
    prefix = "> " if selected else "  "
    label = clip(prefix + name, width)
    if not description:
        return paint(label, "1;36") if selected else label
    gap = max(2, min(18, width // 2) - cells(label))
    detail = clip(" " * gap + description, width - cells(label))
    if selected:
        return paint(label + detail, "1;36")
    return label + paint(detail, "90")


_REVIEW_LABELS = {"accept": "接受", "revise": "要求修改", "reject": "拒绝"}


def session_label(row: Row) -> str:
    title = str(row.get("title") or "未命名")
    prs = row.get("prs")
    latest = prs[-1] if isinstance(prs, list) and prs else None
    url = latest.get("url") if isinstance(latest, dict) else None
    if isinstance(url, str) and url:
        title = f"{title} [PR #{url.rsplit('/', 1)[-1]}]"
    verdict = row.get("review_verdict")
    if isinstance(verdict, str) and verdict in _REVIEW_LABELS:
        title = f"{title} [评审 {_REVIEW_LABELS[verdict]}]"
    return title


def picker(client: Client, snapshot: Snapshot, command: str) -> Picker:
    session = snapshot.session_id
    choices: list[Choice] = []
    current = ""
    if command == "/resume":
        choices = [Choice(str(s["id"]), session_label(s), str(s["id"])) for s in client.sessions()]
        current = session
    elif command == "/fork":
        choices = [
            Choice(ident, str(m["text"]).strip(), ident[:8])
            for m in reversed(snapshot.messages)
            if m.get("role") == "assistant"
            and m.get("text")
            and isinstance(ident := m.get("entry_id"), str)
        ]
    elif command == "/model":
        choices = [Choice(model, model) for model in client.models(session)]
        current = f"{snapshot.provider}/{snapshot.model}"
    elif command == "/thinking":
        choices = [Choice(level, level) for level in THINKING_LEVELS]
        current = snapshot.thinking
    elif command == "/approval":
        current = snapshot.approval
        details = {
            "read-only": "只读, 禁止写入和执行",
            "workspace-write": "工作区放行, 工作区外非读取直接拒绝",
            "bypass": "跳过审批, 可能执行危险命令",
            "auto-review": "AI 审批, 仅高危操作询问用户",
        }
        modes = [
            mode
            for mode in PRIMARY_MODES
            if mode != "auto-review" or snapshot.auto_review or current == "auto-review"
        ]
        choices = [Choice(mode, mode, details[mode]) for mode in modes]
        if current and current not in PRIMARY_MODES:
            choices.append(Choice(current, current))
    elif command == "/actions":
        for item in client.quick_actions(session):
            state = ("开" if item.get("active") else "关") if item.get("kind") == "switch" else ""
            choices.append(
                Choice(
                    str(item["id"]), f"{item['label']} {state}", str(item.get("description") or "")
                )
            )
    elif command == "/queue":
        choices = [Choice(str(item["id"]), str(item["text"])) for item in snapshot.queued]
    if not choices:
        raise ClientError(f"{_LOCAL[command]} · 暂无可选项")
    index = next((i for i, item in enumerate(choices) if item.value == current), 0)
    return Picker(command, choices, index=index)


def queue_actions(item: Choice) -> Picker:
    return Picker(
        "/queue",
        [Choice("edit", "编辑"), Choice("promote", "插队"), Choice("remove", "移除")],
        target=item,
    )
