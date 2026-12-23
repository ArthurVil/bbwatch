"""Unit tests for FFmpegRecorder.capture_frame: go2rtc snapshot, ffmpeg fallback, atomic write.

The snapshot URL is served by a real local HTTP server; ffmpeg is replaced
by patching ``_grab_with_ffmpeg``.
"""

import http.server
import subprocess
import threading
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
import pytest

from bbwatch.recording import FFmpegRecorder, stamp_datetime

JPEG = b"\xff\xd8\xff\xe0" + b"x" * 100
FFMPEG_JPEG = b"\xff\xd8ffmpeg"


class _Handler(http.server.BaseHTTPRequestHandler):
    body = JPEG
    status = 200

    def do_GET(self) -> None:  # noqa: N802 (http.server API)
        self.send_response(self.status)
        self.send_header("Content-Type", "image/jpeg")
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def server() -> Iterator[tuple[str, type[_Handler]]]:
    handler = type("Handler", (_Handler,), {})
    httpd = http.server.HTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_port}/api/frame.jpeg?src=babycam", handler
    httpd.shutdown()
    httpd.server_close()


def _fake_ffmpeg(self: FFmpegRecorder, output_path: Path) -> None:
    output_path.write_bytes(FFMPEG_JPEG)


def _failing_ffmpeg(self: FFmpegRecorder, output_path: Path) -> None:
    output_path.write_bytes(b"half")
    raise subprocess.CalledProcessError(1, "ffmpeg")


@pytest.fixture
def shot(tmp_path: Path) -> Path:
    return tmp_path / "2026-12-24" / "101500.jpg"


@pytest.fixture(autouse=True)
def _day_dir(shot: Path) -> None:
    shot.parent.mkdir(parents=True)


class TestSnapshotUrl:
    def test_saves_the_go2rtc_frame_without_running_ffmpeg(self, server, shot: Path) -> None:
        url, _ = server
        with patch.object(FFmpegRecorder, "_grab_with_ffmpeg", _failing_ffmpeg):
            FFmpegRecorder("rtsp://unused", snapshot_url=url).capture_frame(shot)
        assert shot.read_bytes() == JPEG
        assert list(shot.parent.iterdir()) == [shot]  # no hidden temp file left

    @pytest.mark.parametrize(("status", "body"), [(200, b"<html>not a jpeg"), (500, JPEG)])
    def test_bad_answer_falls_back_to_ffmpeg(self, server, shot: Path, status: int, body: bytes, caplog) -> None:
        url, handler = server
        handler.status, handler.body = status, body
        with patch.object(FFmpegRecorder, "_grab_with_ffmpeg", _fake_ffmpeg):
            FFmpegRecorder("rtsp://unused", snapshot_url=url).capture_frame(shot)
        assert shot.read_bytes() == FFMPEG_JPEG
        assert "grabbing with ffmpeg instead" in caplog.text

    def test_go2rtc_down_falls_back_to_ffmpeg(self, shot: Path) -> None:
        url = "http://127.0.0.1:1/api/frame.jpeg?src=babycam"  # nothing listens on port 1
        with patch.object(FFmpegRecorder, "_grab_with_ffmpeg", _fake_ffmpeg):
            FFmpegRecorder("rtsp://unused", snapshot_url=url, snapshot_timeout_s=1).capture_frame(shot)
        assert shot.read_bytes() == FFMPEG_JPEG


class TestAtomicWrite:
    def test_without_snapshot_url_ffmpeg_writes_a_hidden_file_then_renames(self, shot: Path) -> None:
        seen: list[Path] = []

        def grab(self: FFmpegRecorder, output_path: Path) -> None:
            seen.append(output_path)
            assert not shot.exists()  # the final name appears only when complete
            output_path.write_bytes(FFMPEG_JPEG)

        with patch.object(FFmpegRecorder, "_grab_with_ffmpeg", grab):
            FFmpegRecorder("rtsp://cam").capture_frame(shot)
        assert seen[0].name.startswith(".")
        assert shot.read_bytes() == FFMPEG_JPEG

    def test_ffmpeg_failure_raises_and_leaves_no_file(self, shot: Path) -> None:
        with patch.object(FFmpegRecorder, "_grab_with_ffmpeg", _failing_ffmpeg), pytest.raises(
            subprocess.CalledProcessError
        ):
            FFmpegRecorder("rtsp://cam").capture_frame(shot)
        assert list(shot.parent.iterdir()) == []


class _FakePopen:
    """Records the ffmpeg command and writes its output file (the last argument)."""

    calls: list[list[str]] = []

    def __init__(self, cmd: list[str], **kwargs: object) -> None:
        _FakePopen.calls.append(cmd)
        Path(cmd[-1]).write_bytes(FFMPEG_JPEG)
        self.returncode = 0

    def wait(self, timeout: float | None = None) -> int:
        return 0


class TestScreenshotStream:
    @pytest.fixture(autouse=True)
    def _fake_ffmpeg(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _FakePopen.calls = []
        monkeypatch.setattr("bbwatch.recording.subprocess.Popen", _FakePopen)

    def grabbed_url(self) -> str:
        cmd = _FakePopen.calls[0]
        return cmd[cmd.index("-i") + 1]

    def test_ffmpeg_grab_uses_the_screenshot_stream(self, shot: Path) -> None:
        FFmpegRecorder("rtsp://h/babycam", screenshot_stream_url="rtsp://h/raw_video").capture_frame(shot)
        assert self.grabbed_url() == "rtsp://h/raw_video"
        assert shot.read_bytes() == FFMPEG_JPEG

    def test_defaults_to_the_clip_stream(self, shot: Path) -> None:
        FFmpegRecorder("rtsp://h/babycam").capture_frame(shot)
        assert self.grabbed_url() == "rtsp://h/babycam"

    def test_clips_keep_the_clip_stream(self, tmp_path: Path) -> None:
        recorder = FFmpegRecorder("rtsp://h/babycam", screenshot_stream_url="rtsp://h/raw_video")
        cmd = recorder.build_command(tmp_path / ".a.mp4.part", 30)
        assert cmd[cmd.index("-i") + 1] == "rtsp://h/babycam"  # the one with the mic audio


def _black_jpeg() -> bytes:
    ok, buf = cv2.imencode(".jpg", np.zeros((720, 1280, 3), dtype=np.uint8))
    assert ok
    return buf.tobytes()


class TestTimestamp:
    WHEN = datetime(2026, 12, 24, 10, 15, 0)

    def test_prints_the_time_top_left_only(self, shot: Path) -> None:
        shot.write_bytes(_black_jpeg())
        assert stamp_datetime(shot, self.WHEN) is True
        img = cv2.imread(str(shot))
        assert img[:50, :400].max() > 200  # white text in the clock corner
        assert img[100:, :].max() < 40  # the rest of the picture untouched (JPEG noise only)

    def test_unreadable_picture_is_kept_as_it_is(self, shot: Path, caplog) -> None:
        shot.write_bytes(b"\xff\xd8 not really a jpeg")
        assert stamp_datetime(shot, self.WHEN) is False
        assert shot.read_bytes() == b"\xff\xd8 not really a jpeg"
        assert "kept without" in caplog.text

    def test_capture_frame_stamps_when_asked(self, server, shot: Path) -> None:
        url, handler = server
        handler.body = _black_jpeg()
        FFmpegRecorder("rtsp://unused", snapshot_url=url, screenshot_timestamp=True).capture_frame(shot)
        assert cv2.imread(str(shot))[:50, :400].max() > 200
        assert list(shot.parent.iterdir()) == [shot]

    def test_capture_frame_does_not_stamp_by_default(self, server, shot: Path) -> None:
        url, handler = server
        handler.body = _black_jpeg()
        FFmpegRecorder("rtsp://unused", snapshot_url=url).capture_frame(shot)
        assert shot.read_bytes() == handler.body
