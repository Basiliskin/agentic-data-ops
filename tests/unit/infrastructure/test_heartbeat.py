import socket
import urllib.error
from urllib.request import Request

import pytest

from adops.infrastructure import heartbeat
from adops.infrastructure.heartbeat import (
    HEARTBEAT_SENT,
    NO_HEARTBEAT_URL,
    HeartbeatPinger,
    UnsupportedHeartbeatScheme,
)
from adops.infrastructure.webhook_alerts import TIMEOUT_SECONDS

TOKEN_PATH = "/ping/SENTINEL_TOKEN"


def closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def no_request(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    calls: list[object] = []
    monkeypatch.setattr(heartbeat, "urlopen", lambda *args, **kwargs: calls.append(args))
    return calls


@pytest.mark.parametrize("url", [None, ""])
def test_heartbeat_unset_url_sends_nothing(url, monkeypatch):
    calls = no_request(monkeypatch)

    assert HeartbeatPinger().ping(url) == NO_HEARTBEAT_URL
    assert calls == []


def test_heartbeat_success_sends_one_get(webhook):
    assert HeartbeatPinger().ping(webhook.url(TOKEN_PATH)) == HEARTBEAT_SENT
    assert webhook.gets == [TOKEN_PATH]
    assert webhook.requests == []


@pytest.mark.parametrize("status", [404, 500])
def test_heartbeat_failure_on_a_non_2xx_status(webhook, status):
    webhook.status = status

    assert HeartbeatPinger().ping(webhook.url(TOKEN_PATH)) == "heartbeat failed: HTTPError"
    assert webhook.gets == [TOKEN_PATH]


def test_heartbeat_failure_when_nothing_listens():
    url = f"http://127.0.0.1:{closed_port()}{TOKEN_PATH}"

    assert HeartbeatPinger().ping(url) == "heartbeat failed: URLError"


def test_heartbeat_failure_on_a_timeout(webhook):
    webhook.delay = 0.5

    text = HeartbeatPinger(timeout=0.05).ping(webhook.url(TOKEN_PATH))

    assert text == "heartbeat failed: TimeoutError"


def test_heartbeat_failure_on_an_unknown_host():
    text = HeartbeatPinger().ping("http://heartbeat.invalid/ping/SENTINEL_TOKEN")

    assert text == "heartbeat failed: URLError"


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://x", "ftp://hooks.example/TOKEN"])
def test_heartbeat_failure_for_a_scheme_other_than_http_or_https(url, monkeypatch):
    calls = no_request(monkeypatch)

    text = HeartbeatPinger().ping(url)

    assert text == f"heartbeat failed: {UnsupportedHeartbeatScheme.__name__}"
    assert calls == []


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.URLError("http://hooks.example/ping/SENTINEL_TOKEN unreachable"),
        ConnectionResetError("reset by http://hooks.example/ping/SENTINEL_TOKEN"),
        OSError("http://hooks.example/ping/SENTINEL_TOKEN"),
    ],
)
def test_heartbeat_failure_text_never_holds_the_url(error, monkeypatch):
    def fail(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(heartbeat, "urlopen", fail)

    text = HeartbeatPinger().ping("https://hooks.example/ping/SENTINEL_TOKEN")

    assert text == f"heartbeat failed: {type(error).__name__}"
    assert "SENTINEL_TOKEN" not in text
    assert "hooks.example" not in text


def test_heartbeat_is_a_get_with_the_alert_timeout(monkeypatch):
    seen: list[tuple[Request, float]] = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    def capture(request: Request, timeout: float) -> Response:
        seen.append((request, timeout))
        return Response()

    monkeypatch.setattr(heartbeat, "urlopen", capture)

    assert HeartbeatPinger().ping("https://hooks.example/ping") == HEARTBEAT_SENT
    [(request, timeout)] = seen
    assert (request.get_method(), request.full_url, request.data) == (
        "GET",
        "https://hooks.example/ping",
        None,
    )
    assert timeout == TIMEOUT_SECONDS == 10.0
