from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from adops.infrastructure.webhook_alerts import SCHEMES, TIMEOUT_SECONDS

HEARTBEAT_URL_VARIABLE = "ADOPS_HEARTBEAT_URL"
HEARTBEAT_SENT = "heartbeat sent"
NO_HEARTBEAT_URL = "no heartbeat URL set"


class UnsupportedHeartbeatScheme(ValueError):
    def __init__(self) -> None:
        super().__init__("the heartbeat must be an http or https URL")


def heartbeat_failed(error: Exception) -> str:
    """Only the type: the error's message may hold the URL and its token."""
    return f"heartbeat failed: {type(error).__name__}"


class HeartbeatPinger:
    """GETs a dead-man's-switch URL; urllib raises HTTPError for any status outside 2xx."""

    def __init__(self, timeout: float = TIMEOUT_SECONDS) -> None:
        self._timeout = timeout

    def ping(self, url: str | None) -> str:
        if not url:
            return NO_HEARTBEAT_URL
        try:
            if urlsplit(url).scheme not in SCHEMES:
                raise UnsupportedHeartbeatScheme()
            with urlopen(Request(url, method="GET"), timeout=self._timeout):
                pass
        except Exception as error:
            return heartbeat_failed(error)
        return HEARTBEAT_SENT
