"""Live-view health: daily go2rtc restart and frozen-picture check.

Two jobs share one background thread (`StreamHealthMonitor`):

- **Daily restart.** Restart go2rtc through its API at a fixed local time
  (default 18:00, before bedtime): cheap insurance against slow drifts.
- **Picture check.** The babycam stream can look alive while its camera
  picture is frozen: go2rtc's ffmpeg composites bbwatch's overlay (clock,
  alert tints) over the camera, and when that ffmpeg's camera input died the
  overlay kept updating over the last camera frame (2026-12-21 and
  2026-12-22). Byte counters (`StreamWatchdog`) can't see this. Every
  `picture_check_interval_s` this grabs one small grey frame from the
  watched stream (babycam) and one from the camera's own stream (raw_video)
  and compares them with normalized correlation over the rows the overlay
  never draws on. Correlation ignores the overlay's alert tints (a uniform
  alpha blend is an affine change of grey levels).

  A check is *frozen evidence* only when the watched picture differs from
  the camera AND has not changed since the previous check. A picture that
  keeps changing is alive even if it lags the camera, so a moving baby
  can't trigger a false alarm. `frozen_after_checks` consecutive pieces of
  evidence mark the picture frozen: ERROR log, notifier, overlay banner,
  and (if `auto_restart`) a go2rtc restart, rate-limited by
  `min_restart_interval_s`. A static scene can't be judged (a frozen copy
  of a still picture is identical to it); detection happens as soon as
  something moves or the light changes.

Health: `is_alive()` for the thread, `picture_frozen` for the verdict;
`BabyMonitor` polls both and logs at ERROR.
"""

import datetime as dt
import enum
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import numpy as np

from bbwatch.config import StreamHealthConfig
from bbwatch.go2rtc_api import StreamRestarter
from bbwatch.notifier import Notifier
from bbwatch.recording import FrameGrabber, FrameGrabError

LOGGER = logging.getLogger(__name__)

# After this many consecutive failed grabs, log at ERROR (once) instead of WARNING.
GRAB_FAILURES_BEFORE_ERROR = 3


def next_daily_time(after: dt.datetime, hhmm: str) -> dt.datetime:
    """First local datetime strictly after `after` whose clock time is `hhmm`.

    `after` is naive local time. Computing from the calendar (not "+24 h")
    keeps the restart at the same wall-clock time across DST changes.
    """
    hour, minute = (int(x) for x in hhmm.split(":"))
    candidate = after.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= after:
        candidate = (candidate + dt.timedelta(days=1)).replace(hour=hour, minute=minute)
    return candidate


def band_rows(frame: np.ndarray, band: tuple[float, float]) -> np.ndarray:
    """The rows of `frame` between the band fractions, as float64."""
    h = frame.shape[0]
    return frame[int(band[0] * h) : max(int(band[1] * h), int(band[0] * h) + 1)].astype(np.float64)


def normalized_correlation(a: np.ndarray, b: np.ndarray) -> float | None:
    """Pearson correlation of two equally-shaped arrays; None if either is flat."""
    if a.shape != b.shape:
        raise ValueError(f"shape mismatch {a.shape} vs {b.shape}")
    da = a - a.mean()
    db = b - b.mean()
    denom = float(np.sqrt((da * da).sum() * (db * db).sum()))
    if denom == 0.0:
        return None
    return float((da * db).sum() / denom)


class Verdict(enum.Enum):
    """Outcome of one picture check."""

    MATCH = "match"  # watched picture shows what the camera shows
    FROZEN_EVIDENCE = "frozen_evidence"  # differs from the camera and stopped changing
    LAGGING = "lagging"  # differs from the camera but still changing: alive
    INCONCLUSIVE = "inconclusive"  # flat picture, or no previous frame to judge stillness


@dataclass(frozen=True)
class PictureScore:
    """Measurements of one check."""

    match: float | None  # correlation(watched, camera)
    still: float | None  # correlation(watched, previous watched); None on first check
    contrast: float  # grey-level std of the camera band

    def describe(self) -> str:
        def f(v: float | None) -> str:
            return "n/a" if v is None else f"{v:.3f}"

        return f"match={f(self.match)} still={f(self.still)} contrast={self.contrast:.1f}"


def judge(score: PictureScore, config: StreamHealthConfig) -> Verdict:
    """Classify one check (pure; see module docstring)."""
    if score.contrast < config.min_contrast or score.match is None:
        return Verdict.INCONCLUSIVE
    if score.match >= config.match_threshold:
        return Verdict.MATCH
    if score.still is None:
        return Verdict.INCONCLUSIVE
    if score.still >= config.still_threshold:
        return Verdict.FROZEN_EVIDENCE
    return Verdict.LAGGING


def score_pictures(
    live: np.ndarray, reference: np.ndarray, previous_live: np.ndarray | None, band: tuple[float, float]
) -> PictureScore:
    """Measure one check over the overlay-free band."""
    live_b = band_rows(live, band)
    ref_b = band_rows(reference, band)
    still = None
    if previous_live is not None and previous_live.shape == live.shape:
        still = normalized_correlation(live_b, band_rows(previous_live, band))
    return PictureScore(match=normalized_correlation(live_b, ref_b), still=still, contrast=float(ref_b.std()))


class StreamHealthMonitor:
    """Background thread: daily go2rtc restart + frozen-picture check."""

    def __init__(
        self,
        config: StreamHealthConfig,
        live_url: str,
        reference_url: str,
        band: tuple[float, float],
        grabber: FrameGrabber,
        restarter: StreamRestarter,
        notifier: Notifier,
        on_frozen_change: Callable[[bool], None] | None = None,
    ) -> None:
        """Initialize the monitor.

        Args:
            config: stream_health settings.
            live_url: Stream the parents watch (babycam).
            reference_url: The camera's own stream (raw_video).
            band: (top, bottom) row fractions free of overlay drawings.
            grabber: Grabs one grey frame per URL.
            restarter: Restarts go2rtc.
            notifier: Text notifications (may be a no-op).
            on_frozen_change: Called with True/False when the verdict flips
                (from this thread; must be thread-safe and fast).
        """
        self._config = config
        self._live_url = live_url
        self._reference_url = reference_url
        self._band = band
        self._grabber = grabber
        self._restarter = restarter
        self._notifier = notifier
        self._on_frozen_change = on_frozen_change

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._pool: ThreadPoolExecutor | None = None

        # Owned by the monitor thread. `_frozen` is also read by the main
        # loop through `picture_frozen` (a single bool: atomic read).
        self._frozen = False
        self._evidence = 0
        self._previous_live: np.ndarray | None = None
        self._grab_failures = 0
        self._next_check_at = 0.0
        self._pause_until = 0.0
        self._last_restart_at: float | None = None
        self._next_daily_at: float | None = None

    # --- lifecycle -------------------------------------------------------

    def start(self) -> None:
        """Start the background thread."""
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="frame-grab")
        self._thread = threading.Thread(target=self._run, daemon=True, name="stream-health")
        self._thread.start()
        c = self._config
        LOGGER.info(
            "Stream health started: daily restart "
            + (f"at {c.daily_restart_time}" if c.daily_restart_enabled else "OFF")
            + ", picture check "
            + (
                f"every {c.picture_check_interval_s:.0f} s ({self._live_url} vs {self._reference_url}, "
                f"auto_restart={'on' if c.auto_restart else 'off'})"
                if c.picture_check_enabled
                else "OFF"
            )
        )

    def stop(self) -> None:
        """Stop the thread (bounded wait)."""
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=self._config.grab_timeout_s + 5)
            self._thread = None
        if self._pool:
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._pool = None

    def is_alive(self) -> bool:
        """True while the background thread runs."""
        return self._thread is not None and self._thread.is_alive()

    @property
    def picture_frozen(self) -> bool:
        """True while the watched picture is judged frozen."""
        return self._frozen

    def _run(self) -> None:
        """Loop: one `step` per second. Errors are logged, never fatal."""
        while not self._stop.wait(1.0):
            try:
                self.step(time.time())
            except Exception:
                LOGGER.exception("Stream health step failed")

    # --- logic (called directly by tests) --------------------------------

    def step(self, now: float) -> None:
        """Run whatever is due at `now` (epoch seconds)."""
        c = self._config
        if c.daily_restart_enabled:
            if self._next_daily_at is None:
                self._next_daily_at = self._daily_after(now)
            elif now >= self._next_daily_at:
                self._next_daily_at = self._daily_after(now)
                self._restart(now, f"daily restart ({c.daily_restart_time})")

        if c.picture_check_enabled and now >= self._next_check_at and now >= self._pause_until:
            self._next_check_at = now + c.picture_check_interval_s
            self.check_picture(now)

    def _daily_after(self, now: float) -> float:
        when = next_daily_time(dt.datetime.fromtimestamp(now), self._config.daily_restart_time)
        return when.timestamp()

    def check_picture(self, now: float) -> Verdict | None:
        """Grab both pictures, judge them and act. Returns the verdict (None if grabs failed)."""
        try:
            live, reference = self._grab_pair()
        except FrameGrabError as e:
            self._grab_failures += 1
            if self._grab_failures == GRAB_FAILURES_BEFORE_ERROR:
                LOGGER.error(f"Picture check: {self._grab_failures} failed grabs in a row, cannot verify the live view: {e}")
            else:
                LOGGER.warning(f"Picture check: grab failed: {e}")
            return None
        if self._grab_failures >= GRAB_FAILURES_BEFORE_ERROR:
            LOGGER.info("Picture check: grabbing frames again")
        self._grab_failures = 0

        if live.shape != reference.shape:
            LOGGER.warning(f"Picture check: frame shapes differ {live.shape} vs {reference.shape}; skipped")
            return None

        score = score_pictures(live, reference, self._previous_live, self._band)
        self._previous_live = live
        verdict = judge(score, self._config)
        LOGGER.debug(f"Picture check: {verdict.value} {score.describe()}")

        if verdict == Verdict.MATCH:
            self._evidence = 0
            if self._frozen:
                self._set_frozen(False, f"live picture matches the camera again ({score.describe()})")
        elif verdict == Verdict.FROZEN_EVIDENCE:
            self._evidence += 1
            LOGGER.warning(
                f"Picture check: live picture differs from the camera and is not changing "
                f"({self._evidence}/{self._config.frozen_after_checks}, {score.describe()})"
            )
            if self._evidence >= self._config.frozen_after_checks and not self._frozen:
                self._set_frozen(True, score.describe())
            if self._frozen and self._config.auto_restart and self._restart_allowed(now):
                self._restart(now, "frozen live picture")
        elif verdict == Verdict.LAGGING:
            self._evidence = 0
        return verdict

    def _grab_pair(self) -> tuple[np.ndarray, np.ndarray]:
        """Grab live and reference frames concurrently (closest in time)."""
        if self._pool is None:  # direct calls (tests) without start()
            return self._grabber.grab(self._live_url), self._grabber.grab(self._reference_url)
        live_f = self._pool.submit(self._grabber.grab, self._live_url)
        ref_f = self._pool.submit(self._grabber.grab, self._reference_url)
        return live_f.result(), ref_f.result()

    def _restart_allowed(self, now: float) -> bool:
        return self._last_restart_at is None or now - self._last_restart_at >= self._config.min_restart_interval_s

    def _set_frozen(self, frozen: bool, detail: str) -> None:
        self._frozen = frozen
        if frozen:
            LOGGER.error(
                f"LIVE PICTURE FROZEN on {self._live_url}: it no longer matches the camera "
                f"({detail}). Parents may be watching a still image."
            )
            self._notify(self._config.frozen_message)
        else:
            LOGGER.info(f"Live picture recovered: {detail}")
            self._notify(self._config.recovered_message)
        if self._on_frozen_change is not None:
            try:
                self._on_frozen_change(frozen)
            except Exception:
                LOGGER.exception("on_frozen_change callback failed")

    def _notify(self, message: str) -> None:
        try:
            self._notifier.send(message)
        except Exception as e:
            LOGGER.error(f"Notification failed: {e}")

    def _restart(self, now: float, reason: str) -> None:
        """Restart go2rtc; pause picture checks while streams come back."""
        LOGGER.warning(f"Restarting go2rtc: {reason}")
        self._last_restart_at = now
        self._pause_until = now + self._config.restart_grace_s
        self._previous_live = None
        self._evidence = 0
        try:
            self._restarter.restart()
        except RuntimeError as e:
            LOGGER.error(f"go2rtc restart FAILED ({reason}): {e}")
            return
        LOGGER.info(f"go2rtc restart requested ({reason}); picture checks resume in {self._config.restart_grace_s:.0f} s")
