"""主会话当前分支的统计。旧记录缺少计时, 不参与均值和速率。"""

from collections.abc import Iterable

from ai.message import AssistantMessage, JsonValue, Message, ToolResultMessage, UserMessage


def session_stats(
    messages: Iterable[Message], context_window: int | None = None
) -> dict[str, JsonValue]:
    context_tokens = None
    turns = steps = 0
    llm_ms = tool_ms = first_ms = first_count = decode_ms = decode_tokens = 0
    uncached = cached = written = output = total = 0
    for message in messages:
        if isinstance(message, UserMessage):
            if not isinstance(message.content, str) or not message.content.lstrip().startswith(
                ("<system-reminder", "source=subagent ")
            ):
                turns += 1
        elif isinstance(message, ToolResultMessage):
            tool_ms += message.duration_ms or 0
        elif isinstance(message, AssistantMessage):
            steps += 1
            usage = message.usage
            context_tokens = (
                usage.input + usage.cache_read + usage.cache_write
                or max(0, usage.total_tokens - usage.output)
                or None
            )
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
