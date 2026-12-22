"""Unit tests for the live-view health monitor (daily restart + frozen-picture check).

Frames are synthetic textures, never real recordings. The monitor's logic is
driven through step()/check_picture() with explicit timestamps; one test
runs the real thread with mocks to cover the lifecycle.
"""

import datetime as dt
import logging
from unittest.mock import MagicMock

import numpy as np
import pytest

from bbwatch.config import StreamHealthConfig
from bbwatch.go2rtc_api import MockRestarter
from bbwatch.recording import FrameGrabError, MockFrameGrabber
from bbwatch.stream_health import (
    PictureScore,
    StreamHealthMonitor,
    Verdict,
    judge,
    next_daily_time,
    normalized_correlation,
    score_pictures,
)

LIVE = "rtsp://pi:8554/babycam"
REF = "rtsp://pi:8554/raw_video"
BAND = (0.15, 0.85)
H, W = 90, 160


def scene(seed: int) -> np.ndarray:
    """A textured grey picture; different seeds give unrelated scenes."""
    rng = np.random.default_rng(seed)
    base = rng.integers(0, 256, (H // 10, W // 10)).astype(np.float64)
    return np.kron(base, np.ones((10, 10))).astype(np.uint8)


def encoded(frame: np.ndarray, seed: int, noise: float = 2.0) -> np.ndarray:
    """The same picture after another encode: small noise."""
    rng = np.random.default_rng(1000 + seed)
    return np.clip(frame + rng.normal(0, noise, frame.shape), 0, 255).astype(np.uint8)


def tinted(frame: np.ndarray, color: int = 255, alpha: float = 100 / 255) -> np.ndarray:
    """Overlay alert tint: uniform alpha blend."""
    return (frame * (1 - alpha) + color * alpha).astype(np.uint8)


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


def make_monitor(config: StreamHealthConfig, frames: dict, restarter: MockRestarter | None = None):
    notifier = MagicMock()
    on_change = MagicMock()
    restarter = restarter or MockRestarter()
    mon = StreamHealthMonitor(
        config=config,
        live_url=LIVE,
        reference_url=REF,
        band=BAND,
        grabber=MockFrameGrabber(frames),
        restarter=restarter,
        notifier=notifier,
        on_frozen_change=on_change,
    )
    return mon, restarter, notifier, on_change


class TestNextDailyTime:
    def test_later_today(self) -> None:
        assert next_daily_time(dt.datetime(2026, 12, 22, 9, 30), "18:00") == dt.datetime(2026, 12, 22, 18, 0)

    def test_already_passed_today_goes_to_tomorrow(self) -> None:
        assert next_daily_time(dt.datetime(2026, 12, 22, 18, 30), "18:00") == dt.datetime(2026, 12, 23, 18, 0)

    def test_exactly_at_the_time_goes_to_tomorrow(self) -> None:
        assert next_daily_time(dt.datetime(2026, 12, 22, 18, 0), "18:00") == dt.datetime(2026, 12, 23, 18, 0)

    def test_month_and_year_rollover(self) -> None:
        assert next_daily_time(dt.datetime(2026, 12, 31, 23, 0), "06:15") == dt.datetime(2027, 1, 1, 6, 15)


class TestCorrelation:
    def test_same_picture_after_reencode_correlates_near_one(self) -> None:
        a = scene(1)
        assert normalized_correlation(a.astype(float), encoded(a, 1).astype(float)) > 0.99

    @pytest.mark.parametrize("color", [0, 128, 255])
    def test_alert_tints_do_not_change_the_score(self, color: int) -> None:
        a = scene(1)
        assert normalized_correlation(a.astype(float), tinted(a, color).astype(float)) > 0.99

    def test_unrelated_scenes_correlate_low(self) -> None:
        assert abs(normalized_correlation(scene(1).astype(float), scene(2).astype(float)) or 0) < 0.3

    def test_flat_picture_has_no_correlation(self) -> None:
        assert normalized_correlation(np.full((5, 5), 7.0), scene(1)[:5, :5].astype(float)) is None

    def test_shape_mismatch_raises(self) -> None:
        with pytest.raises(ValueError):
            normalized_correlation(np.zeros((2, 2)), np.zeros((3, 3)))

    def test_score_ignores_rows_outside_the_band(self) -> None:
        a = scene(1)
        b = a.copy()
        b[: int(BAND[0] * H)] = 255  # overlay text area differs completely
        b[int(BAND[1] * H) :] = 0  # plot/banner area differs completely
        assert score_pictures(b, a, None, BAND).match == pytest.approx(1.0)


class TestJudge:
    @pytest.mark.parametrize(
        ("match", "still", "contrast", "expected"),
        [
            (0.97, 0.99, 40.0, Verdict.MATCH),
            (0.97, None, 40.0, Verdict.MATCH),
            (-0.3, 0.9999, 40.0, Verdict.FROZEN_EVIDENCE),
            (-0.3, 0.90, 40.0, Verdict.LAGGING),
            (-0.3, None, 40.0, Verdict.INCONCLUSIVE),
            (-0.3, 0.9999, 1.0, Verdict.INCONCLUSIVE),
            (None, 0.9999, 40.0, Verdict.INCONCLUSIVE),
        ],
    )
    def test_table(self, config, match, still, contrast, expected) -> None:
        assert judge(PictureScore(match, still, contrast), config) is expected


class TestPictureCheck:
    def test_live_picture_never_flagged(self, config) -> None:
        refs = [scene(s) for s in range(10)]
        lives = [tinted(encoded(r, i)) if i % 2 else encoded(r, i) for i, r in enumerate(refs)]
        mon, restarter, notifier, on_change = make_monitor(config, {LIVE: lives, REF: refs})
        verdicts = [mon.check_picture(100.0 * i) for i in range(10)]
        assert verdicts == [Verdict.MATCH] * 10
        assert not mon.picture_frozen and restarter.calls == 0
        notifier.send.assert_not_called()

    def test_frozen_picture_detected_then_restart_once(self, config, log_records) -> None:
        frozen = scene(99)
        refs = [scene(s) for s in range(8)]  # the room keeps changing
        mon, restarter, notifier, on_change = make_monitor(config, {LIVE: [frozen], REF: refs})
        verdicts = [mon.check_picture(20.0 * i) for i in range(4)]
        # 1st check has no previous picture to judge stillness; then 3 pieces of evidence
        assert verdicts == [Verdict.INCONCLUSIVE] + [Verdict.FROZEN_EVIDENCE] * 3
        assert mon.picture_frozen
        on_change.assert_called_once_with(True)
        notifier.send.assert_called_once_with(config.frozen_message)
        assert restarter.calls == 1
        assert any(r.levelname == "ERROR" and "LIVE PICTURE FROZEN" in r.getMessage() for r in log_records)

    def test_restart_is_rate_limited_while_still_frozen(self, config) -> None:
        mon, restarter, _, _ = make_monitor(config, {LIVE: [scene(99)], REF: [scene(s) for s in range(50)]})
        for i in range(30):  # 10 minutes of checks, picture never recovers
            mon.check_picture(20.0 * i)
        assert restarter.calls == 1
        for i in range(30, 60):  # past min_restart_interval_s (15 min)
            mon.check_picture(20.0 * i)
        assert restarter.calls == 2
        assert mon.picture_frozen

    def test_auto_restart_off_only_alerts(self, config) -> None:
        config.auto_restart = False
        mon, restarter, notifier, _ = make_monitor(config, {LIVE: [scene(99)], REF: [scene(s) for s in range(6)]})
        for i in range(6):
            mon.check_picture(20.0 * i)
        assert mon.picture_frozen and restarter.calls == 0
        notifier.send.assert_called_once()

    def test_recovery_clears_banner_and_notifies(self, config) -> None:
        refs = [scene(s) for s in range(6)]
        lives: list = [scene(99)] * 4 + [encoded(refs[4], 4), encoded(refs[5], 5)]
        mon, _, notifier, on_change = make_monitor(config, {LIVE: lives, REF: refs})
        for i in range(6):
            mon.check_picture(20.0 * i)
        assert not mon.picture_frozen
        assert [c.args for c in on_change.call_args_list] == [(True,), (False,)]
        assert notifier.send.call_args_list[-1].args == (config.recovered_message,)

    def test_moving_but_lagging_picture_is_not_frozen(self, config) -> None:
        refs = [scene(s) for s in range(10)]
        lives = [scene(500 + s) for s in range(10)]  # differs from camera, but changes every check
        mon, restarter, _, _ = make_monitor(config, {LIVE: lives, REF: refs})
        verdicts = [mon.check_picture(20.0 * i) for i in range(10)]
        assert Verdict.FROZEN_EVIDENCE not in verdicts
        assert not mon.picture_frozen and restarter.calls == 0

    def test_evidence_must_be_consecutive(self, config) -> None:
        refs = [scene(s) for s in range(7)]
        f = scene(99)
        lives = [f, f, f, encoded(refs[3], 3), encoded(refs[4], 4), f, f]
        mon, restarter, _, _ = make_monitor(config, {LIVE: lives, REF: refs})
        for i in range(7):
            mon.check_picture(20.0 * i)
        assert not mon.picture_frozen and restarter.calls == 0

    def test_flat_dark_picture_is_inconclusive(self, config) -> None:
        dark = np.full((H, W), 3, np.uint8)
        mon, restarter, _, _ = make_monitor(config, {LIVE: [scene(99)], REF: [dark]})
        assert {mon.check_picture(20.0 * i) for i in range(5)} == {Verdict.INCONCLUSIVE}
        assert not mon.picture_frozen and restarter.calls == 0

    def test_static_scene_cannot_be_judged_frozen(self, config) -> None:
        """Documented limitation: a frozen copy of a still room looks identical to it."""
        room = scene(7)
        mon, _, _, _ = make_monitor(config, {LIVE: [room], REF: [encoded(room, i) for i in range(5)]})
        assert {mon.check_picture(20.0 * i) for i in range(5)} == {Verdict.MATCH}

    def test_grab_failures_warn_then_error_once_and_never_restart(self, config, log_records) -> None:
        mon, restarter, _, _ = make_monitor(config, {LIVE: [FrameGrabError("Connection refused")], REF: [scene(1)]})
        for i in range(5):
            assert mon.check_picture(20.0 * i) is None
        errors = [r for r in log_records if r.levelname == "ERROR"]
        assert len(errors) == 1 and "cannot verify the live view" in errors[0].getMessage()
        assert restarter.calls == 0 and not mon.picture_frozen

    def test_restart_failure_is_logged_and_checks_go_on(self, config, log_records) -> None:
        restarter = MockRestarter(fail_with="go2rtc unreachable")
        mon, _, _, _ = make_monitor(config, {LIVE: [scene(99)], REF: [scene(s) for s in range(6)]}, restarter)
        for i in range(4):
            mon.check_picture(20.0 * i)
        assert restarter.calls == 1 and mon.picture_frozen
        assert any(r.levelname == "ERROR" and "restart FAILED" in r.getMessage() for r in log_records)

    def test_notifier_failure_does_not_break_the_check(self, config) -> None:
        mon, restarter, notifier, _ = make_monitor(config, {LIVE: [scene(99)], REF: [scene(s) for s in range(6)]})
        notifier.send.side_effect = OSError("ntfy down")
        for i in range(4):
            mon.check_picture(20.0 * i)
        assert mon.picture_frozen and restarter.calls == 1

    def test_shape_mismatch_is_skipped(self, config) -> None:
        mon, _, _, _ = make_monitor(config, {LIVE: [np.zeros((10, 10), np.uint8)], REF: [scene(1)]})
        assert mon.check_picture(0.0) is None


class TestStep:
    @staticmethod
    def at(hour: int, minute: int = 0, second: int = 0, day: int = 22) -> float:
        return dt.datetime(2026, 12, day, hour, minute, second).timestamp()

    def test_daily_restart_fires_at_the_configured_time_once_a_day(self, config) -> None:
        config.picture_check_enabled = False
        mon, restarter, _, _ = make_monitor(config, {})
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
        mon, restarter, _, _ = make_monitor(config, {})
        mon.step(self.at(19, 0))
        mon.step(self.at(23, 59))
        assert restarter.calls == 0
        mon.step(self.at(18, 0, day=23))
        assert restarter.calls == 1

    def test_daily_restart_disabled(self, config) -> None:
        config.daily_restart_enabled = False
        config.picture_check_enabled = False
        mon, restarter, _, _ = make_monitor(config, {})
        for h in range(24):
            mon.step(self.at(h))
        assert restarter.calls == 0

    def test_picture_check_runs_on_its_interval_and_pauses_after_a_restart(self, config) -> None:
        config.daily_restart_enabled = False
        room = scene(3)
        mon, restarter, _, _ = make_monitor(config, {LIVE: [room], REF: [room]})
        grabber = mon._grabber
        t0 = self.at(12)
        for s in range(0, 61):  # one step per second for a minute
            mon.step(t0 + s)
        assert len(grabber.calls) == 2 * 4  # checks at 0, 20, 40, 60 s; 2 grabs each
        mon._restart(t0 + 61, "test")
        before = len(grabber.calls)
        for s in range(62, 61 + 60):  # within restart_grace_s
            mon.step(t0 + s)
        assert len(grabber.calls) == before
        mon.step(t0 + 61 + 60)
        assert len(grabber.calls) == before + 2

    def test_picture_check_disabled_never_grabs(self, config) -> None:
        config.picture_check_enabled = False
        config.daily_restart_enabled = False
        mon, _, _, _ = make_monitor(config, {LIVE: [scene(1)], REF: [scene(1)]})
        for s in range(100):
            mon.step(self.at(12) + s)
        assert mon._grabber.calls == []


def test_thread_lifecycle(config) -> None:
    room = scene(3)
    mon, _, _, _ = make_monitor(config, {LIVE: [room], REF: [room]})
    mon.start()
    try:
        assert mon.is_alive()
    finally:
        mon.stop()
    assert not mon.is_alive()
