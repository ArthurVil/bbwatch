"""Unit tests for bbwatch.activity_recorder (step methods called directly, no thread)."""

import csv
import datetime as dt
import gzip
import logging
from pathlib import Path

import pytest

from bbwatch.activity_recorder import MAX_BUFFERED, ActivityRecorder
from bbwatch.config import ActivityConfig


def local_ts(*args: int) -> float:
    return dt.datetime(*args).timestamp()


@pytest.fixture
def rec(tmp_path: Path) -> ActivityRecorder:
    r = ActivityRecorder(ActivityConfig(directory=tmp_path / "activity"))
    (tmp_path / "activity" / "minutes").mkdir(parents=True)
    return r


def read(path: Path) -> list[dict[str, str]]:
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", newline="") as f:  # type: ignore[operator]
        return list(csv.DictReader(f))


class TestSamples:
    def test_average_peak_and_most_significant_state(self, rec: ActivityRecorder) -> None:
        rec.observe(0.1, 2.0, "idle", None, "ir")
        rec.observe(0.3, 0.0, "triggered", "audio", "ir")
        rec.observe(0.2, 1.0, "cooldown", "motion", "ir")
        s = rec.close_sample(local_ts(2026, 12, 22, 23, 0, 0))
        assert s.sound_avg == pytest.approx(0.2) and s.sound_peak == pytest.approx(0.3)
        assert s.motion_avg == pytest.approx(1.0) and s.motion_peak == pytest.approx(2.0)
        assert (s.alert, s.source, s.camera) == ("triggered", "both", "ir")

    def test_interval_without_observation_is_a_visible_gap(self, rec: ActivityRecorder) -> None:
        s = rec.close_sample(local_ts(2026, 12, 22, 23, 0, 0))
        assert s.sound_avg is None and s.row()[1] == ""

    def test_rows_written_to_the_local_day_file(self, rec: ActivityRecorder, tmp_path: Path) -> None:
        rec.observe(0.01599, 0.25, "idle", None, "ir")
        rec.close_sample(local_ts(2026, 12, 22, 23, 59, 59))
        rec.observe(0.5, 3.0, "triggered", "audio", "ir")
        rec.close_sample(local_ts(2026, 12, 23, 0, 0, 0))
        rec.flush()
        d = tmp_path / "activity"
        day1, day2 = read(d / "2026-12-22.csv"), read(d / "2026-12-23.csv")
        assert day1[0]["sound_avg"] == "0.01599" and day1[0]["camera"] == "ir"
        assert day2[0]["alert"] == "triggered" and day2[0]["source"] == "audio"

    def test_appends_across_flushes_with_one_header(self, rec: ActivityRecorder, tmp_path: Path) -> None:
        for i in range(3):
            rec.observe(0.1, 0.0, "idle", None, "color")
            rec.close_sample(local_ts(2026, 12, 22, 10, 0, i))
            rec.flush()
        assert len(read(tmp_path / "activity" / "2026-12-22.csv")) == 3


class TestMinutes:
    def test_minute_summary_written_when_the_minute_ends(self, rec: ActivityRecorder, tmp_path: Path) -> None:
        t0 = local_ts(2026, 12, 22, 4, 54, 0)
        for i in range(120):  # one minute at 0.5 s
            hot = i >= 100
            rec.observe(0.4 if hot else 0.01, 0.0, "triggered" if hot else "idle", "audio" if hot else None, "ir")
            rec.close_sample(t0 + i * 0.5)
        rec.observe(0.01, 0.0, "idle", None, "ir")
        rec.close_sample(t0 + 60.0)  # next minute starts: previous one is complete
        rec.flush()
        rows = read(tmp_path / "activity" / "minutes" / "2026-12.csv")
        assert len(rows) == 1
        r = rows[0]
        assert r["minute"] == "2026-12-22 04:54" and r["samples"] == "120"
        assert float(r["alert_s"]) == 10.0 and float(r["ir_s"]) == 60.0
        assert float(r["sound_peak"]) == pytest.approx(0.4)


class TestFailures:
    def test_write_failure_keeps_samples_logs_and_recovers(
        self, rec: ActivityRecorder, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        d = tmp_path / "activity"
        blocker = d / "2026-12-22.csv"
        blocker.mkdir()  # a directory where the file should be: open() fails
        rec.observe(0.1, 0.0, "idle", None, "ir")
        rec.close_sample(local_ts(2026, 12, 22, 3, 0, 0))
        with caplog.at_level(logging.ERROR):
            rec.flush()
            rec.flush()
        assert not rec.is_healthy()
        assert sum("cannot write" in r.getMessage() for r in caplog.records) == 1  # rate-limited
        blocker.rmdir()
        rec.flush()
        assert rec.is_healthy() and len(read(blocker)) == 1

    def test_buffer_is_bounded_while_the_disk_fails(self, rec: ActivityRecorder) -> None:
        for i in range(MAX_BUFFERED + 50):
            rec.close_sample(local_ts(2026, 12, 22, 0, 0, 0) + i * 0.5)
        assert len(rec._pending) == MAX_BUFFERED


class TestHousekeeping:
    def test_gzip_finished_days_and_delete_old_ones(self, tmp_path: Path) -> None:
        d = tmp_path / "activity"
        d.mkdir()
        r = ActivityRecorder(ActivityConfig(directory=d, keep_days=60))
        for name in ["2026-10-01.csv.gz", "2026-10-30.csv", "2026-12-21.csv", "2026-12-22.csv", "notes.txt"]:
            (d / name).write_text("ts\n1\n")
        r.housekeeping(dt.date(2026, 12, 22))
        names = sorted(p.name for p in d.iterdir())
        assert names == ["2026-10-30.csv.gz", "2026-12-21.csv.gz", "2026-12-22.csv", "notes.txt"]
        assert gzip.open(d / "2026-12-21.csv.gz", "rt").read() == "ts\n1\n"

    def test_step_flushes_and_housekeeps_when_due(self, rec: ActivityRecorder, tmp_path: Path) -> None:
        t = local_ts(2026, 12, 22, 12, 0, 0)
        rec.observe(0.1, 0.0, "idle", None, "color")
        nf = rec.step(t, next_flush=t + 30)
        assert not (tmp_path / "activity" / "2026-12-22.csv").exists()
        nf = rec.step(t + 30, nf)
        assert (tmp_path / "activity" / "2026-12-22.csv").exists() and nf == t + 60


def test_thread_start_stop_writes_on_stop(tmp_path: Path) -> None:
    r = ActivityRecorder(ActivityConfig(directory=tmp_path / "a", interval_s=0.1, flush_interval_s=600))
    r.start()
    try:
        assert r.is_alive()
        r.observe(0.2, 1.0, "idle", None, "ir")
    finally:
        r.stop()
    assert not r.is_alive()
    assert any((tmp_path / "a").glob("*.csv"))


def test_config_paths_resolve_under_data_dir(tmp_path: Path) -> None:
    from bbwatch.config import BBWatchConfig

    cfg = BBWatchConfig(data_dir=tmp_path).resolve_paths()
    assert cfg.activity.directory == tmp_path.resolve() / "activity"
