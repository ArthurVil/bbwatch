"""Configuration management for bbwatch using Pydantic."""

import enum
import logging
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

LOGGER = logging.getLogger(__name__)


class StrictModel(BaseModel):
    """Base for all config sections: unknown keys are a hard error.

    A typo'd key silently falling back to a default is a silent failure —
    the operator believes a tuning applies when it does not.
    """

    model_config = ConfigDict(extra="forbid")


class HostConfig(StrictModel):
    """Host hardware configuration (physical paths)."""

    video_device: str = Field(default="/dev/video0")
    pulse_source: str = Field(default="")
    pulse_cookie: Path = Field(default=Path.home() / ".config/pulse/cookie")
    pulse_server: str = Field(default=f"unix:/run/user/{Path.home().name}/pulse/native")


class AudioConfig(StrictModel):
    """Audio capture configuration."""

    segment_duration_s: float = Field(default=3.0, ge=0.1, le=10.0)
    overlap_s: float = Field(default=1.0, ge=0.0)
    sample_rate: int = Field(default=16000, ge=8000, le=48000)
    channels: int = Field(default=1, ge=1, le=2)
    device_index: str = Field(default="0")

    @field_validator("overlap_s")
    @classmethod
    def overlap_less_than_duration(cls, v: float, info: ValidationInfo) -> float:
        """Ensure overlap is less than segment duration."""
        duration = info.data.get("segment_duration_s", 3.0)
        if v >= duration:
            raise ValueError(f"overlap_s ({v}) must be less than segment_duration_s ({duration})")
        return v


class DetectionConfig(StrictModel):
    """Cry detection configuration."""

    bandpass_low_hz: float = Field(default=250.0, ge=50.0, le=1000.0)
    bandpass_high_hz: float = Field(default=800.0, ge=200.0, le=2000.0)
    rms_threshold: float = Field(default=0.02, ge=0.001, le=1.0)
    min_active_ratio: float = Field(default=0.3, ge=0.0, le=1.0)
    silence_threshold: float = Field(default=0.001, ge=0.0, le=0.1)
    window_ms: float = Field(default=100.0, ge=10.0, le=1000.0)

    @field_validator("bandpass_high_hz")
    @classmethod
    def high_greater_than_low(cls, v: float, info: ValidationInfo) -> float:
        """Ensure high frequency is greater than low."""
        low = info.data.get("bandpass_low_hz", 250.0)
        if v <= low:
            raise ValueError(f"bandpass_high_hz ({v}) must be greater than bandpass_low_hz ({low})")
        return v


class StorageConfig(StrictModel):
    """Disk storage configuration."""

    wav_dir: Path = Field(default=Path("wav_segments"))
    max_size_mb: float = Field(default=1024.0, ge=100.0, le=10000.0)
    delete_empty_segments: bool = Field(default=True)
    cleanup_interval_s: float = Field(default=60.0, ge=10.0)


class AlertDestination(str, enum.Enum):
    """Where alert screenshots and clips are written."""

    LOCAL = "local"  # data/clips, data/screenshots — kept on the SD card
    CLOUD = "cloud"  # data/outbox — moved to Drive by the host upload timer
    BOTH = "both"  # local, plus a hard link in data/outbox for upload


class AlertActionsConfig(StrictModel):
    """What happens when an alert triggers, chosen once at startup.

    The live overlay always shows the alert; these are the extra side effects.
    The bbwatch process never uploads anything itself: "cloud" only places
    files in the outbox, which the opt-in host timer (deploy/) empties.
    """

    screenshot: bool = Field(default=False)  # one JPEG when the alert triggers
    # With screenshot on: one more JPEG every N seconds while the alert stays
    # on (home-watch mode: a moving intruder keeps the alert on). 0 = only the
    # one at trigger. At least 1 s otherwise.
    screenshot_interval_s: float = Field(default=0.0, ge=0.0, le=3600.0)
    clip: bool = Field(default=False)  # record until the alert clears
    destination: AlertDestination = Field(default=AlertDestination.LOCAL)

    @field_validator("screenshot_interval_s")
    @classmethod
    def interval_off_or_at_least_1s(cls, v: float) -> float:
        if 0.0 < v < 1.0:
            raise ValueError("screenshot_interval_s must be 0 (off) or at least 1 s")
        return v


class AlertConfig(StrictModel):
    """Alert configuration."""

    status_file: Path = Field(default=Path("status.json"))
    overlay_dir: Path = Field(default=Path("overlays"))

    # Hysteresis thresholds
    trigger_high: float = Field(default=0.03, ge=0.001, le=1.0)
    trigger_low: float = Field(default=0.015, ge=0.001, le=1.0)

    # Timing
    cooldown_s: float = Field(default=5.0, ge=0.0)

    # Motion as an alert source (alongside audio). Motion counts once at
    # least motion_min_frames frames within the last motion_window_s are
    # above motion.motion_threshold_percent. Frames need not be consecutive
    # (real movement flickers frame to frame), but more than one is
    # required, which filters a single-frame lighting jump.
    motion_triggers_alert: bool = Field(default=True)
    motion_min_frames: int = Field(default=3, ge=1, le=100)
    motion_window_s: float = Field(default=1.0, gt=0.0, le=10.0)

    # Actions
    # A clip runs while the alert is active (triggered + cooldown) and stops
    # when it clears; record_max_s caps one file. An alert outlasting the
    # cap rolls over into a new clip.
    record_max_s: float = Field(default=300.0, ge=10.0, le=3600.0)
    # Keep recording at least this long after a clip starts, even if the
    # alert clears sooner: ffmpeg needs 1-2 s just to connect, so a short
    # sound spike would otherwise leave a header-only clip.
    record_min_s: float = Field(default=15.0, ge=0.0, le=300.0)
    actions: AlertActionsConfig = Field(default_factory=AlertActionsConfig)
    health_timeout_s: float = Field(default=10.0, ge=1.0)

    # Video stream for recording/screenshots (RTSP URL)
    stream_url: str = Field(default="rtsp://localhost:8554/babycam")
    # Optional faster screenshot source: an HTTP URL returning one JPEG, e.g.
    # go2rtc's http://<host>:1984/api/frame.jpeg?src=babycam (~0.5 s instead
    # of ~3.5 s for an ffmpeg RTSP grab). Empty = ffmpeg on stream_url. Falls
    # back to ffmpeg when the URL fails.
    snapshot_url: str = Field(default="")
    # RTSP stream for the ffmpeg screenshot grab (no snapshot_url, or it
    # failed). Empty = stream_url. Home mode points both screenshot sources at
    # the plain camera (raw_video): no overlay tint on the evidence.
    screenshot_stream_url: str = Field(default="")
    # Print the date and time on each screenshot (raw_video has no camera clock)
    screenshot_timestamp: bool = Field(default=False)

    # Output directories
    clips_dir: Path = Field(default=Path("clips"))
    screenshots_dir: Path = Field(default=Path("screenshots"))
    # Files for the host upload timer: outbox/clips, outbox/screenshots
    outbox_dir: Path = Field(default=Path("outbox"))

    # Dynamic Overlay
    enable_dynamic_overlay: bool = Field(default=True)
    overlay_fps: int = Field(default=5, ge=1, le=30)
    # Overlay canvas size — must match the composited video resolution AND the
    # -video_size of the overlay pipe input in the go2rtc config, or the
    # overlay is drawn unscaled in a corner of the frame.
    overlay_width: int = Field(default=640, ge=160, le=3840)
    overlay_height: int = Field(default=480, ge=120, le=2160)
    # Frame delivery policy when the overlay pipe's reader (FFmpeg/go2rtc)
    # falls behind: True drops the current frame and sends the freshest
    # state next pass (bounded latency, some loss); False waits for the
    # reader, delivering every frame with no loss but unbounded latency.
    overlay_drop_stale_frames: bool = Field(default=True)
    # Draw the date/time on the overlay. Set false when go2rtc stamps the
    # camera clock on the camera picture instead (deploy/go2rtc-host.yaml):
    # that clock stops when the picture freezes, the overlay's doesn't, and
    # stream_health's picture check needs the camera clock alone.
    overlay_clock: bool = Field(default=True)

    @field_validator("snapshot_url")
    @classmethod
    def snapshot_url_is_http(cls, v: str) -> str:
        if v and not v.startswith(("http://", "https://")):
            raise ValueError("snapshot_url must be empty or an http(s) URL")
        return v

    @field_validator("trigger_low")
    @classmethod
    def low_less_than_high(cls, v: float, info: ValidationInfo) -> float:
        """Ensure trigger_low is less than trigger_high for hysteresis."""
        high = info.data.get("trigger_high", 0.03)
        if v >= high:
            raise ValueError(f"trigger_low ({v}) must be less than trigger_high ({high})")
        return v


class MotionConfig(StrictModel):
    """Motion detection configuration."""

    # Frame differencing parameters
    threshold: int = Field(default=25, ge=1, le=255, description="Pixel difference threshold (0-255)")
    blur_size: int = Field(default=21, ge=3, description="Gaussian blur kernel size (must be odd)")

    # Morphological operations
    dilation_iterations: int = Field(default=2, ge=0, le=10, description="Dilate iterations to fill motion gaps")

    # Detection sensitivity
    motion_threshold_percent: float = Field(
        default=1.0, ge=0.1, le=50.0, description="Percentage of pixels changed to trigger motion"
    )

    # History and performance
    history_len: int = Field(default=100, ge=1, le=1000, description="Motion history buffer size")
    fps: int = Field(default=10, ge=1, le=30, description="Motion detection frame rate")

    # Region of interest (crop before analysis)
    zoom: float = Field(
        default=1.0, ge=1.0, le=10.0, description="Crop factor for the analysis ROI (1.0=full frame, 2.0=center 50%)"
    )
    offset_x: float = Field(
        default=0.0, ge=-1.0, le=1.0, description="Horizontal ROI offset: -1=left edge, 0=centered, 1=right edge"
    )
    offset_y: float = Field(
        default=0.0, ge=-1.0, le=1.0, description="Vertical ROI offset: -1=top edge, 0=centered, 1=bottom edge"
    )
    process_width: int = Field(
        default=640,
        ge=160,
        le=1920,
        description="Max analysis frame width after cropping; bounds CPU cost independent of zoom/source resolution",
    )

    # Camera mode (IR vs color) from the frames motion detection already
    # decodes: mean chroma saturation (0-~180, like ffmpeg signalstats
    # SATAVG). Measured 2026-12-22: IR 0.0, daytime color ~15.
    ir_saturation_below: float = Field(default=0.5, ge=0.0, le=180.0)
    color_saturation_above: float = Field(default=1.5, ge=0.0, le=180.0)
    camera_mode_interval_s: float = Field(default=0.5, ge=0.1, le=60.0)

    # Video input
    stream_url: str = Field(
        default="",
        description="Explicit RTSP URL for motion detection; when empty, derived from an RTSP audio URL",
    )

    # Luminosity normalization before diffing. Raw frame differencing can't
    # tell "the whole frame got brighter" (auto-exposure converging in low
    # light, AC-light flicker) from real motion.
    #
    # History: two earlier revisions of this feature recomputed the
    # equalization adaptively on every frame (first CLAHE, then global
    # cv2.equalizeHist); the second was deployed and reported live as
    # near-constant false-motion flicker after dimming a room. The PROVEN
    # cause and fix is clahe_clip_limit (see below) — measure there, not
    # here, before assuming freezing is what protects you.
    #
    # The current approach also calibrates a brightness-equalization LUT
    # ONCE from the first frame and freezes it for the process's life
    # (bbwatch/motion.py's MotionDetector._build_luminosity_lut), as
    # additional, unproven-by-test insurance: it removes any dependence on
    # two real frames' histograms staying statistically similar (true for
    # simple i.i.d. per-pixel noise, tested here, but not necessarily true
    # for compression artifacts, correlated sensor read noise, or
    # continuous micro-exposure drift — none of which the current test
    # models). The tradeoff freezing does definitely cost: it will NOT
    # track a real lighting change after that first frame (room
    # brightening/dimming later reads exactly as it would with this off,
    # until the process restarts).
    #
    # clahe_clip_limit bounds how steeply the frozen LUT stretches the
    # calibration frame — this is the mechanism actually verified to
    # control noise amplification: a high limit amplifies noise on every
    # frame it's applied to regardless of freezing (measured: unclipped
    # stretching of a narrow, noisy, low-contrast frame reproduces the same
    # ~45% false motion whether recomputed every frame or frozen — freezing
    # alone, without a low clip limit, does not fix the reported bug). 2.0
    # (OpenCV's typical CLAHE default) measured 0% false motion on a
    # synthetic reproduction of the reported bug, both frozen and
    # recomputed per frame at that same limit.
    #
    # Because calibration only ever happens once, ANY low-dynamic-range or
    # otherwise unrepresentative first frame — not just "dim and noisy":
    # glare, mid-AE-convergence, a single hot pixel/IR reflection producing
    # a sharply-stepped LUT around one value — degrades detection silently
    # for the rest of the run (see process_frame's raw_range check, which
    # logs a WARNING for this instead of the identity-fallback guard in
    # _build_luminosity_lut, which is unreachable at any clahe_clip_limit
    # this field allows).
    #
    # Off by default: changes detection sensitivity, so enabling it may
    # need threshold/motion_threshold_percent re-tuning.
    equalize_luminosity: bool = Field(
        default=False,
        description="Normalize brightness via a LUT calibrated once from the first frame and frozen thereafter",
    )
    clahe_clip_limit: float = Field(
        default=2.0,
        ge=0.1,
        le=40.0,
        description="Bounds how steeply the frozen luminosity LUT stretches brightness (only used when "
        "equalize_luminosity is True) — higher amplifies sensor noise more on every frame",
    )

    @field_validator("color_saturation_above")
    @classmethod
    def color_above_ir(cls, v: float, info: ValidationInfo) -> float:
        """The hysteresis band must not be inverted."""
        ir = info.data.get("ir_saturation_below", 0.5)
        if v < ir:
            raise ValueError(f"color_saturation_above ({v}) must be >= ir_saturation_below ({ir})")
        return v

    @field_validator("blur_size")
    @classmethod
    def blur_size_must_be_odd(cls, v: int) -> int:
        """Ensure blur_size is odd for Gaussian blur."""
        if v % 2 == 0:
            raise ValueError(f"blur_size must be odd, got {v}")
        return v


class NotifierType(str, enum.Enum):
    """Push notification backend."""

    NTFY = "ntfy"
    WEBHOOK = "webhook"
    NONE = "none"


class WatchdogConfig(StrictModel):
    """Stream watchdog — alerts when viewers drop to zero or the video freezes."""

    enabled: bool = Field(default=False)
    go2rtc_api_url: str = Field(default="http://go2rtc:1984")
    go2rtc_username: str = Field(default="")
    go2rtc_password: str = Field(default="")
    stream_name: str = Field(default="babycam")
    poll_interval_s: float = Field(default=10.0, ge=1.0, le=300.0)
    notifier: NotifierType = Field(default=NotifierType.NONE)
    ntfy_url: str = Field(default="")
    webhook_url: str = Field(default="")
    alert_message: str = Field(default="bbwatch: viewer disconnected from stream")
    # Video counts as frozen when the stream's video byte counter has not
    # advanced for this long while viewers are connected.
    video_stall_s: float = Field(default=20.0, ge=5.0, le=600.0)
    video_stall_message: str = Field(
        default="bbwatch: live video is FROZEN - restart go2rtc (make restart)"
    )
    video_recovered_message: str = Field(default="bbwatch: live video is flowing again")


class StreamHealthConfig(StrictModel):
    """Live-view health: daily go2rtc restart and frozen-picture check.

    Talks to go2rtc through the API configured in `watchdog`
    (go2rtc_api_url / credentials). See bbwatch/stream_health.py.
    """

    enabled: bool = Field(default=True)

    # Restart go2rtc once a day at this local time (HH:MM), whatever is
    # happening — a short (~15 s) gap in the live view, before bedtime.
    daily_restart_enabled: bool = Field(default=True)
    daily_restart_time: str = Field(default="18:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")

    # Frozen-picture check: go2rtc stamps a clock on the camera picture
    # (deploy/go2rtc-host.yaml); it stops when the picture freezes. Every
    # interval, grab the clock region of the watched stream (live_url,
    # default alerts.stream_url = babycam) and correlate it with the
    # previous grab. Needs alerts.overlay_clock: false (else the overlay's
    # own clock, which never stops, covers the camera clock).
    picture_check_enabled: bool = Field(default=True)
    picture_check_interval_s: float = Field(default=20.0, ge=5.0, le=600.0)
    live_url: str = Field(default="")
    # x, y, width, height of the camera clock in stream pixels; must match
    # the drawtext position/size in deploy/go2rtc-host.yaml.
    clock_region: tuple[int, int, int, int] = Field(default=(0, 0, 300, 46))
    # Correlation of the clock region with the previous grab. Measured on
    # day and night IR backgrounds: ticking clock (20 s apart) 0.90-0.93,
    # stopped clock 0.9996+, no clock at all over a still room 0.98-0.99.
    alive_threshold: float = Field(default=0.98, ge=-1.0, le=1.0)
    still_threshold: float = Field(default=0.995, ge=-1.0, le=1.0)
    # Skip regions this flat (grey-level std), e.g. a black frame during a
    # restart. The clock region measured 52-60.
    min_contrast: float = Field(default=10.0, ge=0.0, le=128.0)
    frozen_after_checks: int = Field(default=3, ge=1, le=100)
    grab_timeout_s: float = Field(default=15.0, ge=1.0, le=120.0)

    # Restart go2rtc when the picture is frozen. Rate-limited; checks pause
    # for restart_grace_s after any restart while the streams come back.
    auto_restart: bool = Field(default=True)
    min_restart_interval_s: float = Field(default=900.0, ge=60.0, le=86400.0)
    restart_grace_s: float = Field(default=60.0, ge=0.0, le=600.0)
    frozen_message: str = Field(default="bbwatch: live picture FROZEN - restarting go2rtc")
    recovered_message: str = Field(default="bbwatch: live picture is moving again")

    @field_validator("clock_region")
    @classmethod
    def clock_region_has_size(cls, v: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
        """x, y >= 0 and a non-empty width/height."""
        x, y, w, h = v
        if x < 0 or y < 0 or w < 8 or h < 8:
            raise ValueError(f"clock_region {v}: need x, y >= 0 and width, height >= 8")
        return v

    @field_validator("still_threshold")
    @classmethod
    def still_above_alive(cls, v: float, info: ValidationInfo) -> float:
        """A stopped clock must correlate higher than a ticking one."""
        alive = info.data.get("alive_threshold", 0.98)
        if v <= alive:
            raise ValueError(f"still_threshold ({v}) must be greater than alive_threshold ({alive})")
        return v


class ActivityConfig(StrictModel):
    """Activity recorder: sound, motion, alert state and camera mode, all day.

    One row every interval_s to data_dir/<directory>/YYYY-MM-DD.csv (gzipped
    once the day is over, deleted after keep_days) and a per-minute summary
    to <directory>/minutes/YYYY-MM.csv, kept forever. Buffered in memory and
    appended every flush_interval_s (SD-card wear). See
    bbwatch/activity_recorder.py.
    """

    enabled: bool = Field(default=True)
    directory: Path = Field(default=Path("activity"))
    interval_s: float = Field(default=0.5, ge=0.1, le=60.0)
    flush_interval_s: float = Field(default=30.0, ge=1.0, le=600.0)
    keep_days: int = Field(default=60, ge=1, le=3650)


class BBWatchConfig(BaseSettings):
    """Main configuration for bbwatch."""

    model_config = SettingsConfigDict(
        env_prefix="BBWATCH_",
        env_nested_delimiter="__",
    )

    # Sub-configurations
    audio: AudioConfig = Field(default_factory=AudioConfig)
    detection: DetectionConfig = Field(default_factory=DetectionConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    alerts: AlertConfig = Field(default_factory=AlertConfig)
    motion: MotionConfig = Field(default_factory=MotionConfig)
    host: HostConfig = Field(default_factory=HostConfig)
    watchdog: WatchdogConfig = Field(default_factory=WatchdogConfig)
    stream_health: StreamHealthConfig = Field(default_factory=StreamHealthConfig)
    activity: ActivityConfig = Field(default_factory=ActivityConfig)

    # Runtime options
    log_level: str = Field(default="INFO")
    fake_hardware: bool = Field(default=False)
    data_dir: Path = Field(default=Path.home() / "bbwatch_data")
    latency_report_interval_s: float = Field(
        default=10.0, ge=1.0, description="Seconds between aggregated pipeline latency log summaries"
    )

    @classmethod
    def from_yaml(cls, path: Path) -> "BBWatchConfig":
        """Load configuration from YAML file.

        Args:
            path: Path to YAML configuration file.

        Returns:
            Loaded configuration object.

        Raises:
            FileNotFoundError: If config file doesn't exist.
            ValueError: If config file is invalid.
        """
        if not path.exists():
            LOGGER.warning(f"Config file not found: {path}, using defaults")
            return cls()

        try:
            with open(path) as f:
                data = yaml.safe_load(f) or {}

            # Prune keys from YAML that are overridden by environment variables
            # Pydantic BaseSettings prioritizes init args (YAML) over Env vars.
            # By removing them from init args, we force fallback to Env vars.
            import os

            def _prune(d: dict, prefix: str) -> None:
                keys_to_remove = []
                for k, v in d.items():
                    env_key = f"{prefix}{k.upper()}"
                    if isinstance(v, dict):
                        _prune(v, f"{env_key}__")
                        if not v:  # Empty dict after pruning
                            keys_to_remove.append(k)
                    else:
                        if env_key in os.environ:
                            LOGGER.debug(f"Environment override detected for {env_key}")
                            keys_to_remove.append(k)

                for k in keys_to_remove:
                    del d[k]

            _prune(data, "BBWATCH_")

            LOGGER.info(f"Loaded configuration from {path}")
            return cls(**data)

        except yaml.YAMLError as e:
            raise ValueError(f"Invalid YAML in config file: {e}") from e

    def resolve_paths(self, base_dir: Path | None = None) -> "BBWatchConfig":
        """Resolve relative paths to absolute paths.

        Args:
            base_dir: Base directory for relative paths. Defaults to data_dir.

        Returns:
            New config with resolved paths.
        """
        base = base_dir or self.data_dir
        base = base.expanduser().resolve()

        # Create a copy with resolved paths
        return self.model_copy(
            update={
                "data_dir": base,
                "storage": self.storage.model_copy(
                    update={
                        "wav_dir": base / self.storage.wav_dir
                        if not self.storage.wav_dir.is_absolute()
                        else self.storage.wav_dir,
                    }
                ),
                "alerts": self.alerts.model_copy(
                    update={
                        "status_file": base / self.alerts.status_file
                        if not self.alerts.status_file.is_absolute()
                        else self.alerts.status_file,
                        "overlay_dir": base / self.alerts.overlay_dir
                        if not self.alerts.overlay_dir.is_absolute()
                        else self.alerts.overlay_dir,
                        "clips_dir": base / self.alerts.clips_dir
                        if not self.alerts.clips_dir.is_absolute()
                        else self.alerts.clips_dir,
                        "screenshots_dir": base / self.alerts.screenshots_dir
                        if not self.alerts.screenshots_dir.is_absolute()
                        else self.alerts.screenshots_dir,
                        "outbox_dir": base / self.alerts.outbox_dir
                        if not self.alerts.outbox_dir.is_absolute()
                        else self.alerts.outbox_dir,
                    }
                ),
                "activity": self.activity.model_copy(
                    update={
                        "directory": base / self.activity.directory
                        if not self.activity.directory.is_absolute()
                        else self.activity.directory,
                    }
                ),
            }
        )

    def ensure_directories(self) -> None:
        """Create all required directories."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.storage.wav_dir.mkdir(parents=True, exist_ok=True)
        self.alerts.overlay_dir.mkdir(parents=True, exist_ok=True)
        LOGGER.debug(f"Ensured directories exist under {self.data_dir}")


def get_default_config_path() -> Path:
    """Get the default configuration file path."""
    # Check in order: current dir, home dir, /etc
    candidates = [
        Path.cwd() / "config.yaml",
        Path.home() / ".config" / "bbwatch" / "config.yaml",
        Path("/etc/bbwatch/config.yaml"),
    ]

    for path in candidates:
        if path.exists():
            return path

    # Return first candidate as default (will use defaults if not found)
    return candidates[0]
