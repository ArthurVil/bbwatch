"""Unit tests for the live-view health monitor (daily restart + camera-clock check).

Clock regions are synthetic: a textured background with the date/time drawn
by OpenCV, never real recordings. The logic is driven through
step()/check_picture() with explicit timestamps; one test runs the real
thread with mocks to cover the lifecycle.
"""

import datetime as dt
import logging
from unittest.mock import MagicMock

import cv2
import numpy as np
import pytest

from bbwatch.config import StreamHealthConfig
from bbwatch.go2rtc_api import MockRestarter
from bbwatch.recording import FrameGrabError, MockFrameGrabber
from bbwatch.stream_health import (
    StreamHealthMonitor,
    Verdict,
    judge,
    next_daily_time,
    normalized_correlation,
)

LIVE = "rtsp://pi:8554/babycam"
W, H = 300, 46
T0 = dt.datetime(2026, 12, 22, 23, 50, 0)


def background(seed: int = 1) -> np.ndarray:
    """Textured grey camera content behind the clock."""
    rng = np.random.default_rng(seed)
    base = rng.integers(40, 200, (H // 2 + 1, W // 10 + 1)).astype(np.float64)
    return np.kron(base, np.ones((2, 10)))[:H, :W]


def clock(seconds: float, seed: int = 0, noise: float = 2.0, bg: int = 1, tint: int | None = None) -> np.ndarray:
    """The camera clock region showing T0 + seconds, after an encode (noise)."""
    img = background(bg).copy()
    text = (T0 + dt.timedelta(seconds=seconds)).strftime("%Y-%m-%d %H:%M:%S")
    cv2.putText(img, text, (10, 34), cv2.FONT_HERSHEY_SIMPLEX, 0.75, 0, 5)  # dark border
    cv2.putText(img, text, (10, 34), cv2.FONT_HERSHEY_SIMPLEX, 0.75, 255, 2)
    if tint is not None:  # overlay alert tint over everything
        img = img * (1 - 100 / 255) + tint * 100 / 255
    rng = np.random.default_rng(10_000 + seed)
    return np.clip(img + rng.normal(0, noise, img.shape), 0, 255).astype(np.uint8)


def ticking(n: int, start: float = 0.0, every: float = 22.0) -> list[np.ndarray]:
    return [clock(start + i * every, seed=i) for i in range(n)]


def stopped(n: int, at: float = 0.0, seed0: int = 100) -> list[np.ndarray]:
    """A frozen picture: same clock time, re-encoded each grab."""
    return [clock(at, seed=seed0 + i) for i in range(n)]


@pytest.fixture
def config() -> StreamHealthConfig:
    return StreamHealthConfig()


@pytest.fixture
def log_records():
    """Collect bbwatch.stream_health records (caplog is unreliable here, see test_latency.py)."""
    records: list[logging.LogRecord] = []

    class _Collector(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    logger = logging.getLogger("bbwatch.stream_health")
    handler = _Collector(level=logging.DEBUG)
    old = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    yield records
    logger.removeHandler(handler)
    logger.setLevel(old)


def make_monitor(config: StreamHealthConfig, frames: list, restarter: MockRestarter | None = None):
    notifier = MagicMock()
    on_change = MagicMock()
    restarter = restarter or MockRestarter()
    mon = StreamHealthMonitor(
        config=config,
        live_url=LIVE,
        grabber=MockFrameGrabber({LIVE: list(frames)}),
        restarter=restarter,
        notifier=notifier,
        on_frozen_change=on_change,
    )
    return mon, restarter, notifier, on_change


def run_checks(mon: StreamHealthMonitor, n: int, start: int = 0, every: float = 22.0) -> list:
    return [mon.check_picture(every * i) for i in range(start, start + n)]


class TestNextDailyTime:
    def test_later_today(self) -> None:
        assert next_daily_time(dt.datetime(2026, 12, 22, 9, 30), "18:00") == dt.datetime(2026, 12, 22, 18, 0)

    def test_already_passed_today_goes_to_tomorrow(self) -> None:
        assert next_daily_time(dt.datetime(2026, 12, 22, 18, 30), "18:00") == dt.datetime(2026, 12, 23, 18, 0)

    def test_exactly_at_the_time_goes_to_tomorrow(self) -> None:
        assert next_daily_time(dt.datetime(2026, 12, 22, 18, 0), "18:00") == dt.datetime(2026, 12, 23, 18, 0)

    def test_month_and_year_rollover(self) -> None:
        assert next_daily_time(dt.datetime(2026, 12, 31, 23, 0), "06:15") == dt.datetime(2027, 1, 1, 6, 15)


class TestClockScores:
    """The synthetic clock behaves like the measured real one."""

    def test_ticking_clock_scores_below_alive_threshold(self, config) -> None:
        for i in range(10):
            s = normalized_correlation(clock(22 * i, seed=i), clock(22 * (i + 1), seed=i + 1))
            assert s is not None and s < config.alive_threshold

    def test_stopped_clock_scores_above_still_threshold(self, config) -> None:
        s = normalized_correlation(clock(0, seed=1), clock(0, seed=2))
        assert s is not None and s >= config.still_threshold

    @pytest.mark.parametrize("color", [0, 128, 255])
    def test_alert_tint_does_not_look_like_a_tick(self, config, color) -> None:
        s = normalized_correlation(clock(0, seed=1), clock(0, seed=2, tint=color))
        assert s is not None and s >= config.still_threshold

    def test_one_second_tick_is_still_seen(self, config) -> None:
        s = normalized_correlation(clock(0, seed=1), clock(1, seed=2))
        assert s is not None and s < config.alive_threshold

    def test_flat_region_has_no_correlation(self) -> None:
        assert normalized_correlation(np.full((5, 5), 7), np.ones((5, 5))) is None

    def test_shape_mismatch_raises(self) -> None:
        with pytest.raises(ValueError):
            normalized_correlation(np.zeros((2, 2)), np.zeros((3, 3)))


class TestJudge:
    @pytest.mark.parametrize(
        ("similarity", "contrast", "expected"),
        [
            (0.92, 50.0, Verdict.TICKING),
            (0.9996, 50.0, Verdict.STOPPED),
            (0.985, 50.0, Verdict.INCONCLUSIVE),  # e.g. no clock over a still room
            (0.9996, 2.0, Verdict.INCONCLUSIVE),  # flat (black) frame
            (None, 50.0, Verdict.INCONCLUSIVE),
        ],
    )
    def test_table(self, config, similarity, contrast, expected) -> None:
        assert judge(similarity, contrast, config) is expected


class TestPictureCheck:
    def test_ticking_clock_is_never_flagged(self, config) -> None:
        mon, restarter, notifier, _ = make_monitor(config, ticking(30))
        verdicts = run_checks(mon, 30)
        assert verdicts[0] is Verdict.INCONCLUSIVE  # nothing to compare with yet
        assert set(verdicts[1:]) == {Verdict.TICKING}
        assert not mon.picture_frozen and restarter.calls == 0
        notifier.send.assert_not_called()

    def test_frozen_while_nothing_moves_is_detected(self, config, log_records) -> None:
        """The case content comparison missed: the camera clock stops, the room doesn't matter."""
        mon, restarter, notifier, on_change = make_monitor(config, ticking(3) + stopped(10, at=44.0))
        verdicts = run_checks(mon, 6)
        # 3 ticking grabs (last one at t=44 s), then the clock stays at 44 s
        assert verdicts == [Verdict.INCONCLUSIVE, Verdict.TICKING, Verdict.TICKING] + [Verdict.STOPPED] * 3
        assert mon.picture_frozen
        on_change.assert_called_once_with(True)
        notifier.send.assert_called_once_with(config.frozen_message)
        assert restarter.calls == 1
        assert any(r.levelname == "ERROR" and "LIVE PICTURE FROZEN" in r.getMessage() for r in log_records)

    def test_restart_is_rate_limited_while_still_frozen(self, config) -> None:
        mon, restarter, _, _ = make_monitor(config, ticking(2) + stopped(80, at=22.0))
        run_checks(mon, 40)  # ~15 minutes, never recovers
        assert restarter.calls == 1
        run_checks(mon, 40, start=40)
        assert restarter.calls == 2
        assert mon.picture_frozen

    def test_auto_restart_off_only_alerts(self, config) -> None:
        config.auto_restart = False
        mon, restarter, notifier, _ = make_monitor(config, ticking(2) + stopped(6, at=22.0))
        run_checks(mon, 8)
        assert mon.picture_frozen and restarter.calls == 0
        notifier.send.assert_called_once()

    def test_recovery_clears_the_banner_and_notifies(self, config) -> None:
        frames = ticking(2) + stopped(3, at=22.0) + [clock(500, seed=50), clock(522, seed=51)]
        mon, _, notifier, on_change = make_monitor(config, frames)
        run_checks(mon, len(frames))
        assert not mon.picture_frozen
        assert [c.args for c in on_change.call_args_list] == [(True,), (False,)]
        assert notifier.send.call_args_list[-1].args == (config.recovered_message,)

    def test_stops_must_be_consecutive(self, config) -> None:
        frames = ticking(2) + stopped(2, at=22.0) + [clock(300, seed=7)] + stopped(2, at=300.0, seed0=200)
        mon, restarter, _, _ = make_monitor(config, frames)
        run_checks(mon, len(frames))
        assert not mon.picture_frozen and restarter.calls == 0

    def test_alert_tints_flashing_on_a_frozen_picture_still_count_as_stopped(self, config) -> None:
        frozen = [clock(22.0, seed=300 + i, tint=[None, 255, 128][i % 3]) for i in range(6)]
        mon, restarter, _, _ = make_monitor(config, ticking(2) + frozen)
        run_checks(mon, 8)
        assert mon.picture_frozen and restarter.calls == 1

    def test_missing_clock_over_a_still_room_alerts_and_restarts_at_most_once(self, config, log_records) -> None:
        """Without a camera clock a still room can't be told from a frozen picture.

        It must be loud (alert naming the missing clock), never a restart loop.
        """
        room = background(3)
        rng = np.random.default_rng(0)
        frames = [np.clip(room + rng.normal(0, 3, room.shape), 0, 255).astype(np.uint8) for _ in range(200)]
        mon, restarter, _, _ = make_monitor(config, frames)
        verdicts = run_checks(mon, 200)  # > 1 hour of checks
        assert Verdict.TICKING not in verdicts
        assert restarter.calls <= 1
        if mon.picture_frozen:
            assert any("or no camera clock" in r.getMessage() for r in log_records if r.levelname == "ERROR")

    def test_never_ticking_clock_restarts_once_only(self, config, log_records) -> None:
        """Frozen since start, or no camera clock at all: alert, one restart attempt, no loop."""
        mon, restarter, _, _ = make_monitor(config, stopped(200, at=0.0))
        run_checks(mon, 200)  # > 1 hour of checks
        assert mon.picture_frozen
        assert restarter.calls == 1
        assert any("never seen ticking" in r.getMessage() for r in log_records if r.levelname == "ERROR")

    def test_flat_black_frames_are_inconclusive(self, config) -> None:
        mon, restarter, _, _ = make_monitor(config, [np.full((H, W), 2, np.uint8)])
        assert set(run_checks(mon, 5)) == {Verdict.INCONCLUSIVE}
        assert restarter.calls == 0

    def test_grab_failures_warn_then_error_once_and_never_restart(self, config, log_records) -> None:
        mon, restarter, _, _ = make_monitor(config, [FrameGrabError("Connection refused")])
        assert run_checks(mon, 5) == [None] * 5
        errors = [r for r in log_records if r.levelname == "ERROR"]
        assert len(errors) == 1 and "cannot verify the live view" in errors[0].getMessage()
        assert restarter.calls == 0 and not mon.picture_frozen

    def test_restart_failure_is_logged_and_checks_go_on(self, config, log_records) -> None:
        restarter = MockRestarter(fail_with="go2rtc unreachable")
        mon, _, _, _ = make_monitor(config, ticking(2) + stopped(6, at=22.0), restarter)
        run_checks(mon, 8)
        assert restarter.calls == 1 and mon.picture_frozen
        assert any(r.levelname == "ERROR" and "restart FAILED" in r.getMessage() for r in log_records)

    def test_notifier_failure_does_not_break_the_check(self, config) -> None:
        mon, restarter, notifier, _ = make_monitor(config, ticking(2) + stopped(6, at=22.0))
        notifier.send.side_effect = OSError("ntfy down")
        run_checks(mon, 8)
        assert mon.picture_frozen and restarter.calls == 1

    def test_shape_change_is_inconclusive(self, config) -> None:
        mon, _, _, _ = make_monitor(config, [clock(0), np.zeros((10, 10), np.uint8)])
        assert run_checks(mon, 2) == [Verdict.INCONCLUSIVE, Verdict.INCONCLUSIVE]


class TestStep:
    @staticmethod
    def at(hour: int, minute: int = 0, second: int = 0, day: int = 22) -> float:
        return dt.datetime(2026, 12, day, hour, minute, second).timestamp()

    def test_daily_restart_fires_at_the_configured_time_once_a_day(self, config) -> None:
        config.picture_check_enabled = False
        mon, restarter, _, _ = make_monitor(config, [])
        mon.step(self.at(9, 0))  # schedules 18:00 today
        mon.step(self.at(17, 59, 59))
        assert restarter.calls == 0
        mon.step(self.at(18, 0, 0))
        assert restarter.calls == 1
        mon.step(self.at(18, 0, 1))
        mon.step(self.at(23, 0))
        assert restarter.calls == 1
        mon.step(self.at(18, 0, 0, day=23))
        assert restarter.calls == 2

    def test_starting_after_the_restart_time_waits_for_tomorrow(self, config) -> None:
        config.picture_check_enabled = False
        mon, restarter, _, _ = make_monitor(config, [])
        mon.step(self.at(19, 0))
        mon.step(self.at(23, 59))
        assert restarter.calls == 0
        mon.step(self.at(18, 0, day=23))
        assert restarter.calls == 1

    def test_daily_restart_disabled(self, config) -> None:
        config.daily_restart_enabled = False
        config.picture_check_enabled = False
        mon, restarter, _, _ = make_monitor(config, [])
        for h in range(24):
            mon.step(self.at(h))
        assert restarter.calls == 0

    def test_checks_run_on_their_interval_and_pause_after_a_restart(self, config) -> None:
        config.daily_restart_enabled = False
        mon, _, _, _ = make_monitor(config, ticking(50))
        grabber = mon._grabber
        t0 = self.at(12)
        for s in range(0, 61):  # one step per second for a minute
            mon.step(t0 + s)
        assert len(grabber.calls) == 4  # at 0, 20, 40, 60 s
        mon._restart(t0 + 61, "test")
        for s in range(62, 61 + 60):  # within restart_grace_s
            mon.step(t0 + s)
        assert len(grabber.calls) == 4
        mon.step(t0 + 61 + 60)
        assert len(grabber.calls) == 5

    def test_picture_check_disabled_never_grabs(self, config) -> None:
        config.picture_check_enabled = False
        config.daily_restart_enabled = False
        mon, _, _, _ = make_monitor(config, ticking(5))
        for s in range(100):
            mon.step(self.at(12) + s)
        assert mon._grabber.calls == []


def test_thread_lifecycle(config) -> None:
    mon, _, _, _ = make_monitor(config, ticking(5))
    mon.start()
    try:
        assert mon.is_alive()
    finally:
        mon.stop()
    assert not mon.is_alive()
