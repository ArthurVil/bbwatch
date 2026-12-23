"""Monitoring modes: docker/mode-<name>.env, picked by BBWATCH_MODE in docker/.env.

Baby mode (default) must override nothing; home mode switches the shipped
config.yaml to screenshots + clips uploaded on every alert.
"""

from pathlib import Path

import pytest

from bbwatch.config import AlertDestination, BBWatchConfig

ROOT = Path(__file__).parents[2]


def mode_env(name: str) -> dict[str, str]:
    lines = [ln.strip() for ln in (ROOT / "docker" / f"mode-{name}.env").read_text().splitlines()]
    return dict(ln.split("=", 1) for ln in lines if ln and not ln.startswith("#"))


def test_baby_mode_overrides_nothing() -> None:
    assert mode_env("baby") == {}


def test_shipped_config_stays_overlay_only() -> None:
    actions = BBWatchConfig.from_yaml(ROOT / "config.yaml").alerts.actions
    assert (actions.screenshot, actions.screenshot_interval_s, actions.clip) == (False, 0.0, False)
    assert actions.destination == AlertDestination.LOCAL


def test_home_mode_turns_on_screenshots_and_clips_to_drive(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in mode_env("home").items():
        monkeypatch.setenv(key, value)
    alerts = BBWatchConfig.from_yaml(ROOT / "config.yaml").alerts
    assert alerts.actions.screenshot is True
    assert alerts.actions.screenshot_interval_s == 2.0
    assert alerts.actions.clip is True
    assert alerts.actions.destination == AlertDestination.BOTH
    assert alerts.record_max_s == 30
    # everything else still comes from config.yaml
    assert alerts.overlay_clock is False
    assert alerts.motion_triggers_alert is True


def test_compose_picks_the_mode_file_with_baby_as_default() -> None:
    compose = (ROOT / "docker" / "docker-compose.yml").read_text()
    assert "- mode-${BBWATCH_MODE:-baby}.env" in compose


def test_screenshots_come_from_the_plain_camera_without_overlay() -> None:
    compose = (ROOT / "docker" / "docker-compose.yml").read_text()
    assert "BBWATCH_ALERTS__SNAPSHOT_URL=http://${RPI_HOST:-127.0.0.1}:1984/api/frame.jpeg?src=raw_video" in compose
    assert "BBWATCH_ALERTS__SCREENSHOT_STREAM_URL=rtsp://${RPI_HOST:-127.0.0.1}:8554/raw_video" in compose
    assert "BBWATCH_ALERTS__SCREENSHOT_TIMESTAMP=true" in compose  # raw_video has no camera clock
    # clips keep the composited stream: it carries the mic audio
    assert "BBWATCH_ALERTS__STREAM_URL=rtsp://${RPI_HOST:-127.0.0.1}:8554/babycam" in compose
