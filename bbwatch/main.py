"""Main entry point for bbwatch baby monitor."""

import argparse
import logging
import signal
import sys
import time
from pathlib import Path

from watchdog.observers import Observer
from watchdog.observers.api import BaseObserver

from bbwatch import __version__
from bbwatch.alert import AlertManager
from bbwatch.capture import SlidingWindowCapture
from bbwatch.config import BBWatchConfig, get_default_config_path
from bbwatch.detector import SegmentHandler
from bbwatch.go2rtc_api import Go2rtcApi
from bbwatch.hardware_detector import HardwareDetector
from bbwatch.motion import MotionDetector
from bbwatch.notifications import AlertNotifications
from bbwatch.notifier import (
    FixedPriority,
    Notifier,
    NtfyTransport,
    NullNotifier,
    QueuedNotifier,
    Transport,
    make_transport,
)
from bbwatch.overlay import OverlayController
from bbwatch.overlay_generator import OverlayGenerator
from bbwatch.recording import FFmpegFrameGrabber
from bbwatch.sources import (
    ALSASource,
    AudioSource,
    MockAudioSource,
    MockVideoSource,
    RPiCameraSource,
    RTSPAudioSource,
    RTSPVideoSource,
    V4L2Source,
    VideoSource,
)
from bbwatch.storage import StorageManager
from bbwatch.stream_health import StreamHealthMonitor
from bbwatch.watchdog import StreamWatchdog

LOGGER = logging.getLogger(__name__)


def setup_logging(level: str = "INFO") -> None:
    """Configure logging for bbwatch.

    Args:
        level: Log level (DEBUG, INFO, WARNING, ERROR).
    """
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s - [%(levelname)s] - %(name)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


class BabyMonitor:
    """Main baby monitor application.

    Coordinates all components: audio capture, detection,
    storage management, and overlay updates.
    """

    def __init__(self, config_path: Path | None = None) -> None:
        """Initialize the baby monitor.

        Args:
            config_path: Path to config.yaml. Uses default if None.
        """
        # Load configuration
        if config_path is None:
            config_path = get_default_config_path()

        self.config = BBWatchConfig.from_yaml(Path(config_path))
        self.config = self.config.resolve_paths()
        self.config.ensure_directories()

        setup_logging(self.config.log_level)

        LOGGER.info(f"bbwatch v{__version__} starting")
        LOGGER.info(f"Data directory: {self.config.data_dir}")

        # Component references (initialized in start())
        self._capture: SlidingWindowCapture | None = None
        self._storage: StorageManager | None = None
        self._observer: BaseObserver | None = None
        self._overlay_controller: OverlayController | None = None
        self._overlay_generator: OverlayGenerator | None = None
        self._motion_detector: MotionDetector | None = None
        self._alert_manager: AlertManager | None = None
        self._watchdog: StreamWatchdog | None = None
        self._stream_health: StreamHealthMonitor | None = None
        self._running = False

        # Notifications: one queued sender shared by every component, so no
        # caller ever does network I/O (see bbwatch/notifier.py).
        self._queued_notifier: QueuedNotifier | None = None
        self._stream_notifier: Notifier = NullNotifier()
        self._alert_notifications: AlertNotifications | None = None

        # Overlay banner sources. Simple bools written by the stream-health
        # thread / main loop; _refresh_banner() picks the text.
        self._picture_frozen = False
        self._notify_failing = False

        # Detected hardware sources
        self._audio_source: AudioSource | None = None
        self._video_source: VideoSource | None = None

    def _detect_hardware(self) -> bool:
        """Detect and configure audio/video sources.

        Returns:
            True if at least one critical path is available (audio OR video).
        """
        detector = HardwareDetector(fake=self.config.fake_hardware)

        LOGGER.info("=" * 50)
        LOGGER.info("HARDWARE DETECTION")
        LOGGER.info("=" * 50)

        # Discover all available sources
        audio_sources = self._discover_audio_sources(detector)
        video_sources = self._discover_video_sources(detector)

        # Select best available source for each
        self._audio_source = self._select_source(audio_sources, "Audio")
        self._video_source = self._select_source(video_sources, "Motion Detection")

        LOGGER.info("=" * 50)
        LOGGER.info(f"Cry Detection:     {'ENABLED' if self._audio_source else 'DISABLED'}")
        LOGGER.info(f"Motion Detection:  {'ENABLED' if self._video_source else 'DISABLED'}")
        LOGGER.info("=" * 50)

        # Return True if at least one critical path is available
        return self._audio_source is not None or self._video_source is not None

    def _discover_audio_sources(self, detector: HardwareDetector) -> list[AudioSource]:
        """Build list of potential audio sources, in priority order."""
        if self.config.fake_hardware:
            return [MockAudioSource("Audio")]

        sources: list[AudioSource] = []

        # Option 1: Docker network RTSP (highest priority in Docker mode)
        if isinstance(self.config.audio.device_index, str) and self.config.audio.device_index.startswith("rtsp://"):
            sources.append(RTSPAudioSource(self.config.audio.device_index))

        # Option 2: Local ALSA devices
        for device in detector.detect_audio_devices():
            sources.append(ALSASource(device.alsa_id))

        # No mock fallback outside --fake-hardware: a monitor that silently
        # pretends to listen is worse than one that refuses to start.
        return sources

    def _discover_video_sources(self, detector: HardwareDetector) -> list[VideoSource]:
        """Build list of potential video sources, in priority order."""
        if self.config.fake_hardware:
            return [MockVideoSource("Video")]

        sources: list[VideoSource] = []

        # Option 1: Pi Camera via RTSP restream (go2rtc holds the hardware lock)
        for device in detector.detect_picamera_devices():
            sources.append(RPiCameraSource(device.path))

        # Option 2: V4L2 USB cameras
        for device in detector.detect_video_devices():
            sources.append(V4L2Source(device.path))

        # Option 3: RTSP restream. Explicit motion.stream_url wins; otherwise
        # derive the host from an RTSP audio URL (Docker mode). The explicit
        # form is required for camera-only deployments where audio is disabled.
        raw_video_url = self._raw_video_url()
        if raw_video_url:
            sources.append(RTSPVideoSource(raw_video_url))

        # No mock fallback outside --fake-hardware (see _discover_audio_sources).
        return sources

    def _raw_video_url(self) -> str | None:
        """The camera's own RTSP stream (no overlay), or None if unknown.

        Explicit motion.stream_url wins; otherwise derived from an RTSP audio
        URL (Docker mode: .../babycam -> .../raw_video).
        """
        if self.config.motion.stream_url:
            return self.config.motion.stream_url
        if isinstance(self.config.audio.device_index, str) and self.config.audio.device_index.startswith("rtsp://"):
            return self.config.audio.device_index.rsplit("/", 1)[0] + "/raw_video"
        return None

    def _start_stream_health(self) -> None:
        """Start the daily go2rtc restart / frozen-picture check, if configured."""
        sh = self.config.stream_health
        if not sh.enabled or not (sh.daily_restart_enabled or sh.picture_check_enabled):
            LOGGER.info("Stream health disabled by config")
            return
        if self.config.fake_hardware:
            LOGGER.info("Stream health skipped under --fake-hardware (no go2rtc)")
            return
        check_picture = sh.picture_check_enabled
        if check_picture and self.config.alerts.overlay_clock and self.config.alerts.enable_dynamic_overlay:
            # The overlay's clock never stops and sits on the camera clock:
            # the check would always see a ticking clock (false reassurance).
            LOGGER.error(
                "Picture check DISABLED: it reads the camera clock stamped by go2rtc, but "
                "alerts.overlay_clock is true (set it false and install deploy/go2rtc-host.yaml)"
            )
            check_picture = False
        wd = self.config.watchdog
        self._stream_health = StreamHealthMonitor(
            config=sh.model_copy(update={"picture_check_enabled": check_picture}),
            live_url=sh.live_url or self.config.alerts.stream_url,
            grabber=FFmpegFrameGrabber(timeout_s=sh.grab_timeout_s, crop=sh.clock_region),
            restarter=Go2rtcApi(wd.go2rtc_api_url, wd.go2rtc_username, wd.go2rtc_password),
            notifier=self._stream_notifier,
            on_frozen_change=self._on_picture_frozen,
        )
        self._stream_health.start()

    def _start_notifications(self) -> None:
        """Build the shared queued notifier and the alert notifications.

        `notifications` (local ntfy) when enabled; otherwise the legacy
        `watchdog.notifier` settings, if any; otherwise nothing is sent.
        """
        n = self.config.notifications
        transport: Transport
        if n.enabled:
            transport = NtfyTransport(n.ntfy_url, timeout_s=n.timeout_s, title=n.title)
        else:
            legacy = make_transport(self.config.watchdog, timeout_s=n.timeout_s)
            if legacy is None:
                LOGGER.info("Phone notifications disabled by config")
                return
            transport = legacy
        self._queued_notifier = QueuedNotifier(
            transport,
            queue_size=n.queue_size,
            max_age_s=n.max_age_s,
            retry_max_s=n.retry_max_s,
            failures_before_unhealthy=n.failures_before_banner,
            probe_interval_s=n.probe_interval_s,
        )
        self._queued_notifier.start()
        if not n.enabled:
            self._stream_notifier = self._queued_notifier
            return
        if n.stream_problems:
            self._stream_notifier = FixedPriority(self._queued_notifier, n.stream_priority)
        self._alert_notifications = AlertNotifications(n, self._queued_notifier)

    def _refresh_banner(self) -> None:
        """Show the most important warning on the overlay (frozen picture first)."""
        if self._overlay_generator is None:
            return
        if self._picture_frozen:
            if self.config.stream_health.auto_restart:
                text: str | None = "LIVE PICTURE FROZEN - restarting video"
            else:
                text = "LIVE PICTURE FROZEN - restart go2rtc"
        elif self._notify_failing:
            text = "PHONE ALERTS NOT DELIVERED - check ntfy"
        else:
            text = None
        self._overlay_generator.set_banner(text)

    def _on_picture_frozen(self, frozen: bool) -> None:
        """Show/clear the frozen-picture banner (called from the stream-health thread)."""
        self._picture_frozen = frozen
        self._refresh_banner()

    def _check_notifier_health(self) -> None:
        """Main-loop health check: failing notifications go on the overlay and the log."""
        q = self._queued_notifier
        if q is None:
            return
        failing = not q.is_healthy()
        if failing:
            LOGGER.error(f"Phone notifications UNHEALTHY: {q.last_error or 'notifier thread died'}")
        if failing != self._notify_failing:
            self._notify_failing = failing
            if not failing:
                LOGGER.info("Phone notifications healthy again")
            self._refresh_banner()

    def _update_alert_notifications(self) -> None:
        """Main loop: queue phone notifications on new alerts (no I/O)."""
        if self._alert_notifications is None or self._alert_manager is None:
            return
        source = self._alert_manager.trigger_source
        self._alert_notifications.update(
            sound_hot=self._alert_manager.audio_active,
            motion_hot=source in ("motion", "both"),
            now=time.monotonic(),
        )

    @staticmethod
    def _select_source(sources: list[AudioSource | VideoSource], name: str) -> AudioSource | VideoSource | None:
        """Pick first available source from list.

        Args:
            sources: List of sources to try, in priority order.
            name: Human-readable name for logging.

        Returns:
            First available source, or None if no sources available.
        """
        for source in sources:
            if source.is_available():
                LOGGER.info(f"{name}: {source}")
                return source

        LOGGER.warning(f"{name}: NO SOURCES AVAILABLE")
        return None

    def start(self) -> None:
        """Start all monitor components."""
        if self._running:
            raise RuntimeError("Monitor already running")

        # Detect hardware
        if not self._detect_hardware():
            raise RuntimeError("Required hardware not found")

        # Start storage manager
        self._storage = StorageManager(
            wav_dir=self.config.storage.wav_dir,
            max_size_mb=self.config.storage.max_size_mb,
            check_interval_s=self.config.storage.cleanup_interval_s,
        )
        self._storage.start()

        # Setup alert manager
        self._alert_manager = AlertManager(self.config.alerts)

        # Legacy Overlay Controller (for static images if dynamic disabled, or just setup)
        # Keeps compatibility with status file updates
        self._overlay_controller = OverlayController(
            overlay_dir=self.config.alerts.overlay_dir,
            status_file=self.config.alerts.status_file,
            health_timeout_s=self.config.alerts.health_timeout_s,
        )
        self._overlay_controller.setup()

        # New Dynamic Components
        if self._video_source:
            # Motion Detector
            LOGGER.info(f"Initializing motion detector on {self._video_source}")
            self._motion_detector = MotionDetector(
                device_index=self._video_source.open(),
                threshold=self.config.motion.threshold,
                blur_size=self.config.motion.blur_size,
                history_len=self.config.motion.history_len,
                motion_threshold_percent=self.config.motion.motion_threshold_percent,
                dilation_iterations=self.config.motion.dilation_iterations,
                fps=self.config.motion.fps,
                zoom=self.config.motion.zoom,
                offset_x=self.config.motion.offset_x,
                offset_y=self.config.motion.offset_y,
                process_width=self.config.motion.process_width,
                latency_report_interval_s=self.config.latency_report_interval_s,
                equalize_luminosity=self.config.motion.equalize_luminosity,
                clahe_clip_limit=self.config.motion.clahe_clip_limit,
            )
            # zoom/offset/process_width have no effect on the video anyone
            # watches — only on the ROI MotionDetector analyzes internally.
            # Log the resolved values explicitly so a config change (or the
            # lack of one) is verifiable without reading source or attaching
            # a debugger.
            if self.config.motion.zoom > 1.0:
                LOGGER.info(
                    f"Motion ROI: zoom={self.config.motion.zoom} offset_x={self.config.motion.offset_x} "
                    f"offset_y={self.config.motion.offset_y} process_width={self.config.motion.process_width} "
                    "(crops the analysis region only — does not change the streamed video)"
                )
            else:
                LOGGER.info("Motion ROI: zoom=1.0 (full frame, no crop)")

        # Overlay Generator
        overlay_pipe = self.config.data_dir / "overlays/overlay.pipe"
        if self.config.alerts.enable_dynamic_overlay:
            LOGGER.info(f"Initializing dynamic overlay generator (pipe={overlay_pipe})")
            self._overlay_generator = OverlayGenerator(
                pipe_path=overlay_pipe,
                width=self.config.alerts.overlay_width,
                height=self.config.alerts.overlay_height,
                fps=self.config.alerts.overlay_fps,
                history_len=self.config.motion.history_len,
                latency_report_interval_s=self.config.latency_report_interval_s,
                drop_stale_frames=self.config.alerts.overlay_drop_stale_frames,
                draw_clock=self.config.alerts.overlay_clock,
            )
            self._overlay_generator.start()
        else:
            LOGGER.info("Dynamic overlay disabled by config")

        # Start motion detector if video device available
        if self._motion_detector:
            self._motion_detector.start()

        # Audio pipeline (file watcher + capture) — only with a real audio source.
        # _detect_hardware() allows video-only operation; make that explicit
        # and loud rather than crashing or pretending to listen.
        if self._audio_source is not None:
            handler = SegmentHandler(
                config=self.config.detection,
                alert_manager=self._alert_manager,
                delete_empty=self.config.storage.delete_empty_segments,
                overlay_generator=self._overlay_generator,
                latency_report_interval_s=self.config.latency_report_interval_s,
            )

            self._observer = Observer()
            self._observer.schedule(
                handler,
                str(self.config.storage.wav_dir),
                recursive=False,
            )
            self._observer.start()

            self._capture = SlidingWindowCapture(
                device=self._audio_source.open(),
                output_dir=self.config.storage.wav_dir,
                segment_duration=self.config.audio.segment_duration_s,
                overlap=self.config.audio.overlap_s,
                sample_rate=self.config.audio.sample_rate,
                channels=self.config.audio.channels,
            )
            self._capture.start()
        else:
            LOGGER.error("No audio source available — CRY DETECTION IS DISABLED for this run")

        self._start_notifications()

        if self.config.watchdog.enabled:
            n = self.config.notifications
            self._watchdog = StreamWatchdog(
                self.config.watchdog,
                self._stream_notifier,
                notify_disconnect=n.viewer_disconnect_alert if n.enabled else True,
            )
            self._watchdog.start()

        self._start_stream_health()

        self._running = True
        LOGGER.info("Baby monitor started successfully")

    def stop(self) -> None:
        """Stop all monitor components gracefully."""
        LOGGER.info("Stopping baby monitor...")

        if self._stream_health:
            self._stream_health.stop()
            self._stream_health = None

        if self._watchdog:
            self._watchdog.stop()
            self._watchdog = None

        if self._overlay_generator:
            LOGGER.info("Stopping overlay generator...")
            self._overlay_generator.stop()
            self._overlay_generator = None

        if self._motion_detector:
            LOGGER.info("Stopping motion detector...")
            self._motion_detector.stop()
            self._motion_detector = None

        if self._capture is not None:
            try:
                self._capture.stop()
            except Exception as e:
                LOGGER.error(f"Error stopping capture: {e}")
            self._capture = None

        if self._observer is not None:
            try:
                self._observer.stop()
                self._observer.join(timeout=5.0)
            except Exception as e:
                LOGGER.error(f"Error stopping observer: {e}")
            self._observer = None

        if self._alert_manager is not None:
            self._alert_manager.shutdown()

        if self._storage is not None:
            try:
                self._storage.stop()
            except Exception as e:
                LOGGER.error(f"Error stopping storage: {e}")
            self._storage = None

        if self._queued_notifier is not None:
            self._queued_notifier.stop()
            self._queued_notifier = None
        self._alert_notifications = None

        self._running = False
        LOGGER.info("Baby monitor stopped")

    def run(self) -> None:
        """Run the main monitoring loop."""
        try:
            self.start()

            last_health_check = time.time()
            last_heartbeat = 0.0
            while self._running:
                # Heartbeat status.json so liveness reflects the process being
                # alive, not audio activity specifically — otherwise a
                # camera-only deployment (no audio source) reads as
                # permanently unhealthy once health_timeout_s elapses.
                # Throttled: this is a disk write, not free at 20Hz.
                now_hb = time.time()
                if self._alert_manager is not None and now_hb - last_heartbeat >= 1.0:
                    last_heartbeat = now_hb
                    self._alert_manager.heartbeat()

                # Update legacy overlay logic (file linking)
                if self._overlay_controller is not None:
                    self._overlay_controller.update()

                # Motion feeds the alert state machine (and so clip recording)
                # whether or not the dynamic overlay is enabled.
                motion_level = 0.0
                motion_detected = False
                if self._motion_detector:
                    motion_seq, motion_level = self._motion_detector.get_motion_sample()
                    motion_detected = motion_level > self.config.motion.motion_threshold_percent
                    if self._alert_manager:
                        self._alert_manager.process_motion(motion_detected, sample_id=motion_seq)

                self._update_alert_notifications()

                # --- Update Dynamic Data ---
                if self._overlay_generator and self._running:
                    # Get audio level and cry status (audio only: motion has its own indicator)
                    audio_level = 0.0
                    audio_alert = False
                    latency_ms = None
                    if self._alert_manager:
                        audio_level = self._alert_manager.current_intensity
                        audio_alert = self._alert_manager.audio_active
                        latency_ms = self._alert_manager.last_latency_ms

                    # Update overlay
                    self._overlay_generator.update_state(
                        motion_detected=motion_detected,
                        audio_alert=audio_alert,
                        motion_level=motion_level,
                        audio_level=audio_level,
                        latency_ms=latency_ms,
                    )

                # Component health check (throttled): a dead capture thread
                # must be reported, never silently served as stale data.
                now = time.time()
                if now - last_health_check >= 10.0:
                    last_health_check = now
                    if self._motion_detector and not self._motion_detector.is_healthy():
                        LOGGER.error(
                            "Motion detector UNHEALTHY: capture thread dead or no frame "
                            f"for {self._motion_detector.last_frame_age_s()} s"
                        )
                    if self._capture and not self._capture.is_running():
                        LOGGER.error("Audio capture UNHEALTHY: FFmpeg not running — cry detection is down")
                    if self._watchdog and self._watchdog.video_stalled:
                        LOGGER.error("Live video UNHEALTHY: stream frozen — restart go2rtc (make restart)")
                    if self._stream_health and not self._stream_health.is_alive():
                        LOGGER.error("Stream health UNHEALTHY: its thread died — frozen live picture would go unnoticed")
                    if self._stream_health and self._stream_health.picture_frozen:
                        LOGGER.error("Live picture UNHEALTHY: frozen camera picture under a live overlay")
                    if self._alert_manager and (rec_err := self._alert_manager.recording_error):
                        LOGGER.error(f"Clip recording UNHEALTHY: last clip failed — {rec_err}")
                    self._check_notifier_health()

                time.sleep(0.05)  # 20Hz — responsive overlay state updates

        except KeyboardInterrupt:
            LOGGER.info("Received interrupt signal")
        finally:
            self.stop()


def parse_args() -> argparse.Namespace:
    """Parse command line arguments.

    Returns:
        Parsed arguments namespace.
    """
    parser = argparse.ArgumentParser(
        prog="bbwatch",
        description="FOSS Baby Monitor with cry detection",
    )

    parser.add_argument(
        "-c",
        "--config",
        type=Path,
        default=None,
        help="Path to config.yaml",
    )

    parser.add_argument(
        "-v",
        "--version",
        action="version",
        version=f"bbwatch {__version__}",
    )

    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug logging",
    )

    parser.add_argument(
        "--fake-hardware",
        action="store_true",
        help="Use fake hardware for testing",
    )

    return parser.parse_args()


def main() -> int:
    """Main entry point.

    Returns:
        Exit code (0 for success).
    """
    args = parse_args()

    if args.debug:
        setup_logging("DEBUG")
    else:
        setup_logging("INFO")

    # Create monitor
    monitor = BabyMonitor(config_path=args.config)

    if args.fake_hardware:
        monitor.config.fake_hardware = True

    # Setup signal handlers
    def signal_handler(signum: int, frame: object) -> None:
        LOGGER.info(f"Received signal {signum}")
        monitor.stop()

    signal.signal(signal.SIGTERM, signal_handler)
    signal.signal(signal.SIGINT, signal_handler)

    # Run
    try:
        monitor.run()
        return 0
    except Exception as e:
        LOGGER.error(f"Fatal error: {e}", exc_info=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
