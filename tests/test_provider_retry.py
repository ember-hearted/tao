from __future__ import annotations

from collections.abc import Iterator
from http.client import IncompleteRead
from ssl import SSLCertVerificationError
from threading import Event
from unittest.mock import MagicMock, patch
from urllib.error import URLError

import pytest

from ai.providers.config import ModelInfo, ProviderConfig, ProviderError
from ai.providers.openai import OpenAIChatStream
from ai.stream import RunIssue, StreamDone, StreamRequest, TextDelta


class Response:
    status = 200
    headers = None

    def __init__(self, *lines: bytes, reset: bool = False) -> None:
        self.lines = lines
        self.reset = reset

    def __enter__(self) -> Response:
        return self

    def __exit__(self, *args: object) -> None:
        pass

    def __iter__(self) -> Iterator[bytes]:
        yield from self.lines
        if self.reset:
            raise ConnectionResetError("secret")


def provider(sleeps: list[float] | None = None) -> OpenAIChatStream:
    model = ModelInfo(id="m", context_window=8000, max_output=100)
    config = ProviderConfig(
        id="test", protocol="openai", base_url="https://invalid", key_env=None, models=(model,)
    )
    if sleeps is None:
        return OpenAIChatStream(config=config, model=model)
    return OpenAIChatStream(
        config=config, model=model, api_key="sk-secret", jitter=lambda: 0, sleep=sleeps.append
    )


@pytest.fixture
def http() -> Iterator[MagicMock]:
    with patch("ai.providers._shared.urlopen") as mock:
        yield mock


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (ConnectionResetError("secret"), "TRANSPORT"),
        (TimeoutError("secret"), "TIMEOUT"),
        (URLError(TimeoutError("secret")), "TIMEOUT"),
        (URLError("secret"), "TRANSPORT"),
        (IncompleteRead(b"secret"), "TRANSPORT"),
        (Response(b": ping\n"), "TRANSPORT"),
        (Response(b"data: [DONE]\n"), "EMPTY_RESPONSE"),
        (Response(reset=True), "TRANSPORT"),
    ],
)
def test_recover_before_output(http: MagicMock, failure: object, code: str) -> None:
    http.side_effect = [
        failure,
        Response(b'data: {"choices":[{"delta":{"content":"ok"}}]}\n', b"data: [DONE]\n"),
    ]
    sleeps: list[float] = []
    stream = provider(sleeps)(StreamRequest(messages=[], tools=[]))
    issue = next(stream)
    assert isinstance(issue, RunIssue) and issue.phase == "retrying" and issue.code == code
    assert (issue.attempt, issue.max_retries, issue.delay_ms) == (1, 3, 500)
    assert "secret" not in repr(issue) and not sleeps
    done = list(stream)[-1]
    assert isinstance(done, StreamDone) and done.content == "ok"
    assert sleeps == [0.5] and http.call_count == 2


@pytest.mark.parametrize("reset", [True, False])
@pytest.mark.parametrize(
    "delta",
    [
        b'{"content":"sk-"}',
        b'{"reasoning_content":"sk-"}',
        b'{"tool_calls":[{"id":"x"}]}',
        b'{"content":"ok"}',
    ],
)
def test_retry_after_raw_delta(http: MagicMock, delta: bytes, reset: bool) -> None:
    http.side_effect = [
        Response(b'data: {"choices":[{"delta":' + delta + b"}]}\n", reset=reset),
        Response(
            'data: {"choices":[{"delta":{"content":"重试成功"}}]}\n'.encode(),
            b"data: [DONE]\n",
        ),
    ]
    sleeps: list[float] = []
    chunks = list(provider(sleeps)(StreamRequest(messages=[], tools=[])))
    issue = next(chunk for chunk in chunks if isinstance(chunk, RunIssue))
    assert (issue.phase, issue.code, issue.attempt) == ("retrying", "TRANSPORT", 1)
    assert "secret" not in repr(issue)
    done = chunks[-1]
    assert isinstance(done, StreamDone) and done.content == "重试成功"
    assert sleeps == [0.5] and http.call_count == 2


def test_stream_error_reports_upstream_detail_and_retries(http: MagicMock) -> None:
    http.side_effect = [
        Response(
            'data: {"choices":[{"delta":{"content":"半截"}}]}\n'.encode(),
            b'data: {"error":{"message":"Upstream response stream was interrupted '
            b'with sk-secret"}}\n',
        ),
        Response(
            'data: {"choices":[{"delta":{"content":"重试后的正文"}}]}\n'.encode(),
            b"data: [DONE]\n",
        ),
    ]
    sleeps: list[float] = []
    chunks = list(provider(sleeps)(StreamRequest(messages=[], tools=[])))
    issue = next(chunk for chunk in chunks if isinstance(chunk, RunIssue))
    assert (issue.phase, issue.code) == ("retrying", "SERVER")
    assert "Upstream response stream was interrupted" in issue.message
    assert "sk-secret" not in issue.message
    assert isinstance(chunks[0], TextDelta) and chunks[0].text == "半截"
    done = chunks[-1]
    assert isinstance(done, StreamDone) and done.content == "重试后的正文"
    assert http.call_count == 2 and sleeps == [0.5]


def test_stream_error_exhaustion_keeps_upstream_detail(http: MagicMock) -> None:
    http.return_value = Response(
        b'data: {"error":{"message":"Upstream response stream was interrupted with sk-secret"}}\n',
    )
    sleeps: list[float] = []
    stream = provider(sleeps)(StreamRequest(messages=[], tools=[]))
    retries: list[RunIssue] = []
    with pytest.raises(ProviderError) as caught:
        for chunk in stream:
            if isinstance(chunk, RunIssue):
                retries.append(chunk)
    assert [issue.phase for issue in retries] == ["retrying"] * 3
    assert all(issue.code == "SERVER" for issue in retries)
    failed = caught.value.issue
    assert (failed.phase, failed.code, failed.attempt) == ("failed", "SERVER", 3)
    assert "Upstream response stream was interrupted" in failed.message
    assert "sk-secret" not in failed.message
    assert http.call_count == 4 and sleeps == [0.5, 1, 2]


def test_transport_errors_keep_safe_diagnostics_per_attempt(http: MagicMock) -> None:
    http.side_effect = [
        Response(b'data: {"choices":[{"delta":{"content":"ok"}}]}\n', reset=True),
        URLError(ConnectionResetError(54, "secret")),
        URLError("secret"),
        IncompleteRead(b"secret", 12),
    ]
    retries: list[RunIssue] = []
    with pytest.raises(ProviderError) as caught:
        for chunk in provider([])(StreamRequest(messages=[], tools=[])):
            if isinstance(chunk, RunIssue):
                retries.append(chunk)
    stream, connect, wrapped = retries
    assert "读取响应流" in stream.message and "ConnectionResetError" in stream.message
    assert "等待响应头" in connect.message
    assert "URLError" in connect.message and "ConnectionResetError" in connect.message
    assert "errno=54" in connect.message and "URLError" in wrapped.message
    failed = caught.value.issue
    assert "IncompleteRead" in failed.message and "已读 6 字节" in failed.message
    assert "还需 12 字节" in failed.message
    for issue in [*retries, failed]:
        assert issue.code == "TRANSPORT"
        assert "secret" not in str(issue.to_dict())
    assert "secret" not in str(caught.value)


def test_exhaustion(http: MagicMock) -> None:
    http.side_effect = URLError("secret")
    sleeps: list[float] = []
    stream = provider(sleeps)(StreamRequest(messages=[], tools=[]))
    for attempt in range(1, 4):
        issue = next(stream)
        assert isinstance(issue, RunIssue) and issue.attempt == attempt
    with pytest.raises(ProviderError) as caught:
        next(stream)
    assert caught.value.issue.attempt == 3 and caught.value.issue.phase == "failed"
    assert "secret" not in str(caught.value) + repr(caught.value.issue)
    assert http.call_count == 4 and sleeps == [0.5, 1, 2]


@pytest.mark.parametrize(
    "failure", [URLError(SSLCertVerificationError()), Response(b"data: bad\n")]
)
def test_permanent(http: MagicMock, failure: object) -> None:
    http.side_effect = [failure]
    with pytest.raises(ProviderError):
        list(provider([])(StreamRequest(messages=[], tools=[])))
    assert http.call_count == 1


@pytest.mark.parametrize(
    ("line", "code"),
    [
        (b'data: {"choices":[{"finish_reason":"content_filter"}]}\n', "REQUEST"),
        (b"data: bad\n", "PROTOCOL"),
    ],
)
def test_permanent_after_retry(http: MagicMock, line: bytes, code: str) -> None:
    http.side_effect = [TimeoutError(), Response(line)]
    with pytest.raises(ProviderError) as caught:
        list(provider([])(StreamRequest(messages=[], tools=[])))
    assert (caught.value.issue.code, caught.value.issue.attempt) == (code, 1)
    assert http.call_count == 2


def test_cancel_during_sleep(http: MagicMock) -> None:
    http.side_effect = TimeoutError()
    cancelled = Event()
    request = StreamRequest(messages=[], tools=[], cancelled=cancelled.is_set)
    stream = provider()(request)
    assert isinstance(next(stream), RunIssue)

    def cancel(_delay: float) -> None:
        cancelled.set()

    with patch("ai.providers._shared.time.sleep", side_effect=cancel) as sleep:
        assert not list(stream)
    sleep.assert_called_once_with(0.1)
    assert http.call_count == 1


def test_cancel(http: MagicMock) -> None:
    http.side_effect = TimeoutError()
    cancelled = Event()
    request = StreamRequest(messages=[], tools=[], cancelled=cancelled.is_set)
    sleeps: list[float] = []
    stream = provider(sleeps)(request)
    assert isinstance(next(stream), RunIssue)
    cancelled.set()
    assert not list(stream) and not list(provider(sleeps)(request))
    assert not sleeps and http.call_count == 1
