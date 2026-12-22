"""Unit tests for FFmpegFrameGrabber and MockFrameGrabber.

FFmpeg is replaced by a tiny Python script (via build_command) so the real
subprocess, timeout and output parsing run without a stream.
"""

import sys

import numpy as np
import pytest

from bbwatch.recording import FFmpegFrameGrabber, FrameGrabError, MockFrameGrabber

W, H = 16, 9


def grabber_running(script: str, timeout_s: float = 5.0) -> FFmpegFrameGrabber:
    g = FFmpegFrameGrabber(width=W, height=H, timeout_s=timeout_s)
    g.build_command = lambda url: [sys.executable, "-c", script]  # type: ignore[method-assign]
    return g


class TestFFmpegFrameGrabber:
    def test_command_reads_one_scaled_grey_frame_with_bounded_timeout(self) -> None:
        cmd = FFmpegFrameGrabber(width=160, height=90, timeout_s=15).build_command("rtsp://h/babycam")
        assert cmd[0] == "ffmpeg"
        assert cmd[cmd.index("-i") + 1] == "rtsp://h/babycam"
        assert cmd[cmd.index("-frames:v") + 1] == "1"
        assert cmd[cmd.index("-vf") + 1] == "scale=160:90,format=gray"
        assert cmd[cmd.index("-timeout") + 1] == "15000000"
        assert cmd[-1] == "pipe:1"

    def test_returns_frame_shaped_height_by_width(self) -> None:
        g = grabber_running(f"import sys; sys.stdout.buffer.write(bytes(range({W * H})))")
        frame = g.grab("rtsp://x")
        assert frame.shape == (H, W) and frame.dtype == np.uint8
        assert frame[0, 1] == 1 and frame[1, 0] == W

    def test_short_output_raises(self) -> None:
        g = grabber_running("import sys; sys.stdout.buffer.write(b'x' * 10)")
        with pytest.raises(FrameGrabError, match="10/144 bytes"):
            g.grab("rtsp://x")

    def test_nonzero_exit_raises_with_stderr(self) -> None:
        g = grabber_running("import sys; sys.stderr.write('Connection refused'); sys.exit(1)")
        with pytest.raises(FrameGrabError, match="Connection refused"):
            g.grab("rtsp://x")

    def test_hanging_ffmpeg_is_killed_after_timeout(self) -> None:
        g = grabber_running("import time; time.sleep(30)", timeout_s=0.5)
        with pytest.raises(FrameGrabError, match="within"):
            g.grab("rtsp://x")

    def test_missing_ffmpeg_binary_raises(self) -> None:
        g = FFmpegFrameGrabber(width=W, height=H)
        g.build_command = lambda url: ["/nonexistent/ffmpeg"]  # type: ignore[method-assign]
        with pytest.raises(FrameGrabError, match="cannot run ffmpeg"):
            g.grab("rtsp://x")


class TestMockFrameGrabber:
    def test_pops_queued_frames_then_repeats_the_last(self) -> None:
        a, b = np.zeros((2, 2), np.uint8), np.ones((2, 2), np.uint8)
        g = MockFrameGrabber({"u": [a, b]})
        assert g.grab("u") is a
        assert g.grab("u") is b
        assert g.grab("u") is b
        assert g.calls == ["u", "u", "u"]

    def test_queued_exception_is_raised_and_unknown_url_fails(self) -> None:
        g = MockFrameGrabber({"u": [FrameGrabError("down")]})
        with pytest.raises(FrameGrabError, match="down"):
            g.grab("u")
        with pytest.raises(FrameGrabError):
            g.grab("other")


def test_crop_mode_reads_the_region_unscaled() -> None:
    g = FFmpegFrameGrabber(crop=(0, 4, 300, 46), timeout_s=5)
    cmd = g.build_command("rtsp://h/babycam")
    assert cmd[cmd.index("-vf") + 1] == "crop=300:46:0:4,format=gray"
    assert (g.width, g.height) == (300, 46)
