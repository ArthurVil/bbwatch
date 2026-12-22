"""Unit tests for the go2rtc API client (HTTP layer mocked)."""

import base64
from unittest.mock import MagicMock, patch
from urllib.error import URLError

import pytest

from bbwatch.go2rtc_api import Go2rtcApi, MockRestarter


def response(status: int) -> MagicMock:
    resp = MagicMock()
    resp.status = status
    resp.__enter__.return_value = resp
    return resp


class TestGo2rtcApiRestart:
    def test_posts_to_api_restart_with_timeout(self) -> None:
        with patch("urllib.request.urlopen", return_value=response(200)) as urlopen:
            Go2rtcApi("http://pi:1984/", timeout_s=3).restart()
        req = urlopen.call_args.args[0]
        assert req.full_url == "http://pi:1984/api/restart"
        assert req.get_method() == "POST"
        assert urlopen.call_args.kwargs["timeout"] == 3
        assert req.get_header("Authorization") is None

    def test_sends_basic_auth_when_configured(self) -> None:
        with patch("urllib.request.urlopen", return_value=response(200)) as urlopen:
            Go2rtcApi("http://pi:1984", username="u", password="p").restart()
        expected = "Basic " + base64.b64encode(b"u:p").decode()
        assert urlopen.call_args.args[0].get_header("Authorization") == expected

    def test_non_200_raises(self) -> None:
        with patch("urllib.request.urlopen", return_value=response(500)):
            with pytest.raises(RuntimeError, match="HTTP 500"):
                Go2rtcApi("http://pi:1984").restart()

    def test_unreachable_raises(self) -> None:
        with patch("urllib.request.urlopen", side_effect=URLError("Connection refused")):
            with pytest.raises(RuntimeError, match="Connection refused"):
                Go2rtcApi("http://pi:1984").restart()

    def test_timeout_raises(self) -> None:
        with patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
            with pytest.raises(RuntimeError, match="timed out"):
                Go2rtcApi("http://pi:1984").restart()


def test_mock_restarter_counts_and_can_fail() -> None:
    ok = MockRestarter()
    ok.restart()
    assert ok.calls == 1
    bad = MockRestarter(fail_with="down")
    with pytest.raises(RuntimeError, match="down"):
        bad.restart()
    assert bad.calls == 1
