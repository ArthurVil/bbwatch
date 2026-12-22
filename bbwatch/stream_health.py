"""Live-view health: daily go2rtc restart and frozen-picture check.

Two jobs share one background thread (`StreamHealthMonitor`):

- **Daily restart.** Restart go2rtc through its API at a fixed local time
  (default 18:00, before bedtime): cheap insurance against slow drifts.
- **Picture check (camera clock).** The babycam stream can look alive while
  its camera picture is frozen: go2rtc's ffmpeg composites bbwatch's overlay
  over the camera, and when that ffmpeg's camera input died the overlay kept
  updating over the last camera frame (2026-12-21 and 2026-12-22). Comparing
  picture content can't catch this while the baby sleeps: a frozen picture
  and the room with the baby in another position correlated at 0.985.

  So go2rtc stamps the date/time onto each *camera* frame, before the
  overlay (deploy/go2rtc-host.yaml). That clock only advances when a real
  camera frame arrives. Every `picture_check_interval_s` this grabs the
  clock region of the watched stream and correlates it with the previous
  grab (alert tints don't change the score):

  - below `alive_threshold`: the clock moved, the picture is live;
  - at or above `still_threshold`: the clock stopped (frozen evidence);
  - in between: inconclusive (e.g. no clock drawn and a still room).

  `frozen_after_checks` consecutive pieces of evidence mark the picture
  frozen: ERROR log, notifier, overlay banner callback, and (if
  `auto_restart`) a go2rtc restart, rate-limited by `min_restart_interval_s`.
  Until the clock has been seen ticking once ("armed"), a stopped clock may
  also mean the camera clock is missing from the go2rtc config: it is
  reported as such and restarts go2rtc at most once, never in a loop.

Health: `is_alive()` for the thread, `picture_frozen` for the verdict;
`BabyMonitor` polls both and logs at ERROR.
"""

import datetime as dt
import enum
import logging
import threading
import time
from collections.abc import Callable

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


def normalized_correlation(a: np.ndarray, b: np.ndarray) -> float | None:
    """Pearson correlation of two equally-shaped arrays; None if either is flat."""
    if a.shape != b.shape:
        raise ValueError(f"shape mismatch {a.shape} vs {b.shape}")
    da = a.astype(np.float64) - a.mean()
    db = b.astype(np.float64) - b.mean()
    denom = float(np.sqrt((da * da).sum() * (db * db).sum()))
    if denom == 0.0:
        return None
    return float((da * db).sum() / denom)


class Verdict(enum.Enum):
    """Outcome of one clock check."""

    TICKING = "ticking"  # the camera clock changed: live picture
    STOPPED = "stopped"  # the camera clock did not change: frozen evidence
    INCONCLUSIVE = "inconclusive"  # first grab, flat region, or in-between score


def judge(similarity: float | None, contrast: float, config: StreamHealthConfig) -> Verdict:
    """Classify one check from the clock-region correlation with the previous grab (pure)."""
    if similarity is None or contrast < config.min_contrast:
        return Verdict.INCONCLUSIVE
    if similarity < config.alive_threshold:
        return Verdict.TICKING
    if similarity >= config.still_threshold:
        return Verdict.STOPPED
    return Verdict.INCONCLUSIVE


class StreamHealthMonitor:
    """Background thread: daily go2rtc restart + frozen-picture (camera clock) check."""

    def __init__(
        self,
        config: StreamHealthConfig,
        live_url: str,
        grabber: FrameGrabber,
        restarter: StreamRestarter,
        notifier: Notifier,
        on_frozen_change: Callable[[bool], None] | None = None,
    ) -> None:
        """Initialize the monitor.

        Args:
            config: stream_health settings.
            live_url: Stream the parents watch (babycam).
            grabber: Grabs the camera-clock region of one frame, in grey.
            restarter: Restarts go2rtc.
            notifier: Text notifications (may be a no-op).
            on_frozen_change: Called with True/False when the verdict flips
                (from this thread; must be thread-safe and fast).
        """
        self._config = config
        self._live_url = live_url
        self._grabber = grabber
        self._restarter = restarter
        self._notifier = notifier
        self._on_frozen_change = on_frozen_change

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

        # Owned by the monitor thread. `_frozen` is also read by the main
        # loop through `picture_frozen` (a single bool: atomic read).
        self._frozen = False
        self._armed = False  # camera clock seen ticking at least once
        self._unarmed_restart_done = False
        self._evidence = 0
        self._previous: np.ndarray | None = None
        self._grab_failures = 0
        self._next_check_at = 0.0
        self._pause_until = 0.0
        self._last_restart_at: float | None = None
        self._next_daily_at: float | None = None

    # --- lifecycle -------------------------------------------------------

    def start(self) -> None:
        """Start the background thread."""
        self._thread = threading.Thread(target=self._run, daemon=True, name="stream-health")
        self._thread.start()
        c = self._config
        LOGGER.info(
            "Stream health started: daily restart "
            + (f"at {c.daily_restart_time}" if c.daily_restart_enabled else "OFF")
            + ", camera-clock check "
            + (
                f"every {c.picture_check_interval_s:.0f} s on {self._live_url} "
                f"(region {c.clock_region}, auto_restart={'on' if c.auto_restart else 'off'})"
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
        """Grab the camera clock, judge it against the previous grab and act.

        Returns the verdict, or None if the grab failed.
        """
        try:
            current = self._grabber.grab(self._live_url)
        except FrameGrabError as e:
            self._grab_failures += 1
            if self._grab_failures == GRAB_FAILURES_BEFORE_ERROR:
                LOGGER.error(
                    f"Picture check: {self._grab_failures} failed grabs in a row, cannot verify the live view: {e}"
                )
            else:
                LOGGER.warning(f"Picture check: grab failed: {e}")
            return None
        if self._grab_failures >= GRAB_FAILURES_BEFORE_ERROR:
            LOGGER.info("Picture check: grabbing frames again")
        self._grab_failures = 0

        previous, self._previous = self._previous, current
        if previous is None or previous.shape != current.shape:
            return Verdict.INCONCLUSIVE
        similarity = normalized_correlation(previous, current)
        contrast = float(current.std())
        verdict = judge(similarity, contrast, self._config)
        detail = f"similarity={'n/a' if similarity is None else f'{similarity:.4f}'} contrast={contrast:.1f}"
        LOGGER.debug(f"Picture check: camera clock {verdict.value} ({detail})")

        if verdict == Verdict.TICKING:
            self._evidence = 0
            if not self._armed:
                LOGGER.info("Picture check: camera clock seen ticking, freeze detection armed")
                self._armed = True
            if self._frozen:
                self._set_frozen(False, f"camera clock is ticking again ({detail})")
        elif verdict == Verdict.STOPPED:
            self._on_stopped(now, detail)
        return verdict

    def _on_stopped(self, now: float, detail: str) -> None:
        self._evidence += 1
        LOGGER.warning(
            f"Picture check: camera clock did not move "
            f"({self._evidence}/{self._config.frozen_after_checks}, {detail})"
        )
        if self._evidence < self._config.frozen_after_checks:
            return
        if not self._frozen:
            why = detail if self._armed else f"{detail}; clock never seen ticking: frozen since start, or no camera clock"
            self._set_frozen(True, why)
        if not (self._config.auto_restart and self._restart_allowed(now)):
            return
        if self._armed:
            self._restart(now, "frozen live picture")
        elif not self._unarmed_restart_done:
            # Can't tell "frozen" from "no camera clock": one attempt only.
            self._unarmed_restart_done = True
            self._restart(now, "camera clock not moving since start (one attempt)")

    def _restart_allowed(self, now: float) -> bool:
        return self._last_restart_at is None or now - self._last_restart_at >= self._config.min_restart_interval_s

    def _set_frozen(self, frozen: bool, detail: str) -> None:
        self._frozen = frozen
        if frozen:
            LOGGER.error(
                f"LIVE PICTURE FROZEN on {self._live_url}: the camera clock stopped ({detail}). "
                "Parents may be watching a still image."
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
        self._previous = None
        self._evidence = 0
        try:
            self._restarter.restart()
        except RuntimeError as e:
            LOGGER.error(f"go2rtc restart FAILED ({reason}): {e}")
            return
        LOGGER.info(
            f"go2rtc restart requested ({reason}); picture checks resume in {self._config.restart_grace_s:.0f} s"
        )
