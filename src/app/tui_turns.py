"""从快照还原轮次。工具 ID 只在同一步内配对, 注入内容不算用户提问。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .client import Row

_REMINDER = re.compile(r"^<system-reminder\b([^>]*)>")
_KIND = re.compile(r"""\bkind=["']([^"']+)["']""")
_INJECTIONS = (
    "source=subagent ",
    "[Background task ",
    "[后台任务 ",
    "[SCHEDULE REMINDER]",
    "[IM MESSAGE]",
    "(previous conversation summary)",
    "(branch summary)",
    "(之前的对话摘要)",
    "(分支摘要)",
)


@dataclass(frozen=True)
class Tool:
    name: str
    args: Row
    result: Row | None

    @property
    def failed(self) -> bool:
        return bool(self.result and self.result.get("is_error") and not self.result.get("stopped"))


@dataclass
class Step:
    key: str
    message: Row
    tools: list[Tool] = field(default_factory=list[Tool])

    @property
    def text(self) -> str:
        return str(self.message.get("text") or "")

    @property
    def error(self) -> str:
        if self.message.get("stopped"):
            return ""
        issue = self.message.get("issue")
        if isinstance(issue, dict) and issue.get("phase") == "failed":
            return str(issue.get("description") or issue.get("message") or "请求失败")
        return str(self.message.get("error") or ("请求失败" if self.message.get("failed") else ""))


@dataclass(frozen=True)
class Note:
    key: str
    title: str
    body: str


@dataclass
class Turn:
    key: str
    prompt: str = ""
    label: str = ""
    skill: str = ""
    before: list[Note] = field(default_factory=list[Note])
    parts: list[Step | Note] = field(default_factory=list[Step | Note])
    alignment: str = ""
    start: int | None = None
    end: int | None = None

    @property
    def steps(self) -> list[Step]:
        return [part for part in self.parts if isinstance(part, Step)]

    @property
    def answer(self) -> Step | None:
        last = next((p for p in reversed(self.parts) if isinstance(p, Step) and p.message), None)
        return last if last and last.text and not last.tools else None


def _prompt(message: Row, key: str) -> tuple[list[Note], str, str]:
    text = str(message.get("text") or "")
    if message.get("role") == "system":
        return [Note(key, "系统提示", text)], "", ""
    if text.lstrip().startswith(_INJECTIONS):
        return [Note(key, text.lstrip().partition("\n")[0], text)], "", ""
    notes: list[Note] = []
    while tag := _REMINDER.match(text.lstrip()):
        kind = _KIND.search(tag[1])
        body, close, text = text.partition("</system-reminder>")
        notes.append(Note(f"{key}:{len(notes)}", kind[1] if kind else "系统提示", body + close))
        text = text.lstrip()
    labels = [text] if text else []
    if count := message.get("image_count"):
        labels.append(f"[图片 {count} 张]")
    files = message.get("files")
    if isinstance(files, list):
        labels.extend(f"[{f['name']}]" for f in files if isinstance(f, dict) and f.get("name"))
    return notes, text, " ".join(labels) or ("" if notes else "[图片]")


def _compaction_title(row: Row) -> str:
    folded, before, after = row.get("folded"), row.get("tokens_before"), row.get("tokens_after")
    if isinstance(folded, int) and isinstance(after, int):
        return f"上下文压缩 · 已压缩 {folded} 条历史记录 · 约 {after} tokens"
    if isinstance(after, int):
        return f"上下文压缩 · 约 {after} tokens"
    if isinstance(before, int):
        return f"上下文压缩 · 约 {before} tokens"
    return "上下文压缩"


def turns(messages: list[Row]) -> list[Turn]:
    result: list[Turn] = []
    turn = Turn("root")
    i = 0
    while i < len(messages):
        row = messages[i]
        key = str(row.get("entry_id") or f"row{i}")
        i += 1
        role = row.get("role")
        stamp = row.get("timestamp")
        mail = row.get("lead_mail")
        if role == "user" and isinstance(mail, list) and mail:
            if turn.label or turn.parts or turn.before:
                result.append(turn)
            reports = [entry for entry in mail if isinstance(entry, dict)]
            if reports and reports[0].get("kind") == "mail":
                turn = Turn(
                    key,
                    before=[Note(key, "团队消息 · /lead mail", str(reports[0].get("text") or ""))],
                )
                continue
            failures = sum(entry.get("kind") == "failed" for entry in reports)
            title = f"{len(reports)} 条成员回报"
            if failures:
                title += f" · {failures} 失败"
            body = "\n".join(
                f"{'失败' if entry.get('kind') == 'failed' else '完成'} · "
                f"{entry.get('label') or entry.get('task_id')} · {entry.get('text') or ''}"
                for entry in reports
            )
            turn = Turn(key, before=[Note(key, title, body)])
            continue
        if role == "compaction":
            if turn.label or turn.parts or turn.before:
                result.append(turn)
            marker = Turn(
                key, before=[Note(key, _compaction_title(row), str(row.get("text") or ""))]
            )
            result.append(marker)
            turn = Turn(f"{key}:after")
            continue
        if role in ("system", "user"):
            notes, prompt, label = _prompt(row, key)
            if not label:
                turn.parts.extend(notes)
                continue
            if turn.label or turn.parts:
                result.append(turn)
            turn = Turn(key, prompt, label, str(row.get("skill_body") or ""), notes)
            if isinstance(stamp, int):
                turn.start = stamp
            continue
        if role == "assistant" and not turn.label and turn.parts:
            previous = turn.parts[-1]
            if (
                isinstance(previous, Step)
                and previous.text
                and not previous.tools
                and len(turn.parts) == 1
            ):
                result.append(turn)
                turn = Turn(key)
        if isinstance(stamp, int):
            turn.end = stamp
        if role == "tool":
            turn.parts.append(Step(key, {}, [Tool(str(row.get("name") or "工具"), {}, row)]))
            continue
        if role != "assistant":
            continue
        if row.get("alignment"):
            turn.alignment = str(row.get("text") or "")
            if not row.get("thinking"):
                continue
            row = {**row, "text": ""}
        step = Step(key, row)
        turn.parts.append(step)
        calls = row.get("tool_calls")
        if not isinstance(calls, list) or not calls:
            continue
        results: dict[str, Row] = {}
        while i < len(messages) and messages[i].get("role") == "tool":
            tool = messages[i]
            results[str(tool.get("tool_call_id"))] = tool
            if isinstance(end := tool.get("timestamp"), int):
                turn.end = end
            i += 1
        for call in calls:
            if isinstance(call, dict):
                args = call.get("arguments")
                step.tools.append(
                    Tool(
                        str(call.get("name") or "工具"),
                        args if isinstance(args, dict) else {},
                        results.pop(str(call.get("id")), None),
                    )
                )
        step.tools.extend(Tool(str(t.get("name") or "工具"), {}, t) for t in results.values())
    result.append(turn)
    return result
