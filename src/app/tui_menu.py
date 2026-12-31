"""命令目录和可筛选的终端列表。显示文字与提交给服务端的标识分开保存。"""

from __future__ import annotations

from dataclasses import dataclass, field

from agent.permissions import PRIMARY_MODES
from agent.prompt import OUTPUT_LANGUAGES

from .client import Client, ClientError, Row, Snapshot
from .repl import THINKING_LEVELS
from .settings import AUTO_TITLE_ROUNDS_MAX, UI_SETTINGS, WORKTREE_MODES
from .tui_cells import cells, clip, paint, wrap
from .tui_editor import Editor
from .tui_turns import turns
from .web.inputs import MAX_IMAGES

_LOCAL = {
    "/help": "快捷键与命令  Ctrl+/",
    "/commands": "全部命令与技能",
    "/hotkeys": "查看快捷键  Ctrl+/",
    "/resume": "搜索并切换会话",
    "/new": "新建会话",
    "/model": "选择模型  Ctrl+L",
    "/thinking": "选择思考档位  Shift+Tab 循环",
    "/approval": "选择会话审批模式",
    "/actions": "扩展快捷动作",
    "/fork": "从助手回复建立分支",
    "/copy": "复制上一条助手回复",
    "/rewind": "回退到之前的提问  空闲时 Esc Esc",
    "/queue": "编辑、插队或移除排队消息  Ctrl+↑ 取回队尾",
    "/session": "当前会话和用量",
    "/tasks": "查看任务",
    "/lead": "进入领队 · status / promote / demote / pause / resume / group / ungroup",
    "/sessions": "列出会话编号",
    "/load": "切换到指定编号或 ID",
    "/settings": "查看或修改模型、审批、沙箱、输出语言、自动标题与自动审批",
    "/compact": "立即压缩上下文",
    "/cancel": "中止当前轮次  Esc 或 Ctrl+C",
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


@dataclass
class Panel:
    title: str
    text: str
    offset: int = 0
    page_size: int = 1

    def lines(self, width: int, limit: int) -> list[str]:
        rows = wrap(self.text, width - 2)
        self.page_size = max(1, limit)
        self.offset = min(max(0, self.offset), max(0, len(rows) - limit))
        return [paint("  " + row, "90") for row in rows[self.offset : self.offset + limit]]

    def scroll(self, key: str) -> bool:
        if key not in ("up", "down", "page-up", "page-down", "wheel-up", "wheel-down"):
            return False
        step = self.page_size if key.startswith("page-") else 1
        self.offset += -step if key.endswith("up") else step
        return True


@dataclass(frozen=True)
class Choice:
    value: str
    label: str
    detail: str = ""
    current: str = ""


def rewind_choices(messages: list[Row]) -> list[Choice]:
    """快照里的用户提问, 最新的在前; 只收带 entry_id 的轮次."""
    user_ids: set[str] = set()
    for row in messages:
        ident = row.get("entry_id")
        if row.get("role") == "user" and isinstance(ident, str) and ident:
            user_ids.add(ident)
    return [
        Choice(turn.key, turn.label)
        for turn in reversed(turns(messages))
        if turn.label and turn.key in user_ids
    ]


def rewind_prompt(messages: list[Row], entry_id: str) -> str:
    """取该条提问要放回输入框的原文正文."""
    for turn in turns(messages):
        if turn.key == entry_id:
            return turn.prompt
    return ""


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
            count = max(1, len(self.matches()))
            self.index = (max(0, self.index) - 1 if key == "up" else self.index + 1) % count
        elif key != "\n" and self.query.key(key.replace("\n", " "), []):
            self.index = 0

    def selected(self) -> Choice:
        rows = self.matches()
        if not rows or self.index < 0:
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


def reply_picker(request: Row | None) -> Picker | None:
    if not request:
        return None
    if request.get("kind") == "approval":
        choices = [Choice("/deny", "拒绝", "/deny"), Choice("/allow", "仅允许本次", "/allow")]
    else:
        options = request.get("options")
        if not isinstance(options, list) or not options:
            return None
        choices = [
            Choice(
                str(value),
                f"{i}. {value}" + (" [推荐]" if value == request.get("recommended") else ""),
            )
            for i, value in enumerate(options, 1)
        ]
    return Picker("reply", choices, index=-1)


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
    return "[领队] " + title if row.get("leader") else title


def settings_choices(output: str) -> list[Choice]:
    values = {
        line.partition(":")[0]: line.partition(":")[2].strip()
        for line in output.splitlines()
        if ":" in line
    }
    choices: list[Choice] = []
    for spec in UI_SETTINGS:
        key = spec.key
        if "tui" not in spec.surfaces or key == "provider":
            continue
        value = values.get(key, "")
        if key == "model" and values.get("provider"):
            value = f"{values['provider']}/{value}"
        current = value.partition(" (待生效: ")[2].removesuffix(")") or value
        if spec.kind == "toggle":
            current = {"开": "on", "关": "off"}.get(current, current)
        label = spec.label if key != "approval" else "会话审批模式"
        choices.append(Choice(key, label, f"{key}: {value}", current))
    return choices


def picker(client: Client, snapshot: Snapshot, command: str) -> Picker:
    session = snapshot.session_id
    choices: list[Choice] = []
    current = ""
    if command == "/settings":
        choices = settings_choices(client.start(session, command).output or "")
    elif command == "/worktree":
        choices = [Choice(mode, mode) for mode in WORKTREE_MODES]
    elif command == "/output_language":
        choices = [Choice(language, language) for language in OUTPUT_LANGUAGES]
    elif command == "/auto_title_rounds":
        choices = [Choice(str(i), str(i)) for i in range(1, AUTO_TITLE_ROUNDS_MAX + 1)]
    elif any(
        spec.kind == "toggle" and "tui" in spec.surfaces and command == "/" + spec.key
        for spec in UI_SETTINGS
    ):
        choices = [Choice("off", "关闭", "off"), Choice("on", "开启", "on")]
    elif command == "/resume":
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
    elif command == "/rewind":
        choices = rewind_choices(snapshot.messages)
    elif command == "/model":
        choices = [Choice(model, model) for model in client.models(session)]
        current = f"{snapshot.provider}/{snapshot.model}"
    elif command == "/thinking":
        choices = [Choice(level, level) for level in THINKING_LEVELS]
        current = snapshot.thinking
    elif command == "/approval":
        if snapshot.approval_locked:
            raise ClientError("审批模式已由启动配置锁定")
        current = snapshot.session_approval or snapshot.approval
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
        if snapshot.session_approval:
            parent = snapshot.workspace_approval
            if parent == "inherit":
                parent = snapshot.default_approval
            choices.insert(0, Choice("inherit", "inherit", f"继承工作区 · {parent}"))
        if current and current != "inherit" and current not in PRIMARY_MODES:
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
        choices = [
            Choice(str(item["id"]), queue_label(item), current=str(item["text"]))
            for item in snapshot.queued
        ]
    if not choices:
        raise ClientError(f"{_LOCAL[command]} · 暂无可选项")
    index = next((i for i, item in enumerate(choices) if item.value == current), 0)
    return Picker(command, choices, index=index)


def queue_label(item: Row) -> str:
    count = item.get("image_count")
    tags = (
        "".join(f"[Image #{i + 1}]" for i in range(min(count, MAX_IMAGES)))
        if isinstance(count, int)
        else ""
    )
    return " ".join(filter(None, (tags, str(item["text"]))))


def queue_actions(item: Choice) -> Picker:
    return Picker(
        "/queue",
        [Choice("edit", "编辑"), Choice("promote", "插队"), Choice("remove", "移除")],
        target=item,
    )
