"""Tests for deploy/bbwatch-upload.sh with a fake rclone on PATH.

The fake moves every non-hidden file of SRC into FAKE_REMOTE/<kind>, like
``rclone move --exclude '.*'``, or fails when FAKE_RCLONE_FAIL is set.
"""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "deploy" / "bbwatch-upload.sh"

FAKE_RCLONE = f"""#!{sys.executable}
import os, shutil, sys
from pathlib import Path
if os.environ.get("FAKE_RCLONE_FAIL"):
    sys.exit(1)
src, dst = Path(sys.argv[2]), Path(os.environ["FAKE_REMOTE"]) / sys.argv[3].rsplit("/", 1)[-1]
with open(os.environ["FAKE_RCLONE_LOG"], "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
for f in sorted(src.rglob("*")):
    if f.is_file() and not any(part.startswith(".") for part in f.relative_to(src).parts):
        target = dst / f.relative_to(src)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(f, target)
"""


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    rclone = bin_dir / "rclone"
    rclone.write_text(FAKE_RCLONE)
    rclone.chmod(0o755)
    return {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "BBWATCH_DATA_DIR": str(tmp_path / "data"),
        "BBWATCH_UPLOAD_REMOTE": "gdrive:bbwatch",
        "BBWATCH_UPLOAD_POLL_S": "0.1",
        "FAKE_REMOTE": str(tmp_path / "remote"),
        "FAKE_RCLONE_LOG": str(tmp_path / "rclone.log"),
    }


def put(data: Path, kind: str, name: str) -> Path:
    path = data / "outbox" / kind / "2026-12-24" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    return path


def test_watch_stops_all_its_loops_on_sigterm(tmp_path: Path, env: dict[str, str]) -> None:
    proc = subprocess.Popen(["bash", str(SCRIPT), "--watch"], env=env, start_new_session=True)
    time.sleep(0.3)
    proc.terminate()
    proc.wait(timeout=5)
    leftovers = subprocess.run(["pgrep", "-g", str(proc.pid)], capture_output=True, text=True).stdout
    assert leftovers == ""


def wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_one_pass_moves_both_kinds_and_skips_hidden_files(tmp_path: Path, env: dict[str, str]) -> None:
    data = tmp_path / "data"
    put(data, "screenshots", "101500.jpg")
    put(data, "clips", "101500.mp4")
    hidden = put(data, "screenshots", ".101502.jpg")  # still being written

    result = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=30)

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "remote" / "screenshots" / "2026-12-24" / "101500.jpg").exists()
    assert (tmp_path / "remote" / "clips" / "2026-12-24" / "101500.mp4").exists()
    assert hidden.exists()
    assert "--min-age 10s" in (tmp_path / "rclone.log").read_text()


def test_one_pass_reports_a_failed_upload(tmp_path: Path, env: dict[str, str]) -> None:
    put(tmp_path / "data", "screenshots", "101500.jpg")
    result = subprocess.run(
        ["bash", str(SCRIPT)], env={**env, "FAKE_RCLONE_FAIL": "1"}, capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 1
    assert "ERROR: upload of screenshots" in result.stderr
    assert "screenshots: 1 file(s) waiting locally" in result.stdout


@pytest.mark.slow
def test_watch_uploads_new_files_within_a_second(tmp_path: Path, env: dict[str, str]) -> None:
    data = tmp_path / "data"
    proc = subprocess.Popen(
        ["bash", str(SCRIPT), "--watch"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,  # like systemd: own process group, so "kill 0" stays inside
    )
    try:
        time.sleep(0.3)
        put(data, "screenshots", "101500.jpg")
        start = time.monotonic()
        landed = tmp_path / "remote" / "screenshots" / "2026-12-24" / "101500.jpg"
        assert wait_for(landed.exists)
        assert time.monotonic() - start < 1.5

        put(data, "clips", "101500.mp4")
        put(data, "screenshots", "101502.jpg")
        assert wait_for(lambda: (tmp_path / "remote" / "clips" / "2026-12-24" / "101500.mp4").exists())
        assert wait_for(lambda: (tmp_path / "remote" / "screenshots" / "2026-12-24" / "101502.jpg").exists())
        assert proc.poll() is None  # keeps running
        assert "--min-age 0s" in (tmp_path / "rclone.log").read_text()
    finally:
        proc.terminate()
        proc.wait(timeout=5)


@pytest.mark.slow
def test_watch_keeps_files_and_retries_while_uploads_fail(tmp_path: Path, env: dict[str, str]) -> None:
    shot = put(tmp_path / "data", "screenshots", "101500.jpg")
    proc = subprocess.Popen(
        ["bash", str(SCRIPT), "--watch"],
        env={**env, "FAKE_RCLONE_FAIL": "1"},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        time.sleep(1.0)
        assert shot.exists()
        assert proc.poll() is None
    finally:
        proc.terminate()
        _, err = proc.communicate(timeout=5)
    assert "ERROR: upload of screenshots" in err
    assert "screenshots: 1 file(s) waiting, retry in 5 s" in err
