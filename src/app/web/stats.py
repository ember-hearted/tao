"""主会话当前分支的统计。旧记录缺少计时, 不参与均值和速率。"""

from bisect import bisect_right
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

from agent.entry import MessageEntry
from agent.session import SessionBackend, SessionError, SessionStore
from ai.message import AssistantMessage, JsonValue, Message, ToolResultMessage, UserMessage


def session_stats(
    messages: Iterable[Message], context_window: int | None = None
) -> dict[str, JsonValue]:
    context_tokens = None
    follows_assistant = False
    turns = steps = 0
    llm_ms = tool_ms = first_ms = first_count = decode_ms = decode_tokens = 0
    uncached = cached = written = output = total = 0
    for message in messages:
        if isinstance(message, AssistantMessage):
            steps += 1
            usage = message.usage
            used = (
                usage.input + usage.cache_read + usage.cache_write
                or max(0, usage.total_tokens - usage.output)
                or None
            )
            # 旧会话的改写紧跟在上一条助手答复之后, 请求里没有会话上下文.
            # 空用量也不能把已经读到的上下文占用清掉.
            if used is not None and not follows_assistant:
                context_tokens = used
            follows_assistant = True
            uncached += usage.input
            cached += usage.cache_read
            written += usage.cache_write
            output += usage.output
            total += usage.total_tokens or (
                usage.input + usage.cache_read + usage.cache_write + usage.output
            )
            duration = message.duration_ms or 0
            llm_ms += duration
            first = message.first_token_ms
            if first is not None:
                first_ms += first
                first_count += 1
                if duration > first and usage.output > 0:
                    decode_ms += duration - first
                    decode_tokens += usage.output
            continue
        follows_assistant = False
        if isinstance(message, UserMessage):
            if not isinstance(message.content, str) or not message.content.lstrip().startswith(
                ("<system-reminder", "source=subagent ")
            ):
                turns += 1
        elif isinstance(message, ToolResultMessage):
            tool_ms += message.duration_ms or 0
    return {
        "context_tokens": context_tokens,
        "context_window": context_window,
        "turns": turns,
        "steps": steps,
        "llm_ms": llm_ms,
        "tool_ms": tool_ms,
        "first_token_ms": first_ms / first_count if first_count else None,
        "tokens_per_second": decode_tokens * 1000 / decode_ms if decode_ms else None,
        "input": uncached,
        "cache_read": cached,
        "cache_write": written,
        "output": output,
        "total": total,
    }


class LeadStats:
    """只缓存统计结果, 文件追加或执行区间改变后重新计算。"""

    def __init__(self, backend: SessionBackend) -> None:
        self.backend = backend
        self.cache: dict[
            tuple[str, str], tuple[float, int, list[tuple[int, int]], dict[str, JsonValue]]
        ] = {}

    def populate(
        self, state: dict[str, JsonValue], periods: dict[str, list[tuple[int, int]]]
    ) -> None:
        files = {
            str(path): (mtime, size) for mtime, _, path, size in self.backend.files(archived=None)
        }

        def usage(key: str, path: JsonValue, ident: JsonValue) -> dict[str, JsonValue] | None:
            spans = periods.get(key)
            if not spans:
                return {"total": 0, "turns": 0, "steps": 0}
            if not isinstance(path, str) or path not in files or not isinstance(ident, str):
                return None
            mtime, size = files[path]
            cached = self.cache.get((key, ident))
            if cached and cached[:3] == (mtime, size, spans):
                return cached[3].copy()
            try:
                store = SessionStore(Path(path), cwd="", backend=self.backend)
                if not store.header or store.header.id != ident:
                    return None
                starts = [start for start, _ in spans]

                def included(entry: MessageEntry) -> bool:
                    stamp = round(datetime.fromisoformat(entry.at).timestamp() * 1000)
                    index = bisect_right(starts, stamp) - 1
                    return index >= 0 and stamp <= spans[index][1]

                stats = session_stats(
                    entry.message
                    for entry in store.branch()
                    if isinstance(entry, MessageEntry) and included(entry)
                )
            except (OSError, SessionError, ValueError):
                return None
            result = {name: stats[name] for name in ("total", "turns", "steps")}
            self.cache[key, ident] = (mtime, size, spans, result)
            return result.copy()

        state["leader_usage"] = usage("", state["leader_path"], state["leader_id"])
        tasks = state["tasks"]
        if isinstance(tasks, list):
            for item in tasks:
                if isinstance(item, dict):
                    item["usage"] = usage(str(item["id"]), item["session_path"], item["session_id"])
