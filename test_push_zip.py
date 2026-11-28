"""Tests for scripts/push_zip.ps1: ZIP selection, argument checks and the dry run.
The scp/ssh part is not exercised here (it needs a real server)."""
import os
import shutil
import subprocess
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "scripts", "push_zip.ps1")
POWERSHELL = shutil.which("powershell") or shutil.which("pwsh")
pytestmark = pytest.mark.skipif(POWERSHELL is None, reason="needs PowerShell")


def run(source_dir, target="user@example.invalid", extra=(), env_target=None):
    env = {k: v for k, v in os.environ.items() if k != "MARQUEE_VPS"}
    if env_target is not None:
        env["MARQUEE_VPS"] = env_target
    args = [POWERSHELL, "-NoProfile", "-File", SCRIPT, "-SourceDir", str(source_dir)]
    if target is not None:
        args += ["-Target", target]
    return subprocess.run(args + list(extra), capture_output=True, text=True, env=env)


def make_zip(folder, name, age_days):
    path = folder / name
    path.write_bytes(b"PK\x05\x06" + b"\0" * 18)
    t = time.time() - age_days * 86400
    os.utime(path, (t, t))
    return path


def test_dry_run_picks_newest_zip_by_modified_time(tmp_path):
    make_zip(tmp_path, "letterboxd-someone-2026-05-25-02-55-utc.zip", age_days=190)
    make_zip(tmp_path, "letterboxd-someone-2026-11-28-19-11-utc.zip", age_days=1)
    make_zip(tmp_path, "unrelated.zip", age_days=0)  # not a Letterboxd export
    proc = run(tmp_path, extra=["-DryRun"])
    assert proc.returncode == 0, proc.stderr
    assert "letterboxd-someone-2026-11-28-19-11-utc.zip" in proc.stdout
    assert "2026-05-25" not in proc.stdout
    assert "unrelated" not in proc.stdout
    assert "Nothing sent" in proc.stdout


def test_missing_target_fails_without_sending(tmp_path):
    make_zip(tmp_path, "letterboxd-someone-2026-11-28-19-11-utc.zip", age_days=1)
    proc = run(tmp_path, target=None, extra=["-DryRun"])
    assert proc.returncode == 2
    assert "MARQUEE_VPS" in proc.stderr


def test_target_can_come_from_environment(tmp_path):
    make_zip(tmp_path, "letterboxd-someone-2026-11-28-19-11-utc.zip", age_days=1)
    proc = run(tmp_path, target=None, extra=["-DryRun"], env_target="marquee-vps")
    assert proc.returncode == 0, proc.stderr


def test_no_matching_zip_fails(tmp_path):
    make_zip(tmp_path, "something-else.zip", age_days=1)
    proc = run(tmp_path, extra=["-DryRun"])
    assert proc.returncode == 2
    assert "No letterboxd-*.zip" in proc.stderr
