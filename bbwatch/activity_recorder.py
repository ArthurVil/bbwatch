"""Activity recorder: what happened in the room, every 0.5 s, all day.

The main loop calls `observe()` at 20 Hz with the current sound level, motion
level, alert state and camera mode. That only updates in-memory accumulators
under a lock (no I/O). A background thread closes one sample every
`interval_s` (average and peak of the observations since the previous one)
and appends the buffered rows to disk every `flush_interval_s`.

Files, under `activity.directory` (default data_dir/activity):

- `YYYY-MM-DD.csv`: one row per sample (local date of the sample)::

      ts,sound_avg,sound_peak,motion_avg,motion_peak,alert,source,camera

  `alert` is the alert state (idle/triggered/cooldown), `source` what is
  hot (audio/motion/both), `camera` ir/color. A row with empty levels
  means no observation arrived in that interval (main loop stalled).
  Days before today are gzipped (`.csv.gz`) and deleted after `keep_days`.
- `minutes/YYYY-MM.csv`: one row per minute, kept forever::

      minute,sound_avg,sound_peak,motion_avg,motion_peak,alert_s,ir_s,samples

This is the raw material for sleep analysis (night length, wake-ups,
comparisons between nights). It never affects monitoring: write errors are
logged and reported through `is_healthy()`, the buffer is bounded, and the
main loop never waits for the disk.
"""

import csv
import datetime as dt
import gzip
import logging
import re
import shutil
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from bbwatch.config import ActivityConfig

LOGGER = logging.getLogger(__name__)

SAMPLE_HEADER = ["ts", "sound_avg", "sound_peak", "motion_avg", "motion_peak", "alert", "source", "camera"]
MINUTE_HEADER = ["minute", "sound_avg", "sound_peak", "motion_avg", "motion_peak", "alert_s", "ir_s", "samples"]
_DAY_FILE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.csv(\.gz)?$")
# At most this many unwritten samples are kept while the disk fails (2 h at 0.5 s).
MAX_BUFFERED = 14_400


@dataclass
class Sample:
    """One closed interval."""

    ts: float
    sound_avg: float | None
    sound_peak: float | None
    motion_avg: float | None
    motion_peak: float | None
    alert: str
    source: str
    camera: str

    def row(self) -> list[str]:
        def f(v: float | None, digits: int) -> str:
            return "" if v is None else f"{v:.{digits}f}"

        return [
            f"{self.ts:.2f}",
            f(self.sound_avg, 5),
            f(self.sound_peak, 5),
            f(self.motion_avg, 3),
            f(self.motion_peak, 3),
            self.alert,
            self.source,
            self.camera,
        ]


@dataclass
class _Accumulator:
    n: int = 0
    sound_sum: float = 0.0
    sound_peak: float = 0.0
    motion_sum: float = 0.0
    motion_peak: float = 0.0
    alert: str = ""
    source: str = ""
    camera: str = ""


@dataclass
class _Minute:
    start: float
    samples: list[Sample] = field(default_factory=list)

    def row(self, interval_s: float) -> list[str]:
        sounds = [s.sound_avg for s in self.samples if s.sound_avg is not None]
        sound_peaks = [s.sound_peak for s in self.samples if s.sound_peak is not None]
        motions = [s.motion_avg for s in self.samples if s.motion_avg is not None]
        motion_peaks = [s.motion_peak for s in self.samples if s.motion_peak is not None]

        def avg(v: list[float], digits: int) -> str:
            return f"{sum(v) / len(v):.{digits}f}" if v else ""

        def peak(v: list[float], digits: int) -> str:
            return f"{max(v):.{digits}f}" if v else ""

        alert_s = sum(interval_s for s in self.samples if s.alert == "triggered")
        ir_s = sum(interval_s for s in self.samples if s.camera == "ir")
        return [
            dt.datetime.fromtimestamp(self.start).strftime("%Y-%m-%d %H:%M"),
            avg(sounds, 5),
            peak(sound_peaks, 5),
            avg(motions, 3),
            peak(motion_peaks, 3),
            f"{alert_s:.1f}",
            f"{ir_s:.1f}",
            str(len(self.samples)),
        ]


class ActivityRecorder:
    """Records activity samples to daily CSV files from its own thread."""

    def __init__(self, config: ActivityConfig, clock: Callable[[], float] = time.time) -> None:
        self._config = config
        self._dir = Path(config.directory)
        self._clock = clock
        self._lock = threading.Lock()  # guards _acc only (main loop <-> recorder thread)
        self._acc = _Accumulator()
        # Recorder thread only:
        self._pending: list[Sample] = []
        self._minute: _Minute | None = None
        self._pending_minutes: list[list[str]] = []
        self._write_failures = 0
        self._error_logged_at = float("-inf")
        self._housekept_day: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # --- main loop -----------------------------------------------------

    def observe(
        self, sound: float, motion: float, alert: str, source: str | None, camera: str | None
    ) -> None:
        """Record the current state. Called at 20 Hz from the main loop; no I/O."""
        with self._lock:
            a = self._acc
            a.n += 1
            a.sound_sum += sound
            a.sound_peak = max(a.sound_peak, sound) if a.n > 1 else sound
            a.motion_sum += motion
            a.motion_peak = max(a.motion_peak, motion) if a.n > 1 else motion
            # Most significant state seen in the interval wins.
            if a.alert != "triggered":
                a.alert = alert
            if source:
                a.source = "both" if a.source and a.source != source else source
            if camera:
                a.camera = camera

    # --- health ----------------------------------------------------------

    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def is_healthy(self) -> bool:
        """False when the thread died or the last write failed."""
        return (self._thread is None or self._thread.is_alive()) and self._write_failures == 0

    # --- recorder thread -----------------------------------------------

    def start(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        (self._dir / "minutes").mkdir(exist_ok=True)
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="ActivityRecorder", daemon=True)
        self._thread.start()
        LOGGER.info(
            f"Activity recorder: every {self._config.interval_s} s to {self._dir} "
            f"(kept {self._config.keep_days} days, per-minute summaries forever)"
        )

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        self.close_sample(self._clock())
        self.flush()

    def close_sample(self, now: float) -> Sample:
        """Close the current interval into a Sample (also feeds the minute summary)."""
        with self._lock:
            a, self._acc = self._acc, _Accumulator()
        if a.n:
            sample = Sample(
                now, a.sound_sum / a.n, a.sound_peak, a.motion_sum / a.n, a.motion_peak, a.alert, a.source, a.camera
            )
        else:
            sample = Sample(now, None, None, None, None, "", "", "")
        self._pending.append(sample)
        if len(self._pending) > MAX_BUFFERED:
            del self._pending[: len(self._pending) - MAX_BUFFERED]
        minute_start = now - (now % 60.0)
        if self._minute is not None and self._minute.start != minute_start:
            self._pending_minutes.append(self._minute.row(self._config.interval_s))
            self._minute = None
        if self._minute is None:
            self._minute = _Minute(minute_start)
        self._minute.samples.append(sample)
        return sample

    def flush(self) -> None:
        """Append pending samples and finished minutes to disk."""
        if not self._pending and not self._pending_minutes:
            return
        try:
            by_day: dict[str, list[Sample]] = {}
            for s in self._pending:
                by_day.setdefault(dt.date.fromtimestamp(s.ts).isoformat(), []).append(s)
            for day, samples in by_day.items():
                self._append(self._dir / f"{day}.csv", SAMPLE_HEADER, [s.row() for s in samples])
            by_month: dict[str, list[list[str]]] = {}
            for r in self._pending_minutes:
                by_month.setdefault(r[0][:7], []).append(r)
            for month, rows in by_month.items():
                self._append(self._dir / "minutes" / f"{month}.csv", MINUTE_HEADER, rows)
        except OSError as e:
            self._write_failures += 1
            now = time.monotonic()
            if now - self._error_logged_at >= 60.0:
                self._error_logged_at = now
                LOGGER.error(
                    f"Activity recorder cannot write to {self._dir}: {e} "
                    f"({len(self._pending)} samples kept in memory, max {MAX_BUFFERED})"
                )
            return
        if self._write_failures:
            LOGGER.info(f"Activity recorder writing again after {self._write_failures} failed attempt(s)")
        self._write_failures = 0
        self._pending.clear()
        self._pending_minutes.clear()

    @staticmethod
    def _append(path: Path, header: list[str], rows: list[list[str]]) -> None:
        new = not path.exists()
        with path.open("a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(header)
            w.writerows(rows)

    def housekeeping(self, today: dt.date) -> None:
        """Gzip finished days, delete days older than keep_days."""
        oldest = today - dt.timedelta(days=self._config.keep_days)
        for path in sorted(self._dir.iterdir()):
            m = _DAY_FILE.match(path.name)
            if not m:
                continue
            day = dt.date.fromisoformat(m.group(1))
            try:
                if day < oldest:
                    path.unlink()
                    LOGGER.info(f"Activity recorder: deleted {path.name} (older than {self._config.keep_days} days)")
                elif day < today and not m.group(2):
                    gz = path.with_name(path.name + ".gz")
                    with path.open("rb") as src, gzip.open(gz, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    path.unlink()
            except OSError as e:
                LOGGER.error(f"Activity recorder housekeeping failed on {path.name}: {e}")

    def step(self, now: float, next_flush: float) -> float:
        """One tick of the thread: close a sample; flush and housekeep when due."""
        self.close_sample(now)
        if now >= next_flush:
            self.flush()
            next_flush = now + self._config.flush_interval_s
            today = dt.date.fromtimestamp(now)
            if today.isoformat() != self._housekept_day:
                self._housekept_day = today.isoformat()
                self.housekeeping(today)
        return next_flush

    def _run(self) -> None:
        interval = self._config.interval_s
        next_tick = self._clock() + interval
        next_flush = self._clock() + self._config.flush_interval_s
        while not self._stop.wait(max(0.0, next_tick - self._clock())):
            now = self._clock()
            try:
                next_flush = self.step(now, next_flush)
            except Exception as e:  # never die silently
                LOGGER.exception(f"Activity recorder error: {e}")
            next_tick += interval
            if next_tick < now:  # fell behind (suspend, clock jump): resync
                next_tick = now + interval
