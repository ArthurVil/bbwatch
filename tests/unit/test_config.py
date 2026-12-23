"""Unit tests for configuration management."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from bbwatch.config import (
    AlertActionsConfig,
    AlertConfig,
    AudioConfig,
    BBWatchConfig,
    DetectionConfig,
    MotionConfig,
    StorageConfig,
    StreamHealthConfig,
)


class TestAudioConfig:
    """Tests for AudioConfig validation."""

    def test_default_values(self):
        """Default values should be valid."""
        config = AudioConfig()
        assert config.segment_duration_s == 3.0
        assert config.overlap_s == 1.0
        assert config.sample_rate == 16000
        assert config.channels == 1

    def test_overlap_validation(self):
        """Overlap must be less than segment duration."""
        with pytest.raises(ValueError):
            AudioConfig(segment_duration_s=3.0, overlap_s=3.0)

        with pytest.raises(ValueError):
            AudioConfig(segment_duration_s=3.0, overlap_s=4.0)

    def test_range_validation(self):
        """Values must be within valid ranges."""
        with pytest.raises(ValueError):
            AudioConfig(segment_duration_s=0.05)  # Too short

        with pytest.raises(ValueError):
            AudioConfig(sample_rate=1000)  # Too low


class TestDetectionConfig:
    """Tests for DetectionConfig validation."""

    def test_default_values(self):
        """Default values should be valid."""
        config = DetectionConfig()
        assert config.bandpass_low_hz == 250.0
        assert config.bandpass_high_hz == 800.0
        assert config.rms_threshold == 0.02

    def test_frequency_order(self):
        """High frequency must be greater than low."""
        with pytest.raises(ValueError):
            DetectionConfig(bandpass_low_hz=800.0, bandpass_high_hz=250.0)

    def test_threshold_range(self):
        """Thresholds must be within valid ranges."""
        with pytest.raises(ValueError):
            DetectionConfig(rms_threshold=2.0)  # > 1.0

        with pytest.raises(ValueError):
            DetectionConfig(min_active_ratio=-0.5)  # < 0.0


class TestStorageConfig:
    """Tests for StorageConfig."""

    def test_default_values(self):
        """Default values should be valid."""
        config = StorageConfig()
        assert config.max_size_mb == 1024.0
        assert config.delete_empty_segments is True

    def test_path_default(self):
        """Default path should be relative."""
        config = StorageConfig()
        assert not config.wav_dir.is_absolute()


class TestMotionConfig:
    """Tests for MotionConfig."""

    def test_equalize_luminosity_defaults_false(self):
        """Off by default — changes detection sensitivity, so it's opt-in."""
        assert MotionConfig().equalize_luminosity is False

    def test_clahe_clip_limit_default_matches_opencv_convention(self):
        """2.0 is OpenCV's typical CLAHE default; also the value measured to
        avoid amplifying noise on a synthetic dim/noisy scene (see
        bbwatch/motion.py)."""
        assert MotionConfig().clahe_clip_limit == 2.0


class TestBBWatchConfig:
    """Tests for main BBWatchConfig."""

    def test_default_config(self, monkeypatch):
        """Default config should be valid."""
        monkeypatch.delenv("BBWATCH_LOG_LEVEL", raising=False)
        monkeypatch.delenv("BBWATCH_FAKE_HARDWARE", raising=False)
        config = BBWatchConfig()
        assert config.log_level == "INFO"
        assert config.fake_hardware is False

    def test_from_yaml_missing_file(self, tmp_path, monkeypatch):
        """Missing file should return defaults."""
        monkeypatch.delenv("BBWATCH_LOG_LEVEL", raising=False)
        config = BBWatchConfig.from_yaml(tmp_path / "missing.yaml")
        assert config.log_level == "INFO"

    def test_from_yaml_valid_file(self, tmp_path):
        """Valid YAML should be loaded."""
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            """
log_level: DEBUG
detection:
  rms_threshold: 0.05
"""
        )
        config = BBWatchConfig.from_yaml(config_file)
        assert config.log_level == "DEBUG"
        assert config.detection.rms_threshold == 0.05

    def test_from_yaml_unknown_key_rejected(self, tmp_path):
        """An unknown key in a config section must fail loudly, not be ignored.

        Regression: config.yaml shipped `alert_cooldown_s` (real field:
        `cooldown_s`); Pydantic silently dropped it and the operator's value
        never applied.
        """
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            """
alerts:
  alert_cooldown_s: 1.0
"""
        )
        with pytest.raises(ValidationError):
            BBWatchConfig.from_yaml(config_file)

    def test_from_yaml_cooldown_applies(self, tmp_path):
        """The correctly-named cooldown_s key must reach AlertConfig."""
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            """
alerts:
  cooldown_s: 1.0
"""
        )
        config = BBWatchConfig.from_yaml(config_file)
        assert config.alerts.cooldown_s == 1.0

    def test_overlay_drop_stale_frames_defaults_true(self):
        """Default overlay frame policy is drop-stale (bounded latency)."""
        assert BBWatchConfig().alerts.overlay_drop_stale_frames is True

    def test_overlay_drop_stale_frames_from_yaml(self, tmp_path):
        """The no-loss opt-out must reach AlertConfig via YAML."""
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            """
alerts:
  overlay_drop_stale_frames: false
"""
        )
        config = BBWatchConfig.from_yaml(config_file)
        assert config.alerts.overlay_drop_stale_frames is False

    def test_shipped_config_yaml_is_valid(self):
        """The config.yaml shipped in the repo must load without errors."""
        repo_config = Path(__file__).parents[2] / "config.yaml"
        config = BBWatchConfig.from_yaml(repo_config)
        assert config.alerts.cooldown_s == 1.0
        assert config.alerts.overlay_drop_stale_frames is True
        assert config.motion.equalize_luminosity is False
        assert config.motion.clahe_clip_limit == 2.0

    def test_from_yaml_invalid_yaml(self, tmp_path):
        """Invalid YAML should raise ValueError."""
        config_file = tmp_path / "bad.yaml"
        config_file.write_text("{ invalid: yaml: [")

        with pytest.raises(ValueError):
            BBWatchConfig.from_yaml(config_file)

    def test_resolve_paths(self, tmp_path):
        """Paths should be resolved relative to data_dir."""
        config = BBWatchConfig(data_dir=tmp_path)
        resolved = config.resolve_paths()

        assert resolved.storage.wav_dir.is_absolute()
        assert str(tmp_path) in str(resolved.storage.wav_dir)

    def test_resolve_paths_status_file_matches_healthcheck_expectation(self, tmp_path):
        """Regression: status_file must resolve under data_dir.

        docker/Dockerfile.rpi's HEALTHCHECK reads status.json from
        BBWATCH_DATA_DIR joined with the default status_file name, and
        previously drifted out of sync with this resolution (checked
        /app/status.json instead of /app/data/status.json). Nothing in the
        Python test suite pinned the invariant the healthcheck relies on, so
        the drift was only caught by live debugging on hardware. This asserts
        the exact join the Dockerfile depends on.
        """
        config = BBWatchConfig(data_dir=Path("/app/data"))
        resolved = config.resolve_paths()

        assert resolved.alerts.status_file == Path("/app/data/status.json")

    def test_resolve_paths_resolves_all_alert_subpaths(self, tmp_path):
        """Every relative AlertConfig path should be anchored under data_dir."""
        config = BBWatchConfig(data_dir=tmp_path)
        resolved = config.resolve_paths()

        assert resolved.alerts.status_file == tmp_path / "status.json"
        assert resolved.alerts.overlay_dir == tmp_path / "overlays"
        assert resolved.alerts.clips_dir == tmp_path / "clips"
        assert resolved.alerts.screenshots_dir == tmp_path / "screenshots"
        assert resolved.alerts.outbox_dir == tmp_path / "outbox"

    def test_resolve_paths_leaves_absolute_paths_untouched(self, tmp_path):
        """An already-absolute path must not be re-anchored under data_dir."""
        explicit_status = tmp_path / "elsewhere" / "status.json"
        config = BBWatchConfig(data_dir=tmp_path / "data")
        config.alerts.status_file = explicit_status

        resolved = config.resolve_paths()

        assert resolved.alerts.status_file == explicit_status

    def test_ensure_directories(self, tmp_path):
        """ensure_directories should create required dirs."""
        config = BBWatchConfig(data_dir=tmp_path / "new_dir")
        config = config.resolve_paths()
        config.ensure_directories()

        assert config.data_dir.exists()
        assert config.storage.wav_dir.exists()
        assert config.alerts.overlay_dir.exists()

    def test_env_override(self, tmp_path, monkeypatch):
        """Environment variables should override config."""
        monkeypatch.setenv("BBWATCH_LOG_LEVEL", "ERROR")
        monkeypatch.setenv("BBWATCH_FAKE_HARDWARE", "true")

        config = BBWatchConfig()
        assert config.log_level == "ERROR"
        assert config.fake_hardware is True


class TestStreamHealthConfig:
    def test_defaults_are_on(self):
        c = StreamHealthConfig()
        assert c.enabled and c.daily_restart_enabled and c.picture_check_enabled and c.auto_restart
        assert c.daily_restart_time == "18:00"

    @pytest.mark.parametrize("value", ["18:00", "00:00", "23:59", "07:05"])
    def test_valid_restart_times(self, value):
        assert StreamHealthConfig(daily_restart_time=value).daily_restart_time == value

    @pytest.mark.parametrize("value", ["24:00", "18:60", "6pm", "8:00", "18:00:00", ""])
    def test_invalid_restart_times_rejected(self, value):
        with pytest.raises(ValidationError):
            StreamHealthConfig(daily_restart_time=value)

    def test_unknown_key_rejected(self):
        with pytest.raises(ValidationError):
            StreamHealthConfig(restart_at="18:00")

    def test_can_be_disabled_from_yaml(self, tmp_path):
        p = tmp_path / "c.yaml"
        p.write_text("stream_health:\n  enabled: false\n  daily_restart_time: '17:30'\n")
        c = BBWatchConfig.from_yaml(p)
        assert c.stream_health.enabled is False
        assert c.stream_health.daily_restart_time == "17:30"


def test_overlay_clock_defaults_on_and_shipped_config_uses_the_camera_clock():
    assert AlertConfig().overlay_clock is True
    shipped = BBWatchConfig.from_yaml(Path(__file__).parents[2] / "config.yaml")
    assert shipped.alerts.overlay_clock is False


class TestStreamHealthClockConfig:
    def test_clock_region_from_yaml(self, tmp_path):
        p = tmp_path / "c.yaml"
        p.write_text("stream_health:\n  clock_region: [5, 6, 320, 50]\n")
        assert BBWatchConfig.from_yaml(p).stream_health.clock_region == (5, 6, 320, 50)

    @pytest.mark.parametrize("region", [(-1, 0, 300, 46), (0, 0, 4, 46), (0, 0, 300, 0)])
    def test_bad_clock_region_rejected(self, region):
        with pytest.raises(ValidationError):
            StreamHealthConfig(clock_region=region)

    def test_still_threshold_must_be_above_alive_threshold(self):
        with pytest.raises(ValidationError):
            StreamHealthConfig(alive_threshold=0.99, still_threshold=0.98)


def test_shipped_config_records_activity():
    cfg = BBWatchConfig.from_yaml(Path(__file__).parents[2] / "config.yaml")
    assert cfg.activity.enabled is True and cfg.activity.interval_s == 0.5



class TestScreenshotSettings:
    @pytest.mark.parametrize("interval", [0.5, -1, 4000])
    def test_bad_screenshot_interval_rejected(self, interval: float) -> None:
        with pytest.raises(ValidationError):
            AlertActionsConfig(screenshot_interval_s=interval)

    def test_screenshot_interval_defaults_off(self) -> None:
        assert AlertActionsConfig().screenshot_interval_s == 0.0
        assert AlertActionsConfig(screenshot_interval_s=2).screenshot_interval_s == 2.0

    def test_snapshot_url_must_be_http(self) -> None:
        assert AlertConfig().snapshot_url == ""
        with pytest.raises(ValidationError):
            AlertConfig(snapshot_url="rtsp://x/frame.jpeg")
        assert AlertConfig(snapshot_url="http://h:1984/api/frame.jpeg?src=babycam").snapshot_url
