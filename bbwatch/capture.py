"""Audio capture using FFmpeg with sliding window segmentation.

Manages multiple FFmpeg processes to create overlapping audio segments
for continuous analysis with minimal latency.
"""

import logging
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import IO

LOGGER = logging.getLogger(__name__)

# A run this long counts as healthy: the next death starts a fresh series of
# fast restarts. Without this, occasional stream hiccups over days of uptime
# eventually used up max_restarts and cry detection stopped for good.
STABLE_RUN_S = 60.0
# After max_restarts consecutive fast failures, keep retrying at this pace
# instead of giving up (the source, e.g. go2rtc, usually comes back).
BACKOFF_RESTART_S = 30.0
# RTSP read timeout (microseconds): a stalled stream makes FFmpeg exit, so
# the monitor restarts it, instead of waiting for data forever. It must
# outlast go2rtc starting the babycam stream on demand (overlay pipe, first
# camera keyframe, mic): that takes 4.5-6 s on the Pi, so with 5 s every
# reconnect timed out before the stream was ready and sound stayed off for
# good once the stream had stopped with no other viewer holding it.
RTSP_TIMEOUT_US = 15_000_000


class AudioCapture:
    """Captures audio from ALSA device using FFmpeg.

    Creates .wav segments at regular intervals for processing
    by the cry detector.
    """

    def __init__(
        self,
        device: str,
        output_dir: Path,
        segment_duration: float = 3.0,
        sample_rate: int = 16000,
        channels: int = 1,
        prefix: str = "seg",
    ) -> None:
        """Initialize audio capture.

        Args:
            device: ALSA device identifier (e.g., 'hw:1,0').
            output_dir: Directory to write .wav segments.
            segment_duration: Duration of each segment in seconds.
            sample_rate: Audio sample rate in Hz.
            channels: Number of audio channels (1=mono, 2=stereo).
            prefix: Filename prefix for segments.
        """
        self.device = device
        self.output_dir = Path(output_dir)
        self.segment_duration = segment_duration
        self.sample_rate = sample_rate
        self.channels = channels
        self.prefix = prefix

        self._process: subprocess.Popen | None = None
        self._monitor_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._restart_count = 0
        self._max_restarts = 10
        self._started_at = float("-inf")
        # Bounded tail of FFmpeg stderr, filled by a drain thread (deque
        # appends are thread-safe); unbounded buffering would leak on a
        # chatty input, an undrained pipe would wedge FFmpeg.
        self._stderr_tail: deque[bytes] = deque(maxlen=100)

    def _build_command(self) -> list[str]:
        """Build the FFmpeg command for audio capture.

        Returns:
            Command as list of strings.
        """
        output_pattern = str(self.output_dir / f"{self.prefix}_%05d.wav")

        return [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "warning",
            # Input: ALSA device or Network Stream
            *self._input_args(),
            # Audio settings
            "-ac",
            str(self.channels),
            "-ar",
            str(self.sample_rate),
            # Output: segmented WAV files
            "-f",
            "segment",
            "-segment_time",
            str(self.segment_duration),
            "-segment_format",
            "wav",
            "-y",  # Overwrite output files
            output_pattern,
        ]

    def _input_args(self) -> list[str]:
        """FFmpeg input options: an RTSP stream (with a read timeout) or an ALSA device."""
        if self.device.startswith("rtsp://"):
            return ["-rtsp_transport", "tcp", "-timeout", str(RTSP_TIMEOUT_US), "-i", self.device]
        if "://" in self.device:
            return ["-i", self.device]
        return ["-f", "alsa", "-i", self.device]

    def start(self) -> None:
        """Start audio capture.

        Raises:
            RuntimeError: If capture is already running.
        """
        if self.is_running():
            raise RuntimeError("Audio capture already running")

        self.output_dir.mkdir(parents=True, exist_ok=True)

        self._stop_event.clear()
        self._restart_count = 0
        self._start_process()

        # Start monitor thread
        self._monitor_thread = threading.Thread(
            target=self._monitor_loop,
            name="AudioCaptureMonitor",
            daemon=True,
        )
        self._monitor_thread.start()

        LOGGER.info(f"Audio capture started: device={self.device}, segment={self.segment_duration}s")

    def _start_process(self) -> None:
        """Start the FFmpeg process."""
        cmd = self._build_command()
        LOGGER.debug(f"Starting FFmpeg: {' '.join(cmd)}")

        self._started_at = time.monotonic()
        try:
            self._process = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
        except FileNotFoundError as e:
            raise RuntimeError("FFmpeg not found - please install ffmpeg") from e

        # Drain stderr continuously: an undrained 64KiB pipe blocks FFmpeg's
        # stderr writes, wedging the process while it still looks alive —
        # segments stop and cry detection dies silently.
        self._stderr_tail.clear()
        stderr_stream = self._process.stderr
        if stderr_stream is not None:
            drain = threading.Thread(
                target=self._drain_stderr,
                args=(stderr_stream,),
                name="FFmpegStderrDrain",
                daemon=True,
            )
            drain.start()

    def _drain_stderr(self, stream: IO[bytes]) -> None:
        """Read FFmpeg stderr until EOF, keeping only the most recent lines."""
        try:
            for line in iter(stream.readline, b""):
                self._stderr_tail.append(line)
        except (OSError, ValueError):
            pass  # Stream closed during shutdown

    def _stderr_snapshot(self) -> str:
        """Return the retained tail of FFmpeg's stderr for error reports."""
        return b"".join(self._stderr_tail).decode(errors="replace")

    def stop(self) -> None:
        """Stop audio capture gracefully."""
        self._stop_event.set()

        if self._process is not None:
            LOGGER.debug("Terminating FFmpeg process")
            self._process.terminate()
            try:
                self._process.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                LOGGER.warning("FFmpeg did not terminate, killing")
                self._process.kill()
            self._process = None

        if self._monitor_thread is not None:
            self._monitor_thread.join(timeout=2.0)
            self._monitor_thread = None

        LOGGER.info("Audio capture stopped")

    def is_running(self) -> bool:
        """Check if capture is running.

        Returns:
            True if FFmpeg process is alive.
        """
        return self._process is not None and self._process.poll() is None

    def _monitor_loop(self) -> None:
        """Monitor FFmpeg process and restart if needed."""
        while not self._stop_event.is_set():
            time.sleep(1.0)

            if self._stop_event.is_set():
                break

            if not self.is_running():
                # Process died unexpectedly
                exit_code = self._process.returncode if self._process else -1
                stderr = self._stderr_snapshot()

                LOGGER.error(f"FFmpeg process died (exit={exit_code}): {stderr[-500:]}")

                if time.monotonic() - self._started_at >= STABLE_RUN_S:
                    self._restart_count = 0  # it had been healthy: a new failure series

                self._restart_count += 1
                if self._restart_count <= self._max_restarts:
                    delay = 1.0
                    LOGGER.warning(f"Restarting FFmpeg (attempt {self._restart_count})")
                else:
                    delay = BACKOFF_RESTART_S
                    LOGGER.critical(
                        f"FFmpeg failed {self._restart_count} times in a row - "
                        f"retrying every {BACKOFF_RESTART_S:.0f} s"
                    )
                if self._stop_event.wait(delay):
                    break
                try:
                    self._start_process()
                except RuntimeError as e:
                    LOGGER.error(f"Failed to restart FFmpeg: {e}")

    def __enter__(self) -> "AudioCapture":
        """Context manager entry."""
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object | None,
    ) -> None:
        """Context manager exit."""
        self.stop()


class SlidingWindowCapture:
    """Manages multiple AudioCapture instances for sliding window.

    Creates overlapping segments by running offset capture processes.
    For example, with 3s segments and 1s overlap:
    - Process A: segments at t=0, t=3, t=6...
    - Process B: segments at t=1, t=4, t=7...
    - Process C: segments at t=2, t=5, t=8...

    This gives us a new segment every 1 second.
    """

    def __init__(
        self,
        device: str,
        output_dir: Path,
        segment_duration: float = 3.0,
        overlap: float = 1.0,
        sample_rate: int = 16000,
        channels: int = 1,
    ) -> None:
        """Initialize sliding window capture.

        Args:
            device: ALSA device identifier.
            output_dir: Directory for .wav segments.
            segment_duration: Duration of each segment.
            overlap: Overlap between segments (determines new segment rate).
            sample_rate: Audio sample rate.
            channels: Number of channels.
        """
        self.device = device
        self.output_dir = Path(output_dir)
        self.segment_duration = segment_duration
        self.overlap = overlap
        self.sample_rate = sample_rate
        self.channels = channels

        # Calculate number of processes needed
        # stride = segment_duration - overlap
        # e.g., 3s segments with 2s overlap = 1s stride = 3 processes
        stride = segment_duration - overlap
        if stride <= 0:
            raise ValueError("overlap must be less than segment_duration")

        self.n_processes = int(segment_duration / stride)
        self._captures: list[AudioCapture] = []
        self._started = False

        LOGGER.info(f"SlidingWindowCapture: {self.n_processes} processes, new segment every {stride}s")

    def start(self) -> None:
        """Start all capture processes with staggered timing."""
        if self._started:
            raise RuntimeError("Already started")

        self.output_dir.mkdir(parents=True, exist_ok=True)

        stride = self.segment_duration - self.overlap

        for i in range(self.n_processes):
            capture = AudioCapture(
                device=self.device,
                output_dir=self.output_dir,
                segment_duration=self.segment_duration,
                sample_rate=self.sample_rate,
                channels=self.channels,
                prefix=f"seg_{chr(ord('a') + i)}",  # seg_a, seg_b, seg_c...
            )

            if i > 0:
                # Stagger start times
                time.sleep(stride)

            capture.start()
            self._captures.append(capture)

        self._started = True
        LOGGER.info(f"Started {len(self._captures)} capture processes")

    def stop(self) -> None:
        """Stop all capture processes."""
        for capture in self._captures:
            try:
                capture.stop()
            except Exception as e:
                LOGGER.error(f"Error stopping capture: {e}")

        self._captures.clear()
        self._started = False
        LOGGER.info("All capture processes stopped")

    def is_running(self) -> bool:
        """Check if at least one capture is running."""
        return any(c.is_running() for c in self._captures)

    def __enter__(self) -> "SlidingWindowCapture":
        """Context manager entry."""
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object | None,
    ) -> None:
        """Context manager exit."""
        self.stop()
