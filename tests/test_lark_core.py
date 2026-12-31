"""Lark 配置、错误分类、token 与 REST 客户端测试."""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request
from email.message import Message
from typing import cast
from unittest.mock import patch

import pytest

from agent.im import ImError
from ai.message import JsonValue
from app.im.lark.client import LarkApi
from app.im.lark.config import LarkConfig, LarkWsConfig, resolve_base_url
from app.im.lark.errors import (
    EXPIRED_EDIT_WINDOW,
    LarkApiError,
    LarkPlatformError,
    classify,
    rule_for,
)
from app.im.lark.http import (
    HttpRequest,
    HttpResponse,
    UrllibLarkHttp,
    cast_json,
    header,
    parse_json_body,
)
from app.im.lark.token import AccessToken


class Clock:
    def __init__(self, value: int = 1_000_000) -> None:
        self.value = value

    def __call__(self) -> int:
        return self.value

    def advance(self, ms: int) -> None:
        self.value += ms


class FakeHttp:
    def __init__(self, responses: list[HttpResponse | Exception] | None = None) -> None:
        self.responses = list(responses or [])
        self.requests: list[HttpRequest] = []

    async def send(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        if not self.responses:
            raise AssertionError("unexpected HTTP request")
        next_response = self.responses.pop(0)
        if isinstance(next_response, Exception):
            raise next_response
        return next_response


class Poster:
    def __init__(self, responses: list[JsonValue | Exception]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, dict[str, JsonValue]]] = []

    async def __call__(self, url: str, payload: dict[str, JsonValue]) -> JsonValue:
        self.calls.append((url, payload))
        await asyncio.sleep(0)
        if not self.responses:
            raise AssertionError("unexpected token request")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def response(
    status: int,
    payload: JsonValue,
    headers: dict[str, str] | None = None,
) -> HttpResponse:
    body = payload.encode() if isinstance(payload, str) else json.dumps(payload).encode()
    return HttpResponse(status=status, headers=headers or {}, body=body)


def test_config_defaults_and_validation() -> None:
    config = LarkConfig(app_id="cli_a", app_secret="sec")
    assert config.platform == "feishu"
    assert config.bot_id == "lark:cli_a"
    assert config.ws == LarkWsConfig()
    assert resolve_base_url(config) == "https://open.feishu.cn/open-apis/"
    lark = LarkConfig(
        app_id="cli_b",
        app_secret="sec",
        platform="lark",
        base_url="https://example.test/open-apis",
    )
    assert resolve_base_url(lark) == "https://example.test/open-apis/"
    with pytest.raises(ImError):
        LarkConfig(app_id=" ", app_secret="sec")
    with pytest.raises(ImError):
        LarkConfig(app_id="cli", app_secret="")
    with pytest.raises(ImError):
        LarkConfig(app_id="cli", app_secret="sec", platform="bad")  # type: ignore[arg-type]
    with pytest.raises(ImError):
        LarkConfig(app_id="cli", app_secret="sec", callback_answer_ms=2501)
    with pytest.raises(ImError):
        LarkConfig(app_id="cli", app_secret="sec", base_url="ftp://x")
    with pytest.raises(ImError):
        LarkWsConfig(max_frame_bytes=0)


def test_error_classification_covers_platform_taxonomy() -> None:
    api = LarkApiError("rate", code=230020, status=400)
    classified = classify(api)
    assert classified.kind == "rate-limit"
    assert classified.published == "no"
    assert classified.code == 230020
    assert classify(classified) is classified
    edit = classify(LarkApiError("edit", code=EXPIRED_EDIT_WINDOW, status=400))
    assert edit.kind == "limit"
    assert rule_for(230035) is not None
    assert rule_for(230035).kind == "permission"  # type: ignore[union-attr]
    assert rule_for(1) is None

    unknown = classify(LarkApiError("boom", code=99999, status=400))
    assert unknown.kind == "invalid"
    assert "(99999)" in unknown.message
    status_only = classify(LarkApiError("limited", status=429, retry_after_ms=1500))
    assert status_only.kind == "rate-limit"
    assert status_only.retry_after_ms == 1500
    assert status_only.published == "no"
    server = classify(LarkApiError("down", status=503))
    assert server.kind == "retryable"
    assert server.published == "unknown"
    transport = classify(LarkApiError("offline"))
    assert transport.kind == "retryable"
    assert transport.published == "unknown"
    assert classify(OSError("offline")).kind == "retryable"
    assert classify(ValueError("weird")).kind == "retryable"
    cancelled = classify(asyncio.CancelledError())
    assert cancelled.kind == "fatal"
    explicit = classify(LarkApiError("no", status=500, published="no"))
    assert explicit.published == "no"
    with_attr = RuntimeError("x")
    with_attr.published = "no"  # type: ignore[attr-defined]
    assert classify(with_attr).published == "no"
    not_found = classify(LarkApiError("gone", status=404))
    assert not_found.kind == "not-found"
    forbidden = classify(LarkApiError("no", status=403))
    assert forbidden.kind == "permission"
    generic_4xx = classify(LarkApiError("bad", status=400))
    assert generic_4xx.kind == "invalid"


def test_http_helpers_and_urllib_transport() -> None:
    assert parse_json_body("") is None
    assert parse_json_body("{bad") == "{bad"
    assert parse_json_body('{"a": [1, true, null]}') == {"a": [1, True, None]}
    assert cast_json({1: "x", "ok": (2, 3)}) == {"ok": "(2, 3)"}
    assert header({"Retry-After": "3"}, "retry-after") == "3"
    assert header({}, "x") is None
    assert HttpResponse(200, {}, b"hi").text() == "hi"

    class FakeUrlResponse:
        status = 200
        headers = Message()

        def __enter__(self) -> FakeUrlResponse:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self) -> bytes:
            return b'{"ok": true}'

    request = HttpRequest("GET", "https://example.test/x", {"A": "b"})
    with patch(
        "app.im.lark.http.open_request",
        return_value=FakeUrlResponse(),
    ) as open_request:
        result = asyncio.run(UrllibLarkHttp().send(request))
    assert result.status == 200
    assert result.body == b'{"ok": true}'
    assert open_request.call_args.args[0].get_method() == "GET"
    assert open_request.call_args.kwargs["setting"] == ""

    error = urllib.error.HTTPError(
        request.url,
        429,
        "limited",
        {"Retry-After": "1"},  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
    )
    error.read = lambda: b'{"code": 1}'  # type: ignore[method-assign]
    with patch("app.im.lark.http.open_request", side_effect=error):
        failed = asyncio.run(UrllibLarkHttp(proxy="http://proxy:8080").send(request))
    assert failed.status == 429
    assert failed.body == b'{"code": 1}'


def test_token_cache_refresh_singleflight_and_failure_fallback() -> None:
    clock = Clock()

    async def scenario() -> None:
        poster = Poster([{"code": 0, "tenant_access_token": "t1", "expire": "7200"}])
        token = AccessToken(
            app_id="cli",
            app_secret="sec",
            base_url="https://example.test/open-apis",
            post=poster,
            now=clock,
        )
        assert token.token is None and token.expires_at is None
        values = await asyncio.gather(*(token.get() for _ in range(5)))
        assert values == ["t1"] * 5
        assert len(poster.calls) == 1
        assert poster.calls[0][0].endswith("/auth/v3/tenant_access_token/internal")
        assert poster.calls[0][1] == {"app_id": "cli", "app_secret": "sec"}
        assert token.expires_at == clock() + 7_200_000

        await token.get()
        assert len(poster.calls) == 1

        clock.advance(7_200_000 - 30 * 60_000)
        poster.responses.append(LarkApiError("down"))
        assert await token.get() == "t1"
        assert len(poster.calls) == 2

        token.invalidate()
        assert token.token is None
        poster.responses.append(LarkApiError("bad creds", code=10003, status=400))
        with pytest.raises(LarkApiError) as excinfo:
            await token.get()
        assert excinfo.value.published == "no"

        poster.responses.append({"code": 10003, "msg": "bad"})
        with pytest.raises(LarkApiError) as excinfo:
            await token.get()
        assert excinfo.value.code == 10003
        assert excinfo.value.status == 200

        poster.responses.append({"code": 0})
        with pytest.raises(LarkPlatformError) as excinfo:
            await token.get()
        assert excinfo.value.kind == "retryable"
        assert excinfo.value.code == "invalid-token-response"

        poster.responses.append({"code": 0, "tenant_access_token": "t2", "expire": "bad"})
        assert await token.get() == "t2"
        assert token.expires_at == clock() + 7_200_000

        token.invalidate()
        poster.responses.append({"code": 0, "tenant_access_token": "t3", "expire": -5})
        assert await token.get() == "t3"

        token.invalidate()
        poster.responses.append(RuntimeError("network"))
        with pytest.raises(LarkPlatformError) as excinfo:
            await token.get()
        assert excinfo.value.published == "no"

    asyncio.run(scenario())


def test_token_live_fallback_on_missing_token() -> None:
    clock = Clock()

    async def scenario() -> None:
        poster = Poster(
            [
                {"code": 0, "tenant_access_token": "t1", "expire": 7200},
                {"code": 0},
                {"code": 0, "tenant_access_token": "t2", "expire": 7200},
            ]
        )
        token = AccessToken(
            app_id="cli",
            app_secret="sec",
            base_url="https://example.test/",
            post=poster,
            refresh_before_ms=1_000,
            now=clock,
        )
        assert await token.get() == "t1"
        clock.advance(7_200_000 - 500)
        assert await token.get() == "t1"
        assert len(poster.calls) == 2
        assert await token.get() == "t2"
        assert len(poster.calls) == 3

    asyncio.run(scenario())


def _api(responses: list[HttpResponse | Exception]) -> tuple[LarkApi, FakeHttp, list[str]]:
    http = FakeHttp(responses)
    tokens: list[str] = []

    async def get_token() -> str:
        tokens.append("t")
        return "tenant-token"

    api = LarkApi(http=http, base_url="https://example.test/open-apis", token=get_token)
    return api, http, tokens


def test_client_bot_info_messages_chat_and_queries() -> None:
    api, http, tokens = _api(
        [
            response(200, {"code": 0, "bot": {"open_id": "ou_bot", "app_name": "A"}}),
            response(200, {"code": 0, "data": {"message_id": "om_1"}}),
            response(200, {"code": 0, "data": {"message_id": "om_2"}}),
            response(200, {"code": 0}),
            response(200, {"code": 0}),
            response(200, {"code": 0}),
            response(200, {"code": 0, "data": {"items": [{"message_id": "om_1"}]}}),
            response(200, {"code": 0, "data": {"items": [], "has_more": False}}),
            response(200, {"code": 0, "data": {"chat_id": "oc_1", "chat_mode": "group"}}),
            response(200, {"code": 0, "data": {"items": [{"member_id": "ou_1"}]}}),
            response(200, {"code": 0}),
            response(200, {"code": 0, "data": {"items": []}}),
        ]
    )

    async def scenario() -> None:
        assert (await api.get_bot_info())["open_id"] == "ou_bot"
        created = await api.create_message(
            "chat_id",
            {"receive_id": "oc_1", "msg_type": "text", "content": '{"text":"hi"}'},
        )
        assert created["message_id"] == "om_1"
        replied = await api.reply_message(
            "om_1",
            {"msg_type": "text", "content": '{"text":"hi"}'},
        )
        assert replied["message_id"] == "om_2"
        await api.update_message("om_1", {"msg_type": "text", "content": '{"text":"u"}'})
        await api.patch_message("om_1", '{"schema":"2.0"}')
        await api.delete_message("om_1")
        assert await api.get_message("om_1", query={"card_msg_content_type": None}) == [
            {"message_id": "om_1"}
        ]
        page = await api.list_messages(
            query={"container_id_type": "chat", "container_id": "oc_1", "page_size": 20}
        )
        assert page["has_more"] is False
        chat = await api.get_chat("oc_1")
        assert chat["chat_id"] == "oc_1"
        members = await api.get_chat_members(
            "oc_1",
            query={"page_size": 100, "page_token": None},
        )
        assert cast(list[JsonValue], members["items"])[0] == {"member_id": "ou_1"}
        await api.create_reaction("om_1", "THUMBSUP")
        reactions = await api.list_reactions("om_1", query={"reaction_type": None})
        assert reactions["items"] == []

    asyncio.run(scenario())
    assert len(tokens) == len(http.requests)
    first = http.requests[0]
    assert first.method == "GET"
    assert first.url == "https://example.test/open-apis/bot/v3/info"
    assert first.headers["Authorization"] == "Bearer tenant-token"
    assert http.requests[1].url.endswith("/im/v1/messages?receive_id_type=chat_id")
    assert json.loads(http.requests[1].body or b"{}")["msg_type"] == "text"
    assert http.requests[1].headers["Content-Type"].startswith("application/json")
    assert http.requests[2].url.endswith("/im/v1/messages/om_1/reply")
    assert http.requests[3].method == "PUT"
    assert http.requests[4].method == "PATCH"
    assert json.loads(http.requests[4].body or b"{}") == {"content": '{"schema":"2.0"}'}
    assert http.requests[5].method == "DELETE"
    assert "card_msg_content_type" not in http.requests[6].url
    assert "page_token" not in http.requests[9].url
    assert json.loads(http.requests[10].body or b"{}") == {
        "reaction_type": {"emoji_type": "THUMBSUP"}
    }


def test_client_error_envelopes_and_retry_after() -> None:
    api, http, _ = _api(
        [
            response(400, {"code": 230020, "msg": "rate"}, {"Retry-After": "2"}),
            response(200, {"code": 99991672, "msg": "scope"}),
            response(200, {"code": 0}),
            response(200, {"code": 0}),
            response(500, "oops"),
            response(200, {"code": 0, "data": {"message_id": ""}}),
            response(200, {"code": 0, "data": {"items": "bad"}}),
            RuntimeError("transport down"),
        ]
    )

    async def scenario() -> None:
        with pytest.raises(LarkApiError) as excinfo:
            await api.get_bot_info()
        assert excinfo.value.code == 230020
        assert excinfo.value.status == 400
        assert excinfo.value.retry_after_ms == 2000
        with pytest.raises(LarkApiError) as excinfo:
            await api.get_bot_info()
        assert excinfo.value.code == 99991672
        assert excinfo.value.status == 200
        with pytest.raises(LarkApiError) as excinfo:
            await api.create_message("chat_id", {})
        assert excinfo.value.status == 200
        with pytest.raises(LarkApiError) as excinfo:
            await api.answer("GET", "/empty")
        assert excinfo.value.published == "unknown"
        with pytest.raises(LarkApiError) as excinfo:
            await api.get_bot_info()
        assert excinfo.value.code is None
        assert excinfo.value.status == 500
        with pytest.raises(LarkApiError) as excinfo:
            await api.create_message("chat_id", {"message_id": " "})
        assert "message id" in str(excinfo.value)
        assert await api.get_message("om") == []
        with pytest.raises(LarkApiError) as excinfo:
            await api.get_bot_info()
        assert excinfo.value.code is None and excinfo.value.status is None
        assert isinstance(excinfo.value.__cause__, RuntimeError)

    asyncio.run(scenario())
    assert http.requests[0].headers["Authorization"] == "Bearer tenant-token"


def test_client_resource_download_and_uploads() -> None:
    api, http, _ = _api(
        [
            HttpResponse(200, {"Content-Type": "image/png"}, b"PNGDATA"),
            HttpResponse(
                404,
                {},
                json.dumps({"code": 234001, "msg": "missing"}).encode(),
            ),
            response(200, {"code": 0, "data": {"image_key": "img_key"}}),
            response(200, {"code": 0, "data": {"file_key": "file_key"}}),
            response(200, {"code": 0, "data": {}}),
            response(200, {"code": 0, "data": {}}),
        ]
    )

    async def scenario() -> None:
        resource = await api.get_resource("om_1", "img_key", "image")
        assert resource.data == b"PNGDATA" and resource.mime == "image/png"
        with pytest.raises(LarkApiError) as excinfo:
            await api.get_image("missing")
        assert excinfo.value.code == 234001 and excinfo.value.status == 404
        image_key = await api.upload_image(b"IMG", 'a"b.png', "image/png")
        assert image_key == "img_key"
        file_key = await api.upload_file(b"FILE", "文档.pdf", "pdf", duration=1200)
        assert file_key == "file_key"
        with pytest.raises(LarkApiError):
            await api.upload_image(b"IMG", "x.png")
        with pytest.raises(LarkApiError):
            await api.upload_file(b"FILE", "x.pdf", "pdf")

    asyncio.run(scenario())
    upload_image_request = http.requests[2]
    assert upload_image_request.method == "POST"
    assert upload_image_request.url.endswith("/im/v1/images")
    assert upload_image_request.headers["Content-Type"].startswith("multipart/form-data; boundary=")
    body = upload_image_request.body or b""
    assert b'name="image_type"' in body and b"message" in body
    assert b'filename="a_b.png"' in body and b"IMG" in body
    upload_file_request = http.requests[3]
    assert upload_file_request.url.endswith("/im/v1/files")
    file_body = upload_file_request.body or b""
    assert b'name="file_type"' in file_body and b"pdf" in file_body
    assert b'name="duration"' in file_body and b"1200" in file_body
    assert "文档.pdf".encode() in file_body
    assert http.requests[0].url.endswith("/im/v1/messages/om_1/resources/img_key?type=image")


def test_client_resolve_and_custom_authorization() -> None:
    http = FakeHttp([response(200, {"code": 0, "data": {"ok": True}})])

    async def get_token() -> str:
        return "tok"

    api = LarkApi(
        http=http,
        base_url="https://example.test/open-apis",
        token=get_token,
        authorize=lambda value: f"Token {value}",
    )
    assert api.resolve("https://other.test/x") == "https://other.test/x"
    assert api.resolve("/a/b") == "https://example.test/open-apis/a/b"

    async def scenario() -> None:
        payload = await api.answer("GET", "/x", params={"a": "1", "skip": None})
        assert payload == {"ok": True}

    asyncio.run(scenario())
    assert http.requests[0].url == "https://example.test/open-apis/x?a=1"
    assert http.requests[0].headers["Authorization"] == "Token tok"


def test_http_error_response_headers_from_lowercase_key() -> None:
    resp = HttpResponse(429, {"retry-after": "1"}, b"{}")
    assert header(resp.headers, "Retry-After") == "1"
