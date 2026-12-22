import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from bbwatch.config import NotificationsConfig, StreamHealthConfig
from bbwatch.main import BabyMonitor


@pytest.fixture
def log_capture():
    """Capture __main__/bbwatch.main records with a plain handler.

    pytest's caplog fixture is unreliable in this environment (third-party
    pytest plugins interfere with the logging plugin) — see
    tests/unit/test_latency.py for the same workaround.
    """
    records: list[logging.LogRecord] = []

    class _Collector(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    logger = logging.getLogger("bbwatch.main")
    handler = _Collector(level=logging.DEBUG)
    old_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    yield records
    logger.removeHandler(handler)
    logger.setLevel(old_level)


@pytest.fixture
def mock_components():
    with (
        patch("bbwatch.main.SlidingWindowCapture") as cap,
        patch("bbwatch.main.StorageManager") as store,
        patch("bbwatch.main.Observer") as obs,
        patch("bbwatch.main.OverlayController") as ov_ctrl,
        patch("bbwatch.main.OverlayGenerator") as ov_gen,
        patch("bbwatch.main.MotionDetector") as mot,
        patch("bbwatch.main.AlertManager") as alert,
        patch("bbwatch.main.SegmentHandler") as seg_handler,
        patch("bbwatch.main.get_default_config_path") as get_cfg,
    ):
        get_cfg.return_value = Path("config.yaml.example")

        yield {
            "capture": cap,
            "storage": store,
            "observer": obs,
            "overlay_controller": ov_ctrl,
            "overlay_generator": ov_gen,
            "motion": mot,
            "alert": alert,
            "segment_handler": seg_handler,
        }


@pytest.fixture
def monitor(mock_components, tmp_path):
    # Mock config loading to avoid reading real file
    with patch("bbwatch.main.BBWatchConfig") as MockConfig:
        config_inst = MagicMock()
        MockConfig.from_yaml.return_value = config_inst
        config_inst.resolve_paths.return_value = config_inst

        # Setup fake config
        config_inst.storage.wav_dir = tmp_path / "wav"
        config_inst.alerts.overlay_dir = tmp_path / "overlays"
        config_inst.alerts.status_file = tmp_path / "status.json"
        config_inst.log_level = "INFO"
        config_inst.fake_hardware = True  # Default to fake hardware to bypass detection logic complexities
        config_inst.motion.motion_threshold_percent = 5.0  # Float value for comparisons
        config_inst.motion.zoom = 1.0  # Float value for comparisons (Motion ROI startup log)
        config_inst.motion.stream_url = ""  # Real default: derive from audio URL (a bare MagicMock is truthy)
        config_inst.watchdog.enabled = False
        config_inst.stream_health.enabled = False
        config_inst.notifications = NotificationsConfig()  # disabled

        mon = BabyMonitor(config_path=Path("dummy.yaml"))
        return mon


def test_initialization(monitor):
    assert monitor.config is not None
    assert monitor._running is False


def test_detect_hardware_fake(monitor):
    monitor.config.fake_hardware = True
    assert monitor._detect_hardware() is True
    assert monitor._audio_source is not None
    assert monitor._video_source is not None
    assert "Mock" in repr(monitor._audio_source)


def test_detect_hardware_network(monitor):
    monitor.config.fake_hardware = False
    monitor.config.audio.device_index = "rtsp://test"

    with patch("bbwatch.main.HardwareDetector") as mock_detector_class:
        mock_detector = MagicMock()
        mock_detector_class.return_value = mock_detector
        mock_detector.detect_audio_devices.return_value = []
        mock_detector.detect_picamera_devices.return_value = []
        mock_detector.detect_video_devices.return_value = []

        assert monitor._detect_hardware() is True
        assert monitor._audio_source is not None
        assert "RTSP" in repr(monitor._audio_source)
        # In RTSP/Docker mode the video source is also RTSP
        assert monitor._video_source is not None
        assert "RTSP" in repr(monitor._video_source)


def test_raw_video_url_derived_from_audio_host(monitor):
    """Regression: the raw_video URL must reuse the audio URL's host.

    Inside docker compose, go2rtc is at rtsp://go2rtc:8554, not localhost —
    a hardcoded localhost stream is unreachable from the bbwatch container.
    """
    monitor.config.fake_hardware = False
    monitor.config.audio.device_index = "rtsp://go2rtc:8554/babycam"

    with patch("bbwatch.main.HardwareDetector") as mock_detector_class:
        mock_detector = MagicMock()
        mock_detector_class.return_value = mock_detector
        mock_detector.detect_picamera_devices.return_value = []
        mock_detector.detect_video_devices.return_value = []

        sources = monitor._discover_video_sources(mock_detector)

    assert len(sources) == 1
    assert sources[0].url == "rtsp://go2rtc:8554/raw_video"


def test_video_source_from_explicit_motion_url_with_audio_disabled(monitor):
    """Regression: camera-only mode must still discover the video stream.

    Video RTSP discovery used to be coupled to the audio URL being RTSP —
    disabling audio silently killed video too ('Required hardware not found').
    """
    monitor.config.fake_hardware = False
    monitor.config.audio.device_index = "disabled"  # camera-only deployment
    monitor.config.motion.stream_url = "rtsp://192.168.1.75:8554/raw_video"

    with patch("bbwatch.main.HardwareDetector") as mock_detector_class:
        mock_detector = MagicMock()
        mock_detector_class.return_value = mock_detector
        mock_detector.detect_picamera_devices.return_value = []
        mock_detector.detect_video_devices.return_value = []

        sources = monitor._discover_video_sources(mock_detector)

    assert len(sources) == 1
    assert sources[0].url == "rtsp://192.168.1.75:8554/raw_video"


def test_detect_hardware_local_fail(monitor):
    monitor.config.fake_hardware = False
    monitor.config.audio.device_index = 0  # Local

    # Mock HardwareDetector to return no devices
    with patch("bbwatch.main.HardwareDetector") as mock_detector_class:
        mock_detector = MagicMock()
        mock_detector_class.return_value = mock_detector
        mock_detector.detect_audio_devices.return_value = []
        mock_detector.detect_picamera_devices.return_value = []
        mock_detector.detect_video_devices.return_value = []

        # No hardware and no --fake-hardware: detection must FAIL, never
        # fall back to mock sources (a monitor that silently pretends to
        # listen is a reliability defect).
        assert monitor._detect_hardware() is False
        assert monitor._audio_source is None
        assert monitor._video_source is None


def test_start_refuses_without_hardware(monitor, mock_components):
    """start() must raise when no real hardware exists (regression)."""
    monitor.config.fake_hardware = False
    monitor.config.audio.device_index = 0  # Local, not RTSP

    with patch("bbwatch.main.HardwareDetector") as mock_detector_class:
        mock_detector = MagicMock()
        mock_detector_class.return_value = mock_detector
        mock_detector.detect_audio_devices.return_value = []
        mock_detector.detect_picamera_devices.return_value = []
        mock_detector.detect_video_devices.return_value = []

        with pytest.raises(RuntimeError, match="Required hardware not found"):
            monitor.start()


def test_start_video_only_disables_cry_detection(monitor, mock_components):
    """With a video source but no audio, start() runs with capture disabled."""
    monitor.config.fake_hardware = False
    monitor.config.audio.device_index = 0  # Local, not RTSP

    video_source = MagicMock()
    video_source.open.return_value = "rtsp://localhost:8554/raw_video"

    with (
        patch.object(monitor, "_discover_audio_sources", return_value=[]),
        patch.object(monitor, "_discover_video_sources", return_value=[video_source]),
    ):
        monitor.start()

    assert monitor._capture is None
    assert monitor._observer is None
    assert monitor._motion_detector is not None
    monitor.stop()


def test_start_logs_resolved_motion_roi(monitor, mock_components, log_capture):
    """zoom/offset never change the streamed video — only what MotionDetector
    analyzes internally. Regression: a config change (or the lack of one)
    must be verifiable from the logs without reading source or attaching a
    debugger, since there is no other observable signal for this setting.
    """
    monitor.config.fake_hardware = False
    monitor.config.audio.device_index = 0  # Local, not RTSP
    monitor.config.motion.zoom = 2.0
    monitor.config.motion.offset_x = 0.25
    monitor.config.motion.offset_y = -0.5
    monitor.config.motion.process_width = 640

    video_source = MagicMock()
    video_source.open.return_value = "rtsp://localhost:8554/raw_video"

    with (
        patch.object(monitor, "_discover_audio_sources", return_value=[]),
        patch.object(monitor, "_discover_video_sources", return_value=[video_source]),
    ):
        monitor.start()
    monitor.stop()

    messages = [r.getMessage() for r in log_capture]
    assert any("Motion ROI: zoom=2.0" in m and "does not change the streamed video" in m for m in messages)


def test_start_logs_full_frame_when_zoom_is_default(monitor, mock_components, log_capture):
    """zoom=1.0 (the default/no-op) gets its own clear log line, not silence."""
    monitor.config.fake_hardware = False
    monitor.config.audio.device_index = 0  # Local, not RTSP
    monitor.config.motion.zoom = 1.0

    video_source = MagicMock()
    video_source.open.return_value = "rtsp://localhost:8554/raw_video"

    with (
        patch.object(monitor, "_discover_audio_sources", return_value=[]),
        patch.object(monitor, "_discover_video_sources", return_value=[video_source]),
    ):
        monitor.start()
    monitor.stop()

    messages = [r.getMessage() for r in log_capture]
    assert any("Motion ROI: zoom=1.0 (full frame, no crop)" in m for m in messages)


def test_start_stop_sequence(monitor, mock_components):
    # Setup for success
    monitor.config.fake_hardware = True

    monitor.start()

    assert monitor._running is True

    # Check components started
    mock_components["storage"].return_value.start.assert_called_once()
    mock_components["alert"].assert_called_once()
    mock_components["overlay_controller"].return_value.setup.assert_called_once()

    # Motion detector checks video device
    # In fake hardware mode, video device is set
    mock_components["motion"].assert_called_once()
    mock_components["motion"].return_value.start.assert_called_once()

    # Overlay generator (dynamic overlay defaults to True?)
    # Need to check config default or mock it
    # Assuming dynamic overlay enabled in mock config
    if monitor.config.alerts.enable_dynamic_overlay:
        mock_components["overlay_generator"].assert_called_once()
        mock_components["overlay_generator"].return_value.start.assert_called_once()

    mock_components["observer"].return_value.start.assert_called_once()
    mock_components["capture"].return_value.start.assert_called_once()

    # Stop
    monitor.stop()
    assert monitor._running is False

    mock_components["motion"].return_value.stop.assert_called_once()
    mock_components["capture"].return_value.stop.assert_called_once()
    mock_components["observer"].return_value.stop.assert_called_once()
    mock_components["storage"].return_value.stop.assert_called_once()


def test_run_loop(monitor, mock_components):
    # Test run loop briefly
    monitor.config.fake_hardware = True

    # Configure mock motion detector return
    mock_components["motion"].return_value.get_motion_sample.return_value = (0, 0.0)
    mock_components["storage"].return_value.get_usage.return_value = (100, 1000)

    with patch("time.sleep") as mock_sleep:
        # Raise exception to break loop
        mock_sleep.side_effect = KeyboardInterrupt

        monitor.run()

        # Verify it started and stopped
        assert monitor._running is False  # Should be stopped by finally block


def _health_check_time_sequence():
    """An always-increasing fake clock for bbwatch.main.time.time.

    Patching time.time() globally means logging's own LogRecord timestamps
    consume calls too, so the exact number of calls before the code under
    test reads the clock is not controllable. Instead of pinning specific
    values, each call advances by a fixed 6s step: last_health_check is
    read once before the loop, then re-read ~2 calls later inside the
    first iteration (now_hb, now) — a 12s gap that reliably clears the
    10s health-check threshold regardless of how many logging calls fall
    in between.
    """
    value = 0.0
    while True:
        yield value
        value += 6.0


class TestHealthCheck:
    """The main loop's throttled health check is the only thing that
    surfaces a dead capture thread or stalled motion detector — a silent
    failure here means bbwatch looks fine while not actually monitoring.
    """

    def test_logs_error_when_motion_detector_unhealthy(self, monitor, mock_components, log_capture):
        monitor.config.fake_hardware = True
        mock_components["motion"].return_value.get_motion_sample.return_value = (0, 0.0)
        mock_components["motion"].return_value.is_healthy.return_value = False
        mock_components["motion"].return_value.last_frame_age_s.return_value = 42.0

        # Force the throttled health-check branch (now - last_health_check >= 10.0)
        # to run on the very first loop iteration.
        with patch("bbwatch.main.time.time", side_effect=_health_check_time_sequence()):
            with patch("bbwatch.main.time.sleep", side_effect=KeyboardInterrupt):
                monitor.run()

        messages = [r.getMessage() for r in log_capture if r.levelno == logging.ERROR]
        assert any("Motion detector UNHEALTHY" in m and "42.0" in m for m in messages)

    def test_logs_error_when_audio_capture_not_running(self, monitor, mock_components, log_capture):
        monitor.config.fake_hardware = True
        mock_components["motion"].return_value.get_motion_sample.return_value = (0, 0.0)
        mock_components["motion"].return_value.is_healthy.return_value = True
        mock_components["capture"].return_value.is_running.return_value = False

        with patch("bbwatch.main.time.time", side_effect=_health_check_time_sequence()):
            with patch("bbwatch.main.time.sleep", side_effect=KeyboardInterrupt):
                monitor.run()

        messages = [r.getMessage() for r in log_capture if r.levelno == logging.ERROR]
        assert any("Audio capture UNHEALTHY" in m and "FFmpeg not running" in m for m in messages)

    def test_no_health_error_when_all_components_healthy(self, monitor, mock_components, log_capture):
        monitor.config.fake_hardware = True
        mock_components["motion"].return_value.get_motion_sample.return_value = (0, 0.0)
        mock_components["motion"].return_value.is_healthy.return_value = True
        mock_components["capture"].return_value.is_running.return_value = True
        mock_components["alert"].return_value.recording_error = None

        with patch("bbwatch.main.time.time", side_effect=_health_check_time_sequence()):
            with patch("bbwatch.main.time.sleep", side_effect=KeyboardInterrupt):
                monitor.run()

        messages = [r.getMessage() for r in log_capture if r.levelno == logging.ERROR]
        assert not any("UNHEALTHY" in m for m in messages)

    def test_logs_error_when_clip_recording_failed(self, monitor, mock_components, log_capture):
        """Failure path: a failed ffmpeg clip must keep being reported, not just logged once."""
        monitor.config.fake_hardware = True
        mock_components["motion"].return_value.get_motion_sample.return_value = (0, 0.0)
        mock_components["motion"].return_value.is_healthy.return_value = True
        mock_components["capture"].return_value.is_running.return_value = True
        mock_components["alert"].return_value.recording_error = "ffmpeg exit 1: connection refused"

        with patch("bbwatch.main.time.time", side_effect=_health_check_time_sequence()):
            with patch("bbwatch.main.time.sleep", side_effect=KeyboardInterrupt):
                monitor.run()

        messages = [r.getMessage() for r in log_capture if r.levelno == logging.ERROR]
        assert any("Clip recording UNHEALTHY" in m and "connection refused" in m for m in messages)

    def test_stop_finalizes_in_progress_clip(self, monitor, mock_components):
        monitor.config.fake_hardware = True
        mock_components["motion"].return_value.get_motion_sample.return_value = (0, 0.0)

        with patch("bbwatch.main.time.sleep", side_effect=KeyboardInterrupt):
            monitor.run()

        mock_components["alert"].return_value.shutdown.assert_called_once()

    def test_motion_frames_feed_alert_manager_with_sample_id(self, monitor, mock_components):
        """Motion must reach the alert state machine (it starts recordings), tagged with its frame id."""
        monitor.config.fake_hardware = True
        monitor.config.motion.motion_threshold_percent = 1.0
        mock_components["motion"].return_value.get_motion_sample.return_value = (42, 2.5)

        with patch("bbwatch.main.time.sleep", side_effect=KeyboardInterrupt):
            monitor.run()

        mock_components["alert"].return_value.process_motion.assert_called_with(True, sample_id=42)

    def test_logs_error_when_live_video_stalled(self, monitor, mock_components, log_capture):
        """Failure path: a frozen babycam video must be reported every health check."""
        monitor.config.fake_hardware = True
        monitor.config.watchdog.enabled = True
        mock_components["motion"].return_value.get_motion_sample.return_value = (0, 0.0)
        mock_components["motion"].return_value.is_healthy.return_value = True
        mock_components["capture"].return_value.is_running.return_value = True
        mock_components["alert"].return_value.recording_error = None

        with patch("bbwatch.main.StreamWatchdog") as wd:
            wd.return_value.video_stalled = True
            with patch("bbwatch.main.time.time", side_effect=_health_check_time_sequence()):
                with patch("bbwatch.main.time.sleep", side_effect=KeyboardInterrupt):
                    monitor.run()

        messages = [r.getMessage() for r in log_capture if r.levelno == logging.ERROR]
        assert any("Live video UNHEALTHY" in m for m in messages)


class TestStreamHealthWiring:
    """BabyMonitor builds the live-picture check from config (component itself mocked)."""

    @pytest.fixture
    def health_monitor(self, monitor):
        monitor.config.fake_hardware = False
        monitor.config.stream_health = StreamHealthConfig()
        monitor.config.alerts.stream_url = "rtsp://pi:8554/babycam"
        monitor.config.alerts.overlay_clock = False
        monitor.config.alerts.enable_dynamic_overlay = True
        monitor.config.audio.device_index = "rtsp://pi:8554/babycam"
        monitor.config.watchdog.go2rtc_api_url = "http://pi:1984"
        monitor.config.watchdog.go2rtc_username = ""
        monitor.config.watchdog.go2rtc_password = ""
        return monitor

    def test_reads_the_camera_clock_on_babycam(self, health_monitor) -> None:
        with (
            patch("bbwatch.main.StreamHealthMonitor") as shm,
            patch("bbwatch.main.FFmpegFrameGrabber") as grabber,
        ):
            health_monitor._start_stream_health()
        kwargs = shm.call_args.kwargs
        assert kwargs["live_url"] == "rtsp://pi:8554/babycam"
        assert kwargs["config"].picture_check_enabled is True
        assert grabber.call_args.kwargs["crop"] == StreamHealthConfig().clock_region
        shm.return_value.start.assert_called_once()

    def test_overlay_clock_on_disables_the_picture_check_loudly(self, health_monitor, log_capture) -> None:
        """The overlay's own clock never stops: reading it would always say 'live'."""
        health_monitor.config.alerts.overlay_clock = True
        with patch("bbwatch.main.StreamHealthMonitor") as shm:
            health_monitor._start_stream_health()
        assert shm.call_args.kwargs["config"].picture_check_enabled is False
        assert shm.call_args.kwargs["config"].daily_restart_enabled is True
        assert any(r.levelname == "ERROR" and "Picture check DISABLED" in r.getMessage() for r in log_capture)

    def test_disabled_by_config(self, health_monitor) -> None:
        health_monitor.config.stream_health.enabled = False
        with patch("bbwatch.main.StreamHealthMonitor") as shm:
            health_monitor._start_stream_health()
        shm.assert_not_called()

    def test_skipped_under_fake_hardware(self, health_monitor) -> None:
        health_monitor.config.fake_hardware = True
        with patch("bbwatch.main.StreamHealthMonitor") as shm:
            health_monitor._start_stream_health()
        shm.assert_not_called()

    def test_frozen_verdict_drives_the_overlay_banner(self, health_monitor) -> None:
        health_monitor._overlay_generator = MagicMock()
        health_monitor._on_picture_frozen(True)
        health_monitor._overlay_generator.set_banner.assert_called_with("LIVE PICTURE FROZEN - restarting video")
        health_monitor._on_picture_frozen(False)
        health_monitor._overlay_generator.set_banner.assert_called_with(None)


class TestNotificationsWiring:
    """One queued notifier shared by alerts, stream health and the watchdog."""

    @pytest.fixture
    def notif_monitor(self, monitor):
        monitor.config.notifications = NotificationsConfig(enabled=True, ntfy_url="http://pi:8090/topic")
        monitor._overlay_generator = MagicMock()
        yield monitor
        if monitor._queued_notifier is not None:
            monitor._queued_notifier.stop(timeout_s=0.1)

    def test_disabled_sends_nothing(self, monitor) -> None:
        monitor._start_notifications()
        assert monitor._queued_notifier is None and monitor._alert_notifications is None

    def test_enabled_builds_queue_alerts_and_stream_priority(self, notif_monitor) -> None:
        with patch("bbwatch.main.QueuedNotifier") as qn:
            notif_monitor._start_notifications()
        qn.return_value.start.assert_called_once()
        assert notif_monitor._alert_notifications is not None
        notif_monitor._stream_notifier.send("frozen")
        qn.return_value.send.assert_called_once_with("frozen", "high")

    def test_stream_problems_off(self, notif_monitor) -> None:
        notif_monitor.config.notifications = NotificationsConfig(
            enabled=True, ntfy_url="http://pi:8090/t", stream_problems=False
        )
        with patch("bbwatch.main.QueuedNotifier") as qn:
            notif_monitor._start_notifications()
        notif_monitor._stream_notifier.send("frozen")
        qn.return_value.send.assert_not_called()

    def test_alert_inputs_reach_the_notifications(self, notif_monitor) -> None:
        notif_monitor._alert_manager = MagicMock(audio_active=True, trigger_source="both")
        notif_monitor._alert_notifications = MagicMock()
        notif_monitor._update_alert_notifications()
        kwargs = notif_monitor._alert_notifications.update.call_args.kwargs
        assert kwargs["sound_hot"] is True and kwargs["motion_hot"] is True

    def test_failing_notifier_shows_banner_and_logs_error(self, notif_monitor, log_capture) -> None:
        notif_monitor._queued_notifier = MagicMock()
        notif_monitor._queued_notifier.is_healthy.return_value = False
        notif_monitor._queued_notifier.last_error = "ntfy http://pi:8090/…: refused"
        notif_monitor._check_notifier_health()
        notif_monitor._overlay_generator.set_banner.assert_called_with("PHONE ALERTS NOT DELIVERED - check ntfy")
        assert any(r.levelname == "ERROR" and "notifications UNHEALTHY" in r.getMessage() for r in log_capture)
        notif_monitor._queued_notifier.is_healthy.return_value = True
        notif_monitor._check_notifier_health()
        notif_monitor._overlay_generator.set_banner.assert_called_with(None)

    def test_frozen_picture_banner_wins_over_notifier_banner(self, notif_monitor) -> None:
        notif_monitor._notify_failing = True
        notif_monitor._on_picture_frozen(True)
        notif_monitor._overlay_generator.set_banner.assert_called_with("LIVE PICTURE FROZEN - restarting video")
        notif_monitor._on_picture_frozen(False)
        notif_monitor._overlay_generator.set_banner.assert_called_with("PHONE ALERTS NOT DELIVERED - check ntfy")

    def test_watchdog_disconnects_not_notified_by_default(self, notif_monitor) -> None:
        notif_monitor.config.watchdog.enabled = True
        with patch("bbwatch.main.StreamWatchdog") as wd, patch("bbwatch.main.QueuedNotifier"):
            notif_monitor.start()
        assert wd.call_args.kwargs["notify_disconnect"] is False
