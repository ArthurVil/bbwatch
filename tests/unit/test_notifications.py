"""Unit tests for bbwatch.notifications: which alerts become phone messages."""

import datetime as dt

import pytest

from bbwatch.config import NotificationsConfig
from bbwatch.notifications import AlertNotifications


class Recorder:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def send(self, message: str, priority: str = "default") -> None:
        self.sent.append((message, priority))


class LocalClock:
    def __init__(self, start: dt.datetime) -> None:
        self.now = start

    def __call__(self) -> dt.datetime:
        return self.now


@pytest.fixture
def setup() -> tuple[AlertNotifications, Recorder, LocalClock]:
    clock = LocalClock(dt.datetime(2026, 12, 22, 4, 54, 10))
    rec = Recorder()
    return AlertNotifications(NotificationsConfig(), rec, local_now=clock), rec, clock


def test_sound_rising_edge_sends_once_with_time_and_high_priority(setup) -> None:
    n, rec, _ = setup
    n.update(sound_hot=True, motion_hot=False, now=0.0)
    n.update(sound_hot=True, motion_hot=False, now=0.05)  # still hot: no repeat
    assert rec.sent == [("04:54 Sound alert: possible crying", "high")]


def test_sound_rate_limited_to_one_per_two_minutes(setup) -> None:
    n, rec, _ = setup
    t = 0.0
    for _ in range(10):  # flickering hysteresis: on/off every 5 s
        n.update(True, False, t)
        n.update(False, False, t + 2.5)
        t += 5.0
    assert len(rec.sent) == 1
    n.update(True, False, 130.0)
    assert len(rec.sent) == 2


def test_motion_has_its_own_limit_and_priority(setup) -> None:
    n, rec, _ = setup
    n.update(False, True, 0.0)
    n.update(False, False, 10.0)
    n.update(True, True, 20.0)  # sound starts during motion: sound still notified
    assert [p for _, p in rec.sent] == ["default", "high"]
    n.update(False, False, 30.0)
    n.update(False, True, 300.0)  # within 10 min: limited
    assert len(rec.sent) == 2


def test_kinds_can_be_switched_off() -> None:
    rec = Recorder()
    n = AlertNotifications(NotificationsConfig(sound_alert=False, motion_alert=False, daily_test_enabled=False), rec)
    n.update(True, True, 0.0)
    assert rec.sent == []


def test_daily_test_message_once_a_day_at_configured_time() -> None:
    clock = LocalClock(dt.datetime(2026, 12, 22, 19, 0))
    rec = Recorder()
    n = AlertNotifications(NotificationsConfig(daily_test_time="19:30"), rec, local_now=clock)
    n.update(False, False, 0.0)
    assert rec.sent == []
    clock.now = dt.datetime(2026, 12, 22, 19, 30, 0, 50_000)
    n.update(False, False, 1.0)
    n.update(False, False, 1.05)
    assert rec.sent == [("19:30 Daily test: phone notifications are working", "low")]
    clock.now = dt.datetime(2026, 12, 23, 19, 30, 1)
    n.update(False, False, 2.0)
    assert len(rec.sent) == 2


def test_started_after_test_time_waits_for_tomorrow() -> None:
    clock = LocalClock(dt.datetime(2026, 12, 22, 21, 0))
    rec = Recorder()
    n = AlertNotifications(NotificationsConfig(), rec, local_now=clock)
    n.update(False, False, 0.0)
    assert rec.sent == []


def test_config_requires_url_when_enabled() -> None:
    with pytest.raises(ValueError, match="ntfy_url"):
        NotificationsConfig(enabled=True)
    with pytest.raises(ValueError):
        NotificationsConfig(enabled=True, ntfy_url="ftp://x")
    assert NotificationsConfig(enabled=True, ntfy_url="http://192.168.1.75:8090/t").enabled
    with pytest.raises(ValueError):
        NotificationsConfig(daily_test_time="25:00")
    with pytest.raises(ValueError):
        NotificationsConfig(sound_priority="loud")  # type: ignore[arg-type]
