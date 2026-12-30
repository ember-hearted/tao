"""活动卡片渲染与 LarkActivityStream 测试."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import cast

import pytest

from ai.message import JsonValue
from app.im.lark.adapter import LarkAdapter, LarkSentMessage
from app.im.lark.card import CARD_ELEMENT_LIMIT, CARD_PAYLOAD_BYTES, render_activity_card
from app.im.lark.config import LarkConfig
from app.im.lark.errors import LarkApiError, LarkPlatformError, classify
from app.im.lark.stream import LarkActivityStream
from app.im.model import (
    ImActivity,
    ImComposition,
    ImReasoningSegment,
    ImSegment,
    ImSessionRecord,
    ImSessionStatus,
    ImTextSegment,
    ImToolSegment,
)


def make_record() -> ImSessionRecord:
    return ImSessionRecord(
        key="im:s1",
        owner="dispatcher",
        composition=ImComposition(
            agent_preset="default",
            cwd="/tmp",
            provider="faux",
            model="faux-1",
        ),
        session_id="s1",
        generation=0,
        created_at=1,
        last_active_at=1,
    )


def make_activity(
    *segments: ImSegment,
    status: ImSessionStatus = "running",
    error: str | None = None,
) -> ImActivity:
    return ImActivity(
        session=make_record(),
        turn=1,
        status=status,
        segments=tuple(segments),
        started_at=1,
        updated_at=2,
        error=error,
    )


def card_elements(card: dict[str, JsonValue]) -> list[JsonValue]:
    body = cast(dict[str, JsonValue], card["body"])
    return cast(list[JsonValue], body["elements"])


def panel_title(element: dict[str, JsonValue]) -> str:
    header = cast(dict[str, JsonValue], element["header"])
    title = cast(dict[str, JsonValue], header["title"])
    return cast(str, title["content"])


def panel_body(element: dict[str, JsonValue]) -> str:
    children = cast(list[JsonValue], element["elements"])
    child = cast(dict[str, JsonValue], children[0])
    return cast(str, child["content"])


def child_elements(element: dict[str, JsonValue]) -> list[dict[str, JsonValue]]:
    children = cast(list[JsonValue], element["elements"])
    return [cast(dict[str, JsonValue], child) for child in children]


def text_contents(value: object) -> list[str]:
    found: list[str] = []
    if isinstance(value, list):
        for item in cast(list[object], value):
            found.extend(text_contents(item))
    elif isinstance(value, dict):
        mapping = cast(dict[str, object], value)
        if mapping.get("tag") == "markdown" and isinstance(mapping.get("content"), str):
            found.append(cast(str, mapping["content"]))
        for item in mapping.values():
            found.extend(text_contents(item))
    return found


def find_panels(value: object) -> list[dict[str, JsonValue]]:
    found: list[dict[str, JsonValue]] = []
    if isinstance(value, list):
        items = cast(list[object], value)
        for item in items:
            found.extend(find_panels(item))
    elif isinstance(value, dict):
        mapping = cast(dict[str, object], value)
        if mapping.get("tag") == "collapsible_panel":
            found.append(cast(dict[str, JsonValue], mapping))
        for item in mapping.values():
            found.extend(find_panels(item))
    return found


def count_tags(value: object) -> int:
    if isinstance(value, list):
        items = cast(list[object], value)
        return sum(count_tags(item) for item in items)
    if isinstance(value, dict):
        mapping = cast(dict[str, object], value)
        return (1 if "tag" in mapping else 0) + sum(count_tags(item) for item in mapping.values())
    return 0


def collect_ids(value: object) -> list[str]:
    found: list[str] = []
    if isinstance(value, list):
        items = cast(list[object], value)
        for item in items:
            found.extend(collect_ids(item))
    elif isinstance(value, dict):
        mapping = cast(dict[str, object], value)
        element_id = mapping.get("element_id")
        if isinstance(element_id, str):
            found.append(element_id)
        for item in mapping.values():
            found.extend(collect_ids(item))
    return found


def test_render_activity_card_groups_process_and_escaping() -> None:
    activity = make_activity(
        ImReasoningSegment(text="想 <tag> &"),
        ImToolSegment(
            call_id="c1",
            name="bash",
            args='{"command": "echo ``` <x>"}',
            status="running",
        ),
        ImTextSegment(text="正文 <x> &y"),
        status="running",
    )
    card = render_activity_card(activity, title="标题")
    assert card["schema"] == "2.0"
    assert card["config"] == {"update_multi": True}
    header = cast(dict[str, JsonValue], card["header"])
    assert header["title"] == {"tag": "plain_text", "content": "标题"}
    elements = [cast(dict[str, JsonValue], item) for item in card_elements(card)]
    assert [item["tag"] for item in elements] == ["collapsible_panel", "markdown"]

    process = elements[0]
    assert process["expanded"] is False
    title = panel_title(process)
    assert "**过程**" in title
    assert "<text_tag color='blue'>进行中</text_tag>" in title
    assert "<font color='grey'>1 步 · 1 次工具" in title
    assert "echo" in title
    header_obj = cast(dict[str, JsonValue], process["header"])
    assert header_obj["vertical_align"] == "center"
    assert header_obj["icon_position"] == "left"
    assert header_obj["icon_expanded_angle"] == -180
    assert header_obj["icon"] == {
        "tag": "standard_icon",
        "token": "down-small-ccm_outlined",
        "color": "blue",
        "size": "12px 12px",
    }
    assert header_obj["background_color"] == "grey-50"
    assert process["vertical_spacing"] == "4px"
    assert process["padding"] == "2px 0px 2px 0px"

    children = child_elements(process)
    assert [child["tag"] for child in children] == [
        "markdown",
        "collapsible_panel",
        "collapsible_panel",
    ]
    assert children[0]["content"] == "<text_tag color='neutral'>Step 1</text_tag>"
    assert children[0]["text_size"] == "notation"
    reasoning = children[1]
    assert reasoning["expanded"] is False
    assert panel_title(reasoning) == ("<font color='grey'>思考过程</font> · 想 &#60;tag> &#38;")
    assert panel_body(reasoning) == "*<font color='grey'>想 &#60;tag> &#38;</font>*"
    reasoning_body = cast(dict[str, JsonValue], cast(list[JsonValue], children[1]["elements"])[0])
    assert reasoning_body["text_size"] == "notation"
    assert reasoning_body["margin"] == "0px 0px 0px 24px"
    reasoning_header = cast(dict[str, JsonValue], children[1]["header"])
    assert reasoning_header["background_color"] == "bg-white"
    assert reasoning_header["icon_position"] == "left"

    tool = children[2]
    assert tool["expanded"] is False
    tool_title = panel_title(tool)
    assert "**工具 bash**" in tool_title
    assert "<font color='blue'>运行中</font>" in tool_title
    assert "<font color='grey'>echo" in tool_title
    tool_header = cast(dict[str, JsonValue], tool["header"])
    assert tool_header["icon"]["color"] == "blue"  # type: ignore[index]
    tool_children = child_elements(tool)
    assert [child["tag"] for child in tool_children] == ["markdown"]
    detail = tool_children[0]
    assert detail["text_size"] == "notation"
    assert detail["margin"] == "0px 0px 0px 24px"
    tool_body = cast(str, detail["content"])
    assert "<font color='grey'>参数</font>" in tool_body
    assert "````" in tool_body
    assert '{"command": "echo ``` <x>"}' in tool_body
    assert "<font color='grey'>结果</font>" not in tool_body

    answer = elements[1]
    assert answer["content"] == "正文 &#60;x> &#38;y"
    ids = collect_ids(card)
    assert len(ids) == len(set(ids))


def test_render_activity_card_groups_multiple_steps_under_one_main_panel() -> None:
    segments = (
        ImReasoningSegment(text="第一段"),
        ImToolSegment(
            call_id="c1", name="read", args='{"path": "a.txt"}', status="done", result="ok"
        ),
        ImReasoningSegment(text="第二段"),
        ImToolSegment(
            call_id="c2",
            name="write",
            args='{"path": "b.txt"}',
            status="error",
            result="failed",
        ),
    )
    running = render_activity_card(make_activity(*segments, status="running"))
    elements = [cast(dict[str, JsonValue], item) for item in card_elements(running)]
    assert len(elements) == 1
    process = elements[0]
    assert process["expanded"] is False
    title = panel_title(process)
    assert "<text_tag color='blue'>进行中</text_tag>" in title
    assert "<font color='grey'>2 步 · 2 次工具" in title
    assert "write" in title
    children = child_elements(process)
    assert [child["tag"] for child in children] == [
        "markdown",
        "collapsible_panel",
        "collapsible_panel",
        "markdown",
        "collapsible_panel",
        "collapsible_panel",
    ]
    assert children[0]["content"] == "<text_tag color='neutral'>Step 1</text_tag>"
    assert children[1]["expanded"] is False
    assert panel_title(children[1]) == ("<font color='grey'>思考过程</font> · 第一段")
    assert children[2]["expanded"] is False
    read_title = panel_title(children[2])
    assert "**工具 read**" in read_title
    assert "<font color='green'>完成</font>" in read_title
    assert "<font color='grey'>a.txt</font>" in read_title
    read_body = "\n".join(text_contents(children[2]))
    assert "<font color='grey'>结果</font>" in read_body
    assert "ok" in read_body
    assert children[3]["content"] == "<text_tag color='neutral'>Step 2</text_tag>"
    assert children[4]["expanded"] is False
    assert panel_title(children[4]) == ("<font color='grey'>思考过程</font> · 第二段")
    assert children[5]["expanded"] is False
    write_title = panel_title(children[5])
    assert "**工具 write**" in write_title
    assert "<font color='red'>失败</font>" in write_title

    done = render_activity_card(make_activity(*segments, status="done"))
    done_elements = [cast(dict[str, JsonValue], item) for item in card_elements(done)]
    assert len(done_elements) == 1
    done_process = done_elements[0]
    assert done_process["expanded"] is False
    assert "<text_tag color='green'>已完成</text_tag>" in panel_title(done_process)
    assert "<font color='grey'>2 步 · 2 次工具" in panel_title(done_process)
    done_children = child_elements(done_process)
    assert done_children[2]["expanded"] is False
    assert done_children[5]["expanded"] is False


def test_render_activity_card_dynamic_fence_avoids_embedded_backticks() -> None:
    activity = make_activity(
        ImToolSegment(
            call_id="c1",
            name="bash",
            args="line\n````\nend",
            status="done",
            result="out\n```\n```\nmore",
        ),
        status="done",
    )
    card = render_activity_card(activity)
    tool = next(panel for panel in find_panels(card) if "工具 bash" in panel_title(panel))
    body = "\n".join(text_contents(tool))
    assert "`````\nline\n````\nend\n`````" in body
    assert "````\nout\n```\n```\nmore\n````" in body


def test_render_activity_card_error_fallback_and_placeholders() -> None:
    empty = render_activity_card(make_activity(status="done"))
    empty_element = cast(dict[str, JsonValue], card_elements(empty)[0])
    assert empty_element["content"] == "(无文本回复)"

    fallback = render_activity_card(
        make_activity(status="done"),
        fallback="最终 <答>",
    )
    fallback_element = cast(dict[str, JsonValue], card_elements(fallback)[0])
    assert fallback_element["content"] == "最终 &#60;答>"

    failed = render_activity_card(
        make_activity(ImTextSegment(text="部分输出"), status="error", error="boom <x>"),
    )
    failed_elements = [cast(dict[str, JsonValue], item) for item in card_elements(failed)]
    assert failed_elements[0]["content"] == "部分输出"
    assert failed_elements[-1]["tag"] == "markdown"
    error_content = cast(str, failed_elements[-1]["content"])
    assert "错误" in error_content
    assert "boom &#60;x>" in error_content


def assert_bounded_process(card: dict[str, JsonValue]) -> None:
    payload = json.dumps(card, ensure_ascii=False, separators=(",", ":")).encode()
    assert len(payload) <= CARD_PAYLOAD_BYTES
    assert count_tags(card) <= CARD_ELEMENT_LIMIT
    process = cast(dict[str, JsonValue], card_elements(card)[0])
    assert process["tag"] == "collapsible_panel"
    assert all(not panel["expanded"] for panel in find_panels(card))
    ids = collect_ids(card)
    assert len(ids) == len(set(ids))


def test_render_activity_card_folds_earlier_steps_under_element_limit() -> None:
    segments = tuple(ImReasoningSegment(text=f"reason-{i} <&") for i in range(100))
    card = render_activity_card(make_activity(*segments, ImTextSegment("最终答复")))
    assert_bounded_process(card)
    process, history, *recent = find_panels(card)
    assert "100 步" in panel_title(process)
    assert "97 步" in panel_title(history)
    assert "Step 97" in panel_body(history)
    assert "reason-96 &#60;&#38;" in panel_body(history)
    assert len(recent) == 3
    for i, panel in enumerate(recent, 97):
        assert f"reason-{i}" in panel_body(panel)
    assert text_contents(card)[-1] == "最终答复"


def test_render_activity_card_clips_detail_blocks() -> None:
    detail = "```\n" + "长" * 1000
    card = render_activity_card(
        make_activity(
            ImReasoningSegment("想" * 1000),
            ImToolSegment("id", "bash", detail, "done", "结" * 1000),
        )
    )
    assert_bounded_process(card)
    _, thought, tool = find_panels(card)
    assert "想" * 600 in panel_body(thought) and "想" * 601 not in panel_body(thought)
    assert "省略" in panel_body(thought)
    body = panel_body(tool)
    assert body.count("````") == 2
    assert body.rindex("````") < body.index("省略")
    assert body.count("省略") == 2
    assert "结" * 600 + "`" in body


def test_render_activity_card_keeps_panels_for_long_runs() -> None:
    segments: list[ImSegment] = []
    for i in range(40):
        segments.append(ImReasoningSegment("推理" * 1000))
        segments.append(ImToolSegment(str(i), "read", "参" * 900, "done", "出" * 900))
    for n in range(1, len(segments) + 1):
        card = render_activity_card(make_activity(*segments[:n]))
        assert_bounded_process(card)
        assert len(find_panels(card)) >= 2
    tools = [ImToolSegment(str(i), "read", str(i), "done", "结" * 900) for i in range(150)]
    for answer in ("答案" * 2000, "答案" * 10000):
        card = render_activity_card(make_activity(*tools, ImTextSegment(answer), status="done"))
        assert_bounded_process(card)
        assert "150 次工具" in panel_title(find_panels(card)[0])
        assert text_contents(card)[-1].startswith("答案" * 2000)
        if len(answer) == 4000:
            assert "149" in panel_body(find_panels(card)[-1])


def test_render_activity_card_truncates_largest_markdown_under_byte_limit() -> None:
    huge = "A" * 40_000
    activity = make_activity(ImTextSegment(text=huge), status="done")
    card = render_activity_card(activity)
    payload = json.dumps(card, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert len(payload) <= CARD_PAYLOAD_BYTES
    element = cast(dict[str, JsonValue], card_elements(card)[0])
    content = cast(str, element["content"])
    assert content
    assert content.startswith("AAA")
    assert content.endswith("…")

    two = make_activity(
        ImTextSegment(text="B" * 25_000),
        ImTextSegment(text="C" * 25_000),
        status="done",
    )
    two_card = render_activity_card(two)
    two_payload = json.dumps(two_card, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert len(two_payload) <= CARD_PAYLOAD_BYTES
    two_elements = [cast(dict[str, JsonValue], item) for item in card_elements(two_card)]
    assert any(isinstance(item.get("content"), str) and item["content"] for item in two_elements)


class FakeClock:
    def __init__(self) -> None:
        self.value = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.value

    async def sleep(self, duration: float) -> None:
        self.sleeps.append(duration)
        self.value += duration
        await asyncio.sleep(0)


class FakeStreamAdapter:
    def __init__(self) -> None:
        self.config = LarkConfig(app_id="cli_a", app_secret="sec")
        self.sent: list[tuple[str, dict[str, JsonValue], str | None]] = []
        self.patches: list[tuple[str, dict[str, JsonValue]]] = []
        self.deleted: list[str] = []
        self.fail_patches: list[Exception] = []
        self._next = 0

    async def send_card(
        self,
        chat_id: str,
        card: dict[str, JsonValue],
        *,
        reply_to: str | None = None,
        uuid: str | None = None,
    ) -> LarkSentMessage:
        del uuid
        self._next += 1
        message_id = f"om_{self._next}"
        self.sent.append((chat_id, card, reply_to))
        return LarkSentMessage(id=message_id, chat_id=chat_id, time=0, raw={})

    async def patch_card(self, message_id: str, card: dict[str, JsonValue]) -> None:
        if self.fail_patches:
            raise self.fail_patches.pop(0)
        self.patches.append((message_id, card))

    async def delete_message(self, message_id: str) -> None:
        self.deleted.append(message_id)

    @staticmethod
    def classify(error: BaseException) -> LarkPlatformError:
        return classify(error)


async def wait_until(predicate: Callable[[], bool], timeout: float = 1.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition did not become true")
        await asyncio.sleep(0.005)


def make_stream(
    adapter: FakeStreamAdapter,
    clock: FakeClock,
    *,
    interval_ms: int = 0,
) -> LarkActivityStream:
    return LarkActivityStream(
        cast(LarkAdapter, adapter),
        "oc_1",
        reply_to="om_parent",
        title="标题",
        interval_ms=interval_ms,
        clock=clock,
        sleep=clock.sleep,
    )


def test_activity_stream_close_without_activity_renders_message_card() -> None:
    async def scenario() -> None:
        adapter = FakeStreamAdapter()
        stream = make_stream(adapter, FakeClock())
        final = await stream.close("只有文字")
        assert final.id == "om_1"
        card = adapter.sent[0][1]
        assert adapter.sent[0][0] == "oc_1"
        assert adapter.sent[0][2] == "om_parent"
        header = cast(dict[str, JsonValue], card["header"])
        assert header["title"] == {"tag": "plain_text", "content": "标题"}
        element = cast(dict[str, JsonValue], card_elements(card)[0])
        assert element["content"] == "只有文字"

        empty_adapter = FakeStreamAdapter()
        empty = make_stream(empty_adapter, FakeClock())
        await empty.close()
        empty_element = cast(dict[str, JsonValue], card_elements(empty_adapter.sent[0][1])[0])
        assert empty_element["content"] == "(无文本回复)"

    asyncio.run(scenario())


def test_activity_stream_patches_and_close_renders_activity_card() -> None:
    async def scenario() -> None:
        adapter = FakeStreamAdapter()
        clock = FakeClock()
        stream = make_stream(adapter, clock, interval_ms=200)
        stream.update(make_activity(ImReasoningSegment(text="想"), status="running"))
        await wait_until(lambda: len(adapter.sent) == 1)
        first = cast(dict[str, JsonValue], card_elements(adapter.sent[0][1])[0])
        assert first["tag"] == "collapsible_panel"
        assert first["expanded"] is False
        assert stream.message_id == "om_1"

        done = make_activity(
            ImReasoningSegment(text="想"),
            ImTextSegment(text="答案"),
            status="done",
        )
        stream.update(done)
        await wait_until(lambda: len(adapter.patches) == 1)
        assert adapter.patches[0][0] == "om_1"
        patched = [
            cast(dict[str, JsonValue], item) for item in card_elements(adapter.patches[0][1])
        ]
        assert patched[0]["expanded"] is False
        assert patched[1]["content"] == "答案"
        final = await stream.close("答案")
        assert final.id == "om_1"
        assert len(adapter.patches) == 1
        assert clock.sleeps == [pytest.approx(0.2)]

    asyncio.run(scenario())


def test_activity_stream_continues_below_question_even_when_old_patch_fails() -> None:
    async def scenario() -> None:
        adapter = FakeStreamAdapter()
        stream = make_stream(adapter, FakeClock())
        stream.update(make_activity(ImToolSegment("q", "ask_user", "{}")))
        await wait_until(lambda: len(adapter.sent) == 1)
        adapter.fail_patches.append(ConnectionError("old message unavailable"))
        answered = ImToolSegment("q", "ask_user", "{}", "done", "User answer: 甲")
        stream.update(make_activity(answered))
        await wait_until(lambda: len(adapter.sent) == 2)
        stream.update(make_activity(answered, ImTextSegment("继续输出"), status="done"))
        final = await stream.close("继续输出")
        assert final.id == "om_2"
        assert len(adapter.sent) == 2
        assert [mid for mid, _ in adapter.patches] == ["om_2"]
        assert text_contents(adapter.patches[-1][1]) == ["继续输出"]

    asyncio.run(scenario())


@pytest.mark.parametrize("streaming", [True, False])
def test_first_publish_after_answer_does_not_duplicate_reply(streaming: bool) -> None:
    async def scenario() -> None:
        adapter = FakeStreamAdapter()
        stream = LarkActivityStream(cast(LarkAdapter, adapter), "oc_1", streaming=streaming)
        stream.update(
            make_activity(
                ImToolSegment("q", "ask_user", "{}", "done", "User answer: 甲"),
                ImTextSegment("继续输出"),
                status="done",
            )
        )
        await stream.close("继续输出")
        assert len(adapter.sent) == 1
        assert text_contents(adapter.sent[0][1])[-1] == "继续输出"
        assert not adapter.patches

    asyncio.run(scenario())


def test_activity_stream_close_renders_error_and_fallback() -> None:
    async def scenario() -> None:
        adapter = FakeStreamAdapter()
        stream = make_stream(adapter, FakeClock())
        stream.update(make_activity(status="running"))
        await wait_until(lambda: len(adapter.sent) == 1)
        stream.update(make_activity(status="error", error="失败 <原因>"))
        await wait_until(lambda: len(adapter.patches) == 1)
        final = await stream.close("已失败")
        assert final.id == "om_1"
        raw = json.dumps(adapter.patches[0][1], ensure_ascii=False)
        assert "失败 &#60;原因>" in raw
        assert "错误" in raw

    asyncio.run(scenario())


def test_activity_stream_edit_window_limit_recalls_and_resends() -> None:
    async def scenario() -> None:
        adapter = FakeStreamAdapter()
        stream = make_stream(adapter, FakeClock())
        stream.update(make_activity(ImReasoningSegment(text="一"), status="running"))
        await wait_until(lambda: len(adapter.sent) == 1)
        adapter.fail_patches.append(LarkApiError("expired edit", code=230075, status=400))
        stream.update(make_activity(ImReasoningSegment(text="二"), status="running"))
        await wait_until(lambda: len(adapter.sent) == 2)
        assert adapter.deleted == ["om_1"]
        assert stream.message_id == "om_2"
        final = await stream.close()
        assert final.id == "om_2"

    asyncio.run(scenario())


def test_render_activity_card_never_expands_panels() -> None:
    for status in ("running", "done", "cancelled", "error"):
        activity = make_activity(
            ImReasoningSegment(text="想"),
            ImToolSegment(call_id="c1", name="bash", args='{"command": "ls"}', status="running"),
            ImToolSegment(call_id="c2", name="read", args='{"path": "a"}', status="done"),
            ImToolSegment(call_id="c3", name="write", args='{"path": "b"}', status="error"),
            ImTextSegment(text="答案"),
            status=status,
        )
        card = render_activity_card(activity)
        panels = find_panels(card)
        assert panels
        assert all(panel["expanded"] is False for panel in panels)
        assert '"expanded":true' not in json.dumps(card, separators=(",", ":"))


def test_render_activity_card_preview_skips_reasoning_segments() -> None:
    only_reasoning = make_activity(
        ImReasoningSegment(text="Let me check the file first."),
        ImTextSegment(text="答案"),
        status="done",
    )
    card = render_activity_card(only_reasoning)
    process = cast(dict[str, JsonValue], card_elements(card)[0])
    title = panel_title(process)
    assert "Let me" not in title
    assert "1 步" in title

    mixed = make_activity(
        ImReasoningSegment(text="Step one thinking."),
        ImTextSegment(text="中间正文"),
        ImReasoningSegment(text="Actually I will read it."),
        ImTextSegment(text="答案"),
        status="done",
    )
    mixed_card = render_activity_card(mixed)
    mixed_title = panel_title(cast(dict[str, JsonValue], card_elements(mixed_card)[0]))
    assert "中间正文" in mixed_title
    assert "Actually" not in mixed_title
    assert "Step one" not in mixed_title
