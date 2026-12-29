"""Lark 卡片/post 渲染与流式发送测试."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import cast

import pytest

from agent.im import ImError
from ai.message import JsonValue
from app.im.lark.adapter import LarkAdapter, LarkSentMessage
from app.im.lark.card import escape_card_markdown, render_card
from app.im.lark.config import LarkConfig
from app.im.lark.errors import LarkApiError, LarkPlatformError, classify
from app.im.lark.http import HttpRequest, HttpResponse
from app.im.lark.post import render_post
from app.im.lark.stream import (
    CARD_STREAM_INTERVAL_MS,
    LarkMessageStream,
)


def test_escape_card_markdown_and_render_card() -> None:
    assert escape_card_markdown("") == ""
    assert escape_card_markdown("a < b & c") == "a &#60; b &#38; c"
    assert escape_card_markdown("`a < b & c`") == "`a < b & c`"
    fenced = "```\n<tag> &amp;\n```\n<x> &y"
    assert escape_card_markdown(fenced) == "```\n<tag> &amp;\n```\n&#60;x> &#38;y"
    tilde = "~~~py\n<x>\n~~~"
    assert escape_card_markdown(tilde) == tilde
    unmatched = "`a < b"
    assert escape_card_markdown(unmatched) == "`a &#60; b"
    assert escape_card_markdown("```bad`info\n<x>") == "```bad`info\n&#60;x>"
    assert escape_card_markdown("````\n```\n````\n<x>") == "````\n```\n````\n&#60;x>"

    card = render_card("**hi** <at id=all></at>", title="标题", template="blue")
    assert card["schema"] == "2.0"
    assert card["config"] == {"update_multi": True}
    header = cast(dict[str, JsonValue], card["header"])
    assert header["title"] == {"tag": "plain_text", "content": "标题"}
    assert header["template"] == "blue"
    body = cast(dict[str, JsonValue], card["body"])
    elements = cast(list[JsonValue], body["elements"])
    element = cast(dict[str, JsonValue], elements[0])
    assert element["tag"] == "markdown"
    assert element["content"] == "**hi** &#60;at id=all>&#60;/at>"
    assert element["element_id"] == "content"

    plain = render_card("x")
    assert "header" not in plain


def test_render_post() -> None:
    payload = render_post("**hi**", title="标题")
    assert payload == {
        "zh_cn": {
            "title": "标题",
            "content": [[{"tag": "md", "text": "**hi**"}]],
        }
    }
    assert render_post("x", locale="en_us") == {
        "en_us": {"content": [[{"tag": "md", "text": "x"}]]}
    }


class SendHttp:
    def __init__(self) -> None:
        self.requests: list[HttpRequest] = []
        self.responses: list[HttpResponse] = []

    async def send(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        if request.url.endswith("/auth/v3/tenant_access_token/internal"):
            return HttpResponse(
                200,
                {},
                json.dumps({"code": 0, "tenant_access_token": "t", "expire": 7200}).encode(),
            )
        if not self.responses:
            raise AssertionError(f"unexpected request {request.url}")
        return self.responses.pop(0)


def test_adapter_send_markdown_and_post_payloads() -> None:
    async def scenario() -> None:
        http = SendHttp()
        adapter = LarkAdapter(
            LarkConfig(app_id="cli_a", app_secret="sec"),
            lambda event: asyncio.sleep(0),
            http=http,
        )
        http.responses.extend(
            [
                HttpResponse(
                    200,
                    {},
                    json.dumps(
                        {"code": 0, "data": {"message_id": "om_1", "chat_id": "oc_1"}}
                    ).encode(),
                ),
                HttpResponse(
                    200,
                    {},
                    json.dumps({"code": 0, "data": {"message_id": "om_2"}}).encode(),
                ),
                HttpResponse(
                    200,
                    {},
                    json.dumps({"code": 0, "data": {"message_id": "om_3"}}).encode(),
                ),
            ]
        )
        sent = await adapter.send_markdown("oc_1", "**hi** <x>", title="T", uuid="u1")
        assert sent.id == "om_1"
        body = json.loads(http.requests[1].body or b"{}")
        assert body["msg_type"] == "interactive"
        card = json.loads(body["content"])
        assert card["schema"] == "2.0"
        assert card["header"]["title"]["content"] == "T"
        assert card["body"]["elements"][0]["content"] == "**hi** &#60;x>"

        post = await adapter.send_markdown(
            "oc_1",
            "**hi**",
            mode="post",
            title="P",
        )
        assert post.id == "om_2"
        post_body = json.loads(http.requests[2].body or b"{}")
        assert post_body["msg_type"] == "post"
        assert json.loads(post_body["content"]) == render_post("**hi**", title="P")

        direct = await adapter.send_post("oc_1", "plain")
        assert direct.id == "om_3"
        direct_body = json.loads(http.requests[3].body or b"{}")
        assert json.loads(direct_body["content"]) == render_post("plain")

        stream = adapter.stream_markdown("oc_1")
        assert isinstance(stream, LarkMessageStream)
        assert stream._interval == CARD_STREAM_INTERVAL_MS / 1000

    asyncio.run(scenario())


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
    def __init__(self, *, card_streaming: bool = True) -> None:
        self.config = LarkConfig(
            app_id="cli_a",
            app_secret="sec",
            card_streaming=card_streaming,
        )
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


def card_content(card: dict[str, JsonValue]) -> str:
    body = cast(dict[str, JsonValue], card["body"])
    elements = cast(list[JsonValue], body["elements"])
    return cast(str, cast(dict[str, JsonValue], elements[0])["content"])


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
    streaming: bool | None = None,
    interval_ms: int = 200,
) -> LarkMessageStream:
    return LarkMessageStream(
        cast(LarkAdapter, adapter),
        "oc_1",
        reply_to="om_parent",
        title="标题",
        streaming=streaming,
        interval_ms=interval_ms,
        clock=clock,
        sleep=clock.sleep,
    )


def test_stream_initial_and_throttled_patch_coalesces_latest() -> None:
    async def scenario() -> None:
        adapter = FakeStreamAdapter()
        clock = FakeClock()
        stream = make_stream(adapter, clock)
        stream.update("one")
        await wait_until(lambda: len(adapter.sent) == 1)
        assert card_content(adapter.sent[0][1]) == "one"
        assert adapter.sent[0][0] == "oc_1"
        assert adapter.sent[0][2] == "om_parent"
        assert stream.message_id == "om_1"

        stream.update("two")
        stream.update("three")
        final = await stream.close("four")
        assert final.id == "om_1"
        assert len(adapter.patches) == 1
        assert adapter.patches[0][0] == "om_1"
        assert card_content(adapter.patches[0][1]) == "four"
        assert clock.sleeps == [pytest.approx(0.2)]
        with pytest.raises(RuntimeError):
            stream.update("late")
        with pytest.raises(RuntimeError):
            await stream.close("again")
        assert await stream.close() == final

    asyncio.run(scenario())


def test_stream_sequential_updates_respect_interval() -> None:
    async def scenario() -> None:
        adapter = FakeStreamAdapter()
        clock = FakeClock()
        stream = make_stream(adapter, clock, interval_ms=100)
        stream.update("a")
        await wait_until(lambda: len(adapter.sent) == 1)
        clock.value += 0.15
        stream.update("b")
        await wait_until(lambda: len(adapter.patches) == 1)
        assert card_content(adapter.patches[0][1]) == "b"
        await stream.close()
        assert len(adapter.patches) == 1
        assert clock.sleeps == []

    asyncio.run(scenario())


def test_stream_buffered_mode_and_empty_close() -> None:
    async def scenario() -> None:
        adapter = FakeStreamAdapter()
        clock = FakeClock()
        buffered = make_stream(adapter, clock, streaming=False)
        buffered.update("a")
        buffered.update("b")
        await asyncio.sleep(0)
        assert adapter.sent == []
        final = await buffered.close("final")
        assert final.id == "om_1"
        assert len(adapter.sent) == 1
        assert card_content(adapter.sent[0][1]) == "final"
        assert adapter.patches == []

        empty_adapter = FakeStreamAdapter()
        empty = make_stream(empty_adapter, FakeClock())
        result = await empty.close()
        assert result.id == "om_1"
        assert card_content(empty_adapter.sent[0][1]) == ""

    asyncio.run(scenario())


def test_stream_edit_window_limit_recalls_and_resends() -> None:
    async def scenario() -> None:
        adapter = FakeStreamAdapter()
        clock = FakeClock()
        stream = make_stream(adapter, clock, interval_ms=0)
        stream.update("a")
        await wait_until(lambda: len(adapter.sent) == 1)
        adapter.fail_patches.append(LarkApiError("expired edit", code=230075, status=400))
        stream.update("b")
        await wait_until(lambda: len(adapter.sent) == 2)
        assert adapter.deleted == ["om_1"]
        assert stream.message_id == "om_2"
        assert card_content(adapter.sent[1][1]) == "b"
        final = await stream.close()
        assert final.id == "om_2"
        assert adapter.deleted == ["om_1"]

    asyncio.run(scenario())


def test_stream_patch_failure_propagates_and_delete_failure_is_ignored() -> None:
    async def scenario() -> None:
        adapter = FakeStreamAdapter()
        stream = make_stream(adapter, FakeClock(), interval_ms=0)
        stream.update("a")
        await wait_until(lambda: len(adapter.sent) == 1)
        adapter.fail_patches.append(LarkApiError("bad", code=99999, status=400))
        stream.update("b")
        with pytest.raises(LarkApiError):
            await stream.close()
        assert adapter.deleted == []

        adapter2 = FakeStreamAdapter()
        stream2 = make_stream(adapter2, FakeClock(), interval_ms=0)
        stream2.update("a")
        await wait_until(lambda: len(adapter2.sent) == 1)
        adapter2.fail_patches.append(LarkApiError("expired", code=230075, status=400))
        original_delete = adapter2.delete_message

        async def failing_delete(message_id: str) -> None:
            del message_id
            raise ImError("unavailable", "delete failed")

        adapter2.delete_message = failing_delete  # type: ignore[method-assign]
        stream2.update("b")
        final = await stream2.close()
        assert final.id == "om_2"
        adapter2.delete_message = original_delete  # type: ignore[method-assign]

    asyncio.run(scenario())
