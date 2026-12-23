"""Pin the babycam compositing pipeline in deploy/go2rtc-host.yaml.

That file is copied to /etc/go2rtc.yaml by hand, so nothing else checks it.
These tests guard the two settings whose loss froze or delayed the live view.
"""

import re
from pathlib import Path

import yaml

HOST_CONFIG = Path(__file__).parents[2] / "deploy" / "go2rtc-host.yaml"


def _babycam_filtergraph() -> str:
    streams = yaml.safe_load(HOST_CONFIG.read_text())["streams"]
    video_exec = streams["babycam"][0]
    match = re.search(r"-filter_complex '([^']+)'", video_exec)
    assert match, "babycam video exec has no -filter_complex"
    return match.group(1)


def test_both_inputs_are_matched_by_arrival_time() -> None:
    """Regression (2026-12-23): frame-count sync drifted and stalled the camera.

    With setpts=PTS-STARTPTS, the overlay pipe's timeline is its frame count
    at -framerate 10. bbwatch writes ~9.98 fps, so the overlay fell behind
    real time, overlay held camera frames back, go2rtc dropped camera packets
    after ~2 h and ffmpeg exited after ~3 h.
    """
    graph = _babycam_filtergraph()
    chains = dict(re.findall(r"\[(\d):v\]([^;\[]+)", graph))
    for label in ("0", "1"):
        assert chains[label].startswith("settb=AVTB,setpts=RTCTIME-RTCSTART"), label
    assert "STARTPTS" not in graph


def test_camera_end_ends_the_stream_and_camera_clock_stays_on_the_camera() -> None:
    """Regression (2026-12-22): repeatlast froze the picture under a live overlay."""
    graph = _babycam_filtergraph()
    assert "eof_action=pass" in graph
    assert "repeatlast" not in graph
    camera_chain = graph.split(";")[0]
    assert camera_chain.startswith("[0:v]") and "camera-clock.txt" in camera_chain
