"""Video recording abstractions.

Provides a Protocol for capturing frames and recording clips, with an
FFmpegRecorder implementation that reads from an RTSP stream, and a
FrameGrabber Protocol (FFmpegFrameGrabber) that returns one small grey
frame in memory, used by the live-picture check in stream_health.py.

Clips are written to a hidden ``.<name>.part`` file next to their final
path and renamed into place only once FFmpeg exits, so anything consuming
the clips directory (e.g. the Google Drive uploader in ``deploy/``, which
empties data/outbox) never sees a half-written file. The container is fragmented MP4, so even a
``.part`` left behind by a crash is playable; ``recover_partial_clips``
promotes those on startup.
"""

import logging
import os
import signal
import subprocess
import threading
import urllib.request
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Protocol

import cv2
import numpy as np

LOGGER = logging.getLogger(__name__)

# Called with the final path once a clip is complete and renamed into place.
OnSaved = Callable[[Path], None]

JPEG_MAGIC = b"\xff\xd8"
STAMP_TEXT = (255, 255, 255)  # BGR white
STAMP_OUTLINE = (0, 0, 0)
# A 1280x720 frame is ~70-130 kB; anything far bigger is not a snapshot.
MAX_SNAPSHOT_BYTES = 10 * 1024 * 1024

PART_SUFFIX = ".part"

# How long a stopped FFmpeg gets to flush and exit after SIGINT before it is killed.
STOP_GRACE_S = 5.0

# Keep only the tail of FFmpeg's stderr for error reports.
STDERR_TAIL_CHARS = 2000


def part_path_for(output_path: Path) -> Path:
    """Hidden in-progress path for a clip: ``dir/.name.mp4.part``."""
    return output_path.with_name(f".{output_path.name}{PART_SUFFIX}")


def _final_path_for(part_path: Path) -> Path:
    """Inverse of part_path_for."""
    return part_path.with_name(part_path.name[1 : -len(PART_SUFFIX)])


def _unique_path(path: Path) -> Path:
    """Return path, or path with a numeric suffix if it already exists."""
    candidate = path
    n = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.stem}_{n}{path.suffix}")
        n += 1
    return candidate


def _finalize_part(part_path: Path) -> Path | None:
    """Rename a .part clip to its final name. Empty/missing parts are dropped.

    Returns:
        The final path, or None if there was nothing worth keeping.
    """
    try:
        if part_path.stat().st_size == 0:
            part_path.unlink()
            return None
    except FileNotFoundError:
        return None
    final = _unique_path(_final_path_for(part_path))
    part_path.replace(final)
    return final


def recover_partial_clips(clips_dir: Path) -> list[Path]:
    """Promote ``.part`` clips left behind by a crash or restart.

    Fragmented MP4 stays playable up to the last flushed fragment, so the
    footage is kept rather than discarded.

    Returns:
        Final paths of the recovered clips.
    """
    recovered: list[Path] = []
    if not clips_dir.exists():
        return recovered
    for part in sorted(clips_dir.rglob(f".*{PART_SUFFIX}")):
        try:
            final = _finalize_part(part)
        except OSError as e:
            LOGGER.error(f"Could not recover partial clip {part}: {e}")
            continue
        if final is not None:
            LOGGER.warning(f"Recovered interrupted clip: {final}")
            recovered.append(final)
    return recovered


class Recorder(Protocol):
    """Protocol for capturing frames and recording video clips."""

    def capture_frame(self, output_path: Path) -> None:
        """Capture a single frame to JPEG; the file appears only once complete.

        Raises:
            subprocess.TimeoutExpired: Capture took too long.
            subprocess.CalledProcessError: FFmpeg returned non-zero exit.
            FileNotFoundError: FFmpeg not installed.
        """
        ...

    def start_recording(self, output_path: Path, max_duration_s: float, on_saved: OnSaved | None = None) -> None:
        """Start a background clip recording.

        Args:
            output_path: Final clip path (written to a hidden .part first).
            max_duration_s: FFmpeg stops on its own after this long.
            on_saved: Called with the final path once the clip is complete.

        Raises:
            RuntimeError: Already recording.
            FileNotFoundError: FFmpeg not installed.
        """
        ...

    def is_recording(self) -> bool:
        """Return True if a clip recording is in progress."""
        ...

    def stop_recording(self) -> None:
        """Stop any in-progress recording gracefully (non-blocking)."""
        ...

    def last_error(self) -> str | None:
        """Description of the most recent failed recording, None if the last one succeeded."""
        ...


class _Recording:
    """One FFmpeg clip process plus the reaper thread that finalizes it."""

    def __init__(self, process: subprocess.Popen[bytes], part_path: Path, on_saved: OnSaved | None = None) -> None:
        self.process = process
        self.part_path = part_path
        self.on_saved = on_saved
        self.stop_requested = False


def stamp_datetime(path: Path, when: datetime) -> bool:
    """Print ``YYYY-MM-DD HH:MM:SS`` top left on a JPEG, in place.

    Same place and format as the camera clock go2rtc draws on babycam.
    A file that can't be read or written is left as it is (the picture
    matters more than the stamp): logged, returns False.
    """
    try:
        img = cv2.imread(str(path))
        if img is None:
            LOGGER.warning(f"Could not read {path.name} to print the time on it; kept without")
            return False
        text = when.strftime("%Y-%m-%d %H:%M:%S")
        for color, thickness in ((STAMP_OUTLINE, 5), (STAMP_TEXT, 2)):
            cv2.putText(img, text, (10, 36), cv2.FONT_HERSHEY_SIMPLEX, 0.9, color, thickness, cv2.LINE_AA)
        if not cv2.imwrite(str(path), img, [cv2.IMWRITE_JPEG_QUALITY, 90]):
            LOGGER.warning(f"Could not write the time on {path.name}; kept without")
            return False
        return True
    except cv2.error as e:
        LOGGER.warning(f"Could not print the time on {path.name} ({e}); kept without")
        return False


class FFmpegRecorder:
    """Records video from an RTSP stream via FFmpeg subprocesses."""

    def __init__(
        self,
        stream_url: str,
        snapshot_url: str = "",
        snapshot_timeout_s: float = 5.0,
        screenshot_stream_url: str = "",
        screenshot_timestamp: bool = False,
    ) -> None:
        """Initialize.

        Args:
            stream_url: RTSP stream for clips (and screenshots without snapshot_url).
            snapshot_url: Optional HTTP URL returning one JPEG (go2rtc's
                /api/frame.jpeg): much faster than an RTSP grab. FFmpeg on
                stream_url is the fallback when it fails.
            snapshot_timeout_s: Timeout for one snapshot_url request.
            screenshot_stream_url: RTSP stream for the FFmpeg screenshot grab;
                empty = stream_url.
            screenshot_timestamp: Print the date and time on each screenshot
                (for a source without the camera clock, e.g. raw_video).
        """
        self.stream_url = stream_url
        self.screenshot_stream_url = screenshot_stream_url or stream_url
        self.screenshot_timestamp = screenshot_timestamp
        self.snapshot_url = snapshot_url
        self.snapshot_timeout_s = snapshot_timeout_s
        self._current: _Recording | None = None
        self._lock = threading.Lock()
        self._last_error: str | None = None

    def capture_frame(self, output_path: Path) -> None:
        """Save one JPEG at output_path, appearing there only once complete.

        It is written to a hidden ``.<name>`` file first and renamed into
        place, so the uploader never sees a half-written screenshot.
        """
        tmp_path = output_path.with_name(f".{output_path.name}")
        try:
            fetched = False
            if self.snapshot_url:
                try:
                    self._fetch_snapshot(tmp_path)
                    fetched = True
                except (OSError, ValueError) as e:
                    LOGGER.warning(f"Snapshot from {self.snapshot_url} failed ({e}); grabbing with ffmpeg instead")
            if not fetched:
                self._grab_with_ffmpeg(tmp_path)
            if self.screenshot_timestamp:
                stamp_datetime(tmp_path, datetime.now())
            os.replace(tmp_path, output_path)
        finally:
            tmp_path.unlink(missing_ok=True)

    def _fetch_snapshot(self, path: Path) -> None:
        """Fetch one JPEG from snapshot_url into path.

        Raises:
            OSError: Unreachable, timeout (URLError and TimeoutError are OSErrors).
            ValueError: Not a 200 response or not a JPEG.
        """
        with urllib.request.urlopen(self.snapshot_url, timeout=self.snapshot_timeout_s) as response:
            data = response.read(MAX_SNAPSHOT_BYTES + 1)
            if response.status != 200:
                raise ValueError(f"HTTP {response.status}")
        if not data.startswith(JPEG_MAGIC) or len(data) > MAX_SNAPSHOT_BYTES:
            raise ValueError(f"not a JPEG ({len(data)} bytes)")
        path.write_bytes(data)

    def _grab_with_ffmpeg(self, output_path: Path) -> None:
        proc = subprocess.Popen(
            [
                "ffmpeg", "-y", "-nostdin",
                "-rtsp_transport", "tcp",
                "-i", self.screenshot_stream_url,
                "-vframes", "1",
                "-q:v", "5",
                str(output_path),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise
        if proc.returncode != 0:
            raise subprocess.CalledProcessError(proc.returncode, "ffmpeg")

    def build_command(self, part_path: Path, max_duration_s: float) -> list[str]:
        """FFmpeg command for one clip.

        Video is stream-copied (no CPU cost). Audio is transcoded to AAC:
        the go2rtc stream carries pcm_mulaw, which the MP4 muxer rejects,
        so a plain ``-c copy`` fails before writing a single frame.
        Fragmented MP4 keeps the file playable if FFmpeg is killed.
        """
        return [
            "ffmpeg", "-y", "-nostdin",
            "-hide_banner", "-loglevel", "error",
            "-rtsp_transport", "tcp",
            "-i", self.stream_url,
            "-t", str(int(max_duration_s)),
            "-map", "0:v:0", "-map", "0:a:0?",
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", "64k",
            "-movflags", "+frag_keyframe+empty_moov+default_base_moof",
            "-f", "mp4",
            str(part_path),
        ]

    def start_recording(self, output_path: Path, max_duration_s: float, on_saved: OnSaved | None = None) -> None:
        with self._lock:
            if self._current is not None and self._current.process.poll() is None:
                raise RuntimeError("Already recording")

            output_path.parent.mkdir(parents=True, exist_ok=True)
            part_path = part_path_for(output_path)
            process = subprocess.Popen(
                self.build_command(part_path, max_duration_s),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            recording = _Recording(process, part_path, on_saved)
            self._current = recording

        threading.Thread(
            target=self._reap,
            args=(recording,),
            name=f"ClipReaper-{output_path.name}",
            daemon=True,
        ).start()

    def _reap(self, recording: _Recording) -> None:
        """Wait for FFmpeg to exit, then finalize the clip and record the outcome."""
        try:
            _, stderr_bytes = recording.process.communicate()
        except Exception as e:  # reaper must never die silently
            LOGGER.error(f"Clip reaper failed waiting for ffmpeg: {type(e).__name__}: {e}")
            return

        returncode = recording.process.returncode
        stderr = (stderr_bytes or b"").decode(errors="replace").strip()[-STDERR_TAIL_CHARS:]
        # A clean SIGINT stop makes FFmpeg exit 255 — that is success, not failure.
        failed = returncode != 0 and not recording.stop_requested

        try:
            final = _finalize_part(recording.part_path)
        except OSError as e:
            final = None
            failed = True
            stderr = f"{stderr}\nfinalize failed: {e}".strip()

        if failed:
            self._last_error = f"ffmpeg exit {returncode}: {stderr or '(no stderr)'}"
            kept = f", partial clip kept: {final.name}" if final else ", no footage written"
            LOGGER.error(f"Clip recording FAILED (exit {returncode}){kept}\n{stderr}")
        elif final is None:
            self._last_error = "ffmpeg produced an empty clip"
            LOGGER.error(f"Clip recording produced no data ({recording.part_path.name})")
        else:
            self._last_error = None
            LOGGER.info(f"Clip saved: {final}")

        # A failed run can still leave a usable partial clip: hand it on too.
        if final is not None and recording.on_saved is not None:
            try:
                recording.on_saved(final)
            except Exception as e:  # reaper must never die silently
                LOGGER.error(f"Post-save action failed for {final.name}: {type(e).__name__}: {e}")

    def is_recording(self) -> bool:
        with self._lock:
            return self._current is not None and self._current.process.poll() is None

    def stop_recording(self) -> None:
        """Ask FFmpeg to finish the clip (SIGINT), escalating to kill after STOP_GRACE_S.

        Non-blocking: called from the alert state machine's hot path.
        """
        with self._lock:
            recording = self._current
            self._current = None
        if recording is None or recording.process.poll() is not None:
            return

        recording.stop_requested = True
        recording.process.send_signal(signal.SIGINT)

        def _kill_if_alive() -> None:
            if recording.process.poll() is None:
                LOGGER.warning("Recording process did not stop after SIGINT, killing")
                recording.process.kill()

        timer = threading.Timer(STOP_GRACE_S, _kill_if_alive)
        timer.daemon = True
        timer.start()

    def last_error(self) -> str | None:
        return self._last_error


class MockRecorder:
    """No-op recorder for testing without FFmpeg or a live stream."""

    def __init__(self) -> None:
        self._recording = False
        self.capture_frame_calls: list[Path] = []
        self.start_recording_calls: list[tuple[Path, float]] = []
        self.stop_recording_calls: int = 0
        self.error: str | None = None
        self._output: Path | None = None
        self._on_saved: OnSaved | None = None

    def capture_frame(self, output_path: Path) -> None:
        self.capture_frame_calls.append(output_path)

    def start_recording(self, output_path: Path, max_duration_s: float, on_saved: OnSaved | None = None) -> None:
        if self._recording:
            raise RuntimeError("Already recording")
        self._recording = True
        self._output = output_path
        self._on_saved = on_saved
        self.start_recording_calls.append((output_path, max_duration_s))

    def is_recording(self) -> bool:
        return self._recording

    def finish(self) -> None:
        """Simulate the clip reaching its duration cap and FFmpeg exiting on its own."""
        self._saved()

    def stop_recording(self) -> None:
        self.stop_recording_calls += 1
        self._saved()

    def _saved(self) -> None:
        """End the current clip, calling on_saved like FFmpegRecorder's reaper does."""
        was_recording, self._recording = self._recording, False
        if was_recording and self._output is not None and self._on_saved is not None:
            self._on_saved(self._output)

    def last_error(self) -> str | None:
        return self.error


class FrameGrabError(RuntimeError):
    """A single-frame grab failed (stream unreachable, timeout, short read)."""


class FrameGrabber(Protocol):
    """Grabs one small greyscale frame from a video stream."""

    def grab(self, url: str) -> np.ndarray:
        """Return one frame as a (height, width) uint8 array.

        Raises:
            FrameGrabError: The frame could not be read.
        """
        ...


class FFmpegFrameGrabber:
    """Grabs one greyscale frame (downscaled, or a cropped region) from an RTSP stream with FFmpeg.

    Each grab is a short-lived FFmpeg process bounded by ``timeout_s``: it
    connects, decodes the first frame, scales it to ``width`` x ``height``
    grey and exits. Single-threaded decode keeps the CPU spike small.
    """

    def __init__(
        self,
        width: int = 160,
        height: int = 90,
        timeout_s: float = 15.0,
        crop: tuple[int, int, int, int] | None = None,
    ) -> None:
        """Grab a scaled frame (width x height), or with `crop` = (x, y, w, h)
        the unscaled region of that size."""
        self.crop = crop
        if crop is not None:
            width, height = crop[2], crop[3]
        self.width = width
        self.height = height
        self.timeout_s = timeout_s

    def build_command(self, url: str) -> list[str]:
        return [
            "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
            "-rtsp_transport", "tcp", "-timeout", str(int(self.timeout_s * 1_000_000)),
            "-threads", "1", "-i", url,
            "-an", "-frames:v", "1",
            "-vf", self._filter(),
            "-f", "rawvideo", "pipe:1",
        ]  # fmt: skip

    def _filter(self) -> str:
        if self.crop is not None:
            x, y, w, h = self.crop
            return f"crop={w}:{h}:{x}:{y},format=gray"
        return f"scale={self.width}:{self.height},format=gray"

    def grab(self, url: str) -> np.ndarray:
        try:
            result = subprocess.run(
                self.build_command(url),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=self.timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired as e:
            raise FrameGrabError(f"no frame from {url} within {self.timeout_s:.0f} s") from e
        except OSError as e:
            raise FrameGrabError(f"cannot run ffmpeg: {e}") from e
        expected = self.width * self.height
        if result.returncode != 0 or len(result.stdout) < expected:
            err = result.stderr.decode(errors="replace").strip()[-300:]
            raise FrameGrabError(
                f"frame grab from {url} failed (exit {result.returncode}, {len(result.stdout)}/{expected} bytes): {err}"
            )
        return np.frombuffer(result.stdout[:expected], dtype=np.uint8).reshape(self.height, self.width)


class MockFrameGrabber:
    """Returns queued frames per URL, or raises FrameGrabError (tests, --fake-hardware)."""

    def __init__(self, frames: dict[str, list[np.ndarray | Exception]] | None = None) -> None:
        self.frames: dict[str, list[np.ndarray | Exception]] = frames or {}
        self.calls: list[str] = []

    def grab(self, url: str) -> np.ndarray:
        self.calls.append(url)
        queue = self.frames.get(url)
        if not queue:
            raise FrameGrabError(f"no frame queued for {url}")
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        return item
