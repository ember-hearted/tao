import json

import httpx
import pytest

from tao.agent.loop import Agent
from tao.ai.provider import Chat
from tao.ai.types import Message, Request
from tao.app.cli import echo
from tao.app.web import create_app
from tao.runtime.store import Store


@pytest.mark.parametrize("anthropic", [False, True])
async def test_stream(anthropic):
    def transport(req):
        if anthropic:
            assert req.url.path == "/v1/messages"
            rows = [
                dict(type="message_start", message=dict(usage=dict(input_tokens=3))),
                dict(
                    type="content_block_start",
                    index=1,
                    content_block=dict(type="tool_use", id="a", name="x"),
                ),
                dict(
                    type="content_block_delta",
                    index=1,
                    delta=dict(partial_json='{"q":1}'),
                ),
                dict(
                    type="message_delta",
                    delta=dict(stop_reason="tool_use"),
                    usage=dict(output_tokens=2),
                ),
            ]
        else:
            assert req.url.path == "/v1/chat/completions"
            rows = [
                dict(
                    choices=[
                        dict(
                            delta=dict(
                                tool_calls=[
                                    dict(
                                        index=0,
                                        id="a",
                                        function=dict(name="x", arguments='{"q":'),
                                    )
                                ]
                            )
                        )
                    ]
                ),
                dict(
                    choices=[
                        dict(
                            delta=dict(
                                tool_calls=[
                                    dict(index=0, function=dict(arguments="1}"))
                                ]
                            ),
                            finish_reason="tool_calls",
                        )
                    ]
                ),
                dict(choices=[], usage=dict(prompt_tokens=3, completion_tokens=2)),
            ]
        return httpx.Response(
            200, text="".join("data: " + json.dumps(r) + "\n\n" for r in rows)
        )

    p = Chat(
        "https://test/v1",
        "m",
        anthropic=anthropic,
        transport=httpx.MockTransport(transport),
    )
    chunks = [
        c async for c in p(Request(messages=(Message(role="user", content="x"),)))
    ]
    assert chunks[-1].calls[0].arguments == {"q": 1}
    assert chunks[-1].usage.total_tokens == 5


async def test_truncated():
    p = Chat(
        "https://test",
        "m",
        transport=httpx.MockTransport(
            lambda r: httpx.Response(200, text="data: [DONE]\n")
        ),
    )
    with pytest.raises(RuntimeError):
        async for _ in p(Request(messages=())):
            pass


async def test_web():
    s = Store()
    app = create_app(lambda sid: Agent(echo, s, sid), "test")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        path = "/sessions/a/runs"
        assert (await c.post(path, json=dict(text="hi"))).status_code == 401
        c.headers["Authorization"] = "Bearer test"
        run = (await c.post(path, json=dict(text="hi"))).json()["run"]
        url = "/runs/" + run + "/events?format=ag-ui"
        full = await c.get(url)
        assert "RUN_FINISHED" in full.text and "hi" in full.text
        partial = await c.get(url, headers={"Last-Event-ID": "2"})
        assert "RUN_STARTED" not in partial.text and "hi" in partial.text
        assert (await c.get(url + "&since=999")).status_code == 409
