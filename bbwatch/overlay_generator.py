"""Dynamic overlay generator.

Generates real-time video overlays with status information, timestamps,
and visualization plots, writing directly to a named pipe for FFmpeg.
"""

import logging
import os
import select
import threading
import time
from collections import deque
from pathlib import Path
from typing import NamedTuple

import cv2
import numpy as np

from bbwatch.latency import LatencyTracker, StageTimer

LOGGER = logging.getLogger(__name__)


class OverlayState(NamedTuple):
    """Current state for overlay generation."""

    motion_detected: bool
    audio_alert: bool
    motion_level: float
    audio_level: float
    latency_ms: float | None = None


class OverlayGenerator:
    """Generates and writes overlay frames to a pipe."""

    # Layout Constraints
    WIDTH: int = 640
    HEIGHT: int = 480
    PLOT_WIDTH: int = 200
    PLOT_HEIGHT: int = 80
    MARGIN: int = 10
    # Lowest pixel row the top-left text block (timestamp, info, latency)
    # can reach, and the extra rows above the plot taken by its labels.
    TEXT_BOTTOM_PX: int = 105
    PLOT_LABEL_PX: int = 20

    # Colors (RGBA — matches FFmpeg's rawvideo pixel_format directly, so
    # generate_frame() never needs a BGRA->RGBA conversion pass over the
    # full canvas; cv2 draws whatever channel values it's given, it has no
    # opinion on which convention they represent).
    COLOR_RED: tuple[int, int, int, int] = (255, 0, 0, 100)
    COLOR_YELLOW: tuple[int, int, int, int] = (255, 255, 0, 100)
    COLOR_PURPLE: tuple[int, int, int, int] = (128, 0, 255, 100)
    COLOR_TRANSPARENT: tuple[int, int, int, int] = (0, 0, 0, 0)
    COLOR_BG_PLOT: tuple[int, int, int, int] = (0, 0, 0, 100)
    COLOR_LINE_MOTION: tuple[int, int, int, int] = (0, 255, 0, 255)
    COLOR_LINE_AUDIO: tuple[int, int, int, int] = (0, 255, 255, 255)
    COLOR_TEXT_TIMESTAMP: tuple[int, int, int, int] = (255, 255, 255, 255)
    COLOR_TEXT_INFO: tuple[int, int, int, int] = (200, 200, 200, 255)
    COLOR_BANNER_TEXT: tuple[int, int, int, int] = (255, 40, 40, 255)
    COLOR_BANNER_BG: tuple[int, int, int, int] = (0, 0, 0, 200)

    def __init__(
        self,
        pipe_path: Path,
        width: int = 640,
        height: int = 480,
        fps: int = 5,
        history_len: int = 50,
        latency_report_interval_s: float = 10.0,
        drop_stale_frames: bool = True,
        draw_clock: bool = True,
    ) -> None:
        """Initialize overlay generator.

        Args:
            pipe_path: Path to the named pipe.
            width: Image width.
            height: Image height.
            fps: Target frames per second.
            history_len: Number of data points to keep for plotting.
            latency_report_interval_s: Seconds between latency summaries.
            drop_stale_frames: True (default) drops a frame when the pipe
                reader isn't ready, always sending the freshest state next
                pass — bounded latency, some loss. False waits for the
                reader instead, delivering every frame with no loss but
                latency that grows unbounded if the reader falls behind.
            draw_clock: Draw the date/time top-left. False when go2rtc
                stamps the camera clock there instead.
        """
        self.pipe_path = Path(pipe_path)
        self.width = width
        self.height = height
        self.fps = fps
        self.history_len = history_len
        self.running = False
        self.drop_stale_frames = drop_stale_frames
        # False when go2rtc stamps the clock on the camera picture instead.
        self.draw_clock = draw_clock
        self._latency = LatencyTracker("overlay", report_interval_s=latency_report_interval_s, track_drops=True)

        # History for plotting
        self.motion_history = deque([0.0] * self.history_len, maxlen=self.history_len)
        self.audio_history = deque([0.0] * self.history_len, maxlen=self.history_len)

        # Current state
        self._state = OverlayState(False, False, 0.0, 0.0)
        # Warning line drawn bottom-left (None = none). Set from other threads
        # via set_banner(); read under _lock in generate_frame().
        self._banner: str | None = None
        self._lock = threading.Lock()

    @classmethod
    def clear_band(cls, height: int) -> tuple[float, float]:
        """Rows the overlay never draws on (except alert tints), as fractions.

        The text block sits at the top and the plot and banner at the
        bottom; everything between is plain (possibly tinted) camera. Used by
        the live-picture check to compare only real camera pixels.

        Returns:
            (top, bottom) as fractions of the frame height, top < bottom.
        """
        top = cls.TEXT_BOTTOM_PX / height
        bottom = (height - cls.PLOT_HEIGHT - cls.MARGIN - cls.PLOT_LABEL_PX) / height
        if bottom - top < 0.2:  # tiny canvas: fall back to the middle third
            return (1 / 3, 2 / 3)
        return (top, bottom)

    def set_banner(self, text: str | None) -> None:
        """Show (or clear, with None) a warning line on the overlay. Thread-safe."""
        with self._lock:
            self._banner = text

    def update_state(
        self,
        motion_detected: bool,
        audio_alert: bool,
        motion_level: float,
        audio_level: float,
        latency_ms: float | None = None,
    ) -> None:
        """Update current system state thread-safely."""
        with self._lock:
            self._state = OverlayState(motion_detected, audio_alert, motion_level, audio_level, latency_ms)
            self.motion_history.append(motion_level)
            self.audio_history.append(min(audio_level * 1000, 100))

    def _get_status_color(self) -> tuple[int, int, int, int]:
        """Get background color based on state (RGBA)."""
        with self._lock:
            state = self._state

        # Red: Motion + Noise
        if state.motion_detected and state.audio_alert:
            return self.COLOR_RED

        # Yellow: Motion only
        if state.motion_detected:
            return self.COLOR_YELLOW

        # Purple: Noise only
        if state.audio_alert:
            return self.COLOR_PURPLE

        # Transparent: Normal
        return self.COLOR_TRANSPARENT

    def _draw_plot_cv2(self, img: np.ndarray) -> None:
        """Draw plot using OpenCV (Faster/Simpler fallback)."""
        h, w = img.shape[:2]
        x_start = w - self.PLOT_WIDTH - self.MARGIN
        y_start = h - self.PLOT_HEIGHT - self.MARGIN

        # Background
        cv2.rectangle(
            img, (x_start, y_start), (x_start + self.PLOT_WIDTH, y_start + self.PLOT_HEIGHT), self.COLOR_BG_PLOT, -1
        )

        with self._lock:
            hist_m = list(self.motion_history)
            hist_a = list(self.audio_history)

        points_m = []
        points_a = []

        for i, val in enumerate(hist_m):
            x = x_start + int(i * self.PLOT_WIDTH / self.history_len)
            y = y_start + self.PLOT_HEIGHT - int((val / 100.0) * self.PLOT_HEIGHT)
            points_m.append((x, y))

        for i, val in enumerate(hist_a):
            x = x_start + int(i * self.PLOT_WIDTH / self.history_len)
            y = y_start + self.PLOT_HEIGHT - int((val / 100.0) * self.PLOT_HEIGHT)
            points_a.append((x, y))

        if len(points_m) > 1:
            cv2.polylines(img, [np.array(points_m)], False, self.COLOR_LINE_MOTION, 1)

        if len(points_a) > 1:
            cv2.polylines(img, [np.array(points_a)], False, self.COLOR_LINE_AUDIO, 1)

        cv2.putText(img, "Motion", (x_start, y_start - 5), cv2.FONT_HERSHEY_SIMPLEX, 0.4, self.COLOR_LINE_MOTION, 1)
        cv2.putText(img, "Audio", (x_start + 60, y_start - 5), cv2.FONT_HERSHEY_SIMPLEX, 0.4, self.COLOR_LINE_AUDIO, 1)

    def generate_frame(self) -> np.ndarray:
        """Generate a single overlay frame.

        Returns a fresh, C-contiguous RGBA array (never a reused buffer) —
        _write_frame streams it directly via memoryview, skipping a
        tobytes() copy; safe only because each call allocates anew.
        """
        # LOGGER.debug("Generating overlay frame")
        # Create transparent base
        img = np.zeros((self.height, self.width, 4), dtype=np.uint8)

        # Apply status color tint
        bg_color = self._get_status_color()
        if bg_color[3] > 0:
            # Create tint layer
            tint = np.full_like(img, bg_color)
            # Simple copy since base is empty
            img = tint

        # Add timestamp (unless go2rtc draws the camera clock in this spot)
        if self.draw_clock:
            ts = time.strftime("%Y-%m-%d %H:%M:%S")
            cv2.putText(img, ts, (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.8, self.COLOR_TEXT_TIMESTAMP, 2)

        with self._lock:
            info = f"Motion: {self._state.motion_level:.1f}%  Audio: {self._state.audio_level:.3f}"
            latency_ms = self._state.latency_ms

        cv2.putText(img, info, (10, 60), cv2.FONT_HERSHEY_SIMPLEX, 0.6, self.COLOR_TEXT_INFO, 1)

        if latency_ms is not None:
            latency_text = f"Detect: {latency_ms:.0f}ms"
            cv2.putText(img, latency_text, (10, 90), cv2.FONT_HERSHEY_SIMPLEX, 0.6, self.COLOR_TEXT_INFO, 1)

        # Draw plot (OpenCV is much faster/stable for this overlay use-case than converting mpl figures)
        self._draw_plot_cv2(img)

        with self._lock:
            banner = self._banner
        if banner:
            y = self.height - 20
            cv2.rectangle(img, (0, y - 28), (self.width - self.PLOT_WIDTH - 2 * self.MARGIN, y + 10), self.COLOR_BANNER_BG, -1)
            cv2.putText(img, banner, (10, y), cv2.FONT_HERSHEY_SIMPLEX, 0.8, self.COLOR_BANNER_TEXT, 2)

        return img

    def _write_frame(self, fd: int, frame_data: np.ndarray) -> None:
        """Write one complete frame to the FIFO, handling short writes.

        A frame (width*height*4 bytes) is far larger than the pipe buffer
        (64 KiB on Linux), so a single os.write() on the non-blocking fd is
        always partial. Once a frame is started it must be written to
        completion: FFmpeg's rawvideo demuxer has no framing markers, so a
        partial frame desyncs the stream permanently.

        One exception: `stop()` clearing `running` mid-write does exit the
        loop early with a partial frame still unsent. That's accepted as a
        shutdown-only edge case — the fd is closed right behind it — rather
        than one this method guards against.

        Raises:
            BrokenPipeError: The reader disconnected mid-frame.
        """
        # frame_data.data (not memoryview(frame_data) — mypy's stubs don't
        # recognize ndarray as satisfying the Buffer protocol, though it
        # does at runtime) is a (height, width, 4)-shaped memoryview.
        # .cast("B") flattens it to 1-D bytes: without it, view[written:]
        # would slice by ROW, not by byte.
        view = frame_data.data.cast("B")
        while view and self.running:
            try:
                written = os.write(fd, view)
                view = view[written:]
            except BlockingIOError:
                # Pipe buffer full — wait until the reader drains it.
                select.select([], [fd], [], 1.0)

    def run_loop(self) -> None:
        """Run the generation loop (blocking)."""
        LOGGER.info(f"Starting overlay loop writing to {self.pipe_path}")

        # Ensure pipe exists
        if not self.pipe_path.exists():
            try:
                if self.pipe_path.exists():
                    self.pipe_path.unlink()  # Cleanup if regular file
                os.mkfifo(str(self.pipe_path))
                self.pipe_path.chmod(0o666)
            except OSError as e:
                LOGGER.error(f"Failed to create pipe: {e}")
                # Don't crash, maybe it already exists or loop will retry

        self.running = True
        frame_interval = 1.0 / self.fps
        while self.running:
            try:
                LOGGER.info("Opening overlay pipe (waiting for reader)...")
                # O_WRONLY | O_NONBLOCK: open returns immediately if no reader yet,
                # raising OSError(ENXIO). We retry until go2rtc connects.
                fd = -1
                while self.running:
                    try:
                        fd = os.open(str(self.pipe_path), os.O_WRONLY | os.O_NONBLOCK)
                        break
                    except OSError:
                        time.sleep(0.5)

                if fd == -1:
                    continue

                LOGGER.info("Overlay pipe connected.")
                last_log = time.time()

                while self.running:
                    start_time = time.time()
                    try:
                        timer = StageTimer()
                        frame_data = self.generate_frame()
                        timer.mark("render")

                        dropped = False
                        try:
                            if self.drop_stale_frames:
                                # Check writability before starting a frame (100ms
                                # timeout). select returns (rlist, wlist, xlist) —
                                # the fd is in the WRITE list. If the reader isn't
                                # keeping up, drop the whole frame here — a frame
                                # must never be started and abandoned (rawvideo has
                                # no framing markers) — and let the next pass send
                                # a fresher one instead of queuing a stale one.
                                _, writable, _ = select.select([], [fd], [], 0.1)
                                if writable:
                                    self._write_frame(fd, frame_data)
                                    timer.mark("write")
                                else:
                                    dropped = True
                            else:
                                # No-loss mode: skip the readiness gate and always
                                # deliver this frame. _write_frame's own retry loop
                                # already blocks on backpressure until the reader
                                # drains the pipe, so every frame gets through —
                                # at the cost of unbounded latency if the reader
                                # can't keep up.
                                self._write_frame(fd, frame_data)
                                timer.mark("write")
                        except BrokenPipeError:
                            LOGGER.warning("Pipe broken (reader disconnected), reconnecting...")
                            break
                        self._latency.record(timer, dropped=dropped)

                        if time.time() - last_log > 5.0:
                            with self._lock:
                                LOGGER.info(f"Overlay loop alive - state: motion={self._state.motion_level:.1f}")
                            last_log = time.time()

                    except Exception as inner_e:
                        LOGGER.error(f"Error generating overlay frame: {inner_e}")
                        time.sleep(0.5)

                    elapsed = time.time() - start_time
                    delay = max(0.0, frame_interval - elapsed)
                    time.sleep(delay)

                try:
                    os.close(fd)
                except OSError:
                    pass

            except Exception as e:
                LOGGER.error(f"Overlay loop error: {e}")
                time.sleep(2)

    def start(self) -> None:
        """Start the overlay thread."""
        self.thread = threading.Thread(target=self.run_loop, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        """Stop the loop.

        `_write_frame` only re-checks `running` between write attempts, so a
        stalled reader (most reachable with `drop_stale_frames=False`, where
        every frame — not just ones that passed a readiness check — can end
        up blocked there) can make the join below outrun its timeout. That
        must be visible, not a quiet "stop() returned" with the thread still
        alive underneath.
        """
        self.running = False
        if hasattr(self, "thread"):
            self.thread.join(timeout=1.0)
            if self.thread.is_alive():
                LOGGER.error(
                    "Overlay thread did not stop within 1s (likely blocked writing to a "
                    "stalled pipe reader) — it will keep running as a daemon thread until "
                    "the process exits."
                )
