"""go2rtc REST API client for control actions.

`StreamRestarter` is the Protocol stream_health.py depends on; `Go2rtcApi`
implements it with go2rtc's ``POST /api/restart``, which restarts the whole
go2rtc process in place (same pid, every stream and producer relaunched;
live view back in ~10-15 s). It needs no sudo, unlike restarting the
systemd unit.
"""

import base64
import logging
import urllib.request
from typing import Protocol
from urllib.error import URLError

LOGGER = logging.getLogger(__name__)


class StreamRestarter(Protocol):
    """Restarts the streaming server."""

    def restart(self) -> None:
        """Request a restart.

        Raises:
            RuntimeError: The request failed.
        """
        ...


class Go2rtcApi:
    """Minimal go2rtc API client (control actions only)."""

    def __init__(self, api_url: str, username: str = "", password: str = "", timeout_s: float = 5.0) -> None:
        self._api_url = api_url.rstrip("/")
        self._username = username
        self._password = password
        self._timeout_s = timeout_s

    def _request(self, method: str, path: str) -> urllib.request.Request:
        req = urllib.request.Request(f"{self._api_url}{path}", method=method, data=b"" if method == "POST" else None)
        if self._username:
            token = base64.b64encode(f"{self._username}:{self._password}".encode()).decode()
            req.add_header("Authorization", f"Basic {token}")
        return req

    def restart(self) -> None:
        """Restart go2rtc via ``POST /api/restart``."""
        req = self._request("POST", "/api/restart")
        try:
            with urllib.request.urlopen(req, timeout=self._timeout_s) as resp:
                status = resp.status
        except URLError as e:
            raise RuntimeError(f"go2rtc restart request to {self._api_url} failed: {e}") from e
        except OSError as e:  # timeouts surface as TimeoutError/socket errors
            raise RuntimeError(f"go2rtc restart request to {self._api_url} failed: {e}") from e
        if status != 200:
            raise RuntimeError(f"go2rtc restart returned HTTP {status}")


class MockRestarter:
    """Records restart calls; optionally fails them (tests, --fake-hardware)."""

    def __init__(self, fail_with: str | None = None) -> None:
        self.calls = 0
        self.fail_with = fail_with

    def restart(self) -> None:
        self.calls += 1
        if self.fail_with:
            raise RuntimeError(self.fail_with)
