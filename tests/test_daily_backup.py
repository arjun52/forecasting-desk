import os
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone

import pytest
from conftest import REPO

SCRIPT = REPO / "deploy" / "daily_backup.sh"

pytestmark = pytest.mark.skipif(not shutil.which("rsync"), reason="rsync is not installed")


@pytest.fixture
def backup(tmp_path):
    """Run the script with a stand-in for osascript that records each alert."""
    server, tools, alerts = tmp_path / "server", tmp_path / "bin", tmp_path / "alerts"
    server.mkdir()
    tools.mkdir()

    def tool(name, body):
        (tools / name).write_text(f"#!/bin/sh\n{body}\n")
        (tools / name).chmod(0o755)

    def add(minutes_old, kind="full"):
        made = datetime.now(timezone.utc) - timedelta(minutes=minutes_old)
        (server / f"{made:%Y%m%dT%H%M%SZ}_{kind}.jsonl.gz").write_text("x")

    def run(source=server):
        env = os.environ | {"COLLECTOR_BACKUP_DIR": str(tmp_path / "my backup"),
                            "COLLECTOR_RETRY_SECONDS": "0",
                            "PATH": f"{tools}:{os.environ['PATH']}"}
        done = subprocess.run([str(SCRIPT), str(source)], env=env, capture_output=True, text=True)
        return done, alerts.read_text() if alerts.exists() else ""

    tool("osascript", f'for last; do :; done; echo "$last" >> "{alerts}"')
    run.add, run.tool, run.tmp = add, tool, tmp_path
    return run


def test_fresh_data_is_quiet(backup):
    backup.add(10)
    done, alerts = backup()
    assert done.returncode == 0, done.stdout + done.stderr
    assert "New files: 1" in done.stdout and alerts == ""


def test_old_data_alerts(backup):
    backup.add(70)
    done, alerts = backup()
    assert done.returncode == 1 and "may have stopped" in alerts


def test_failed_runs_are_not_fresh_data(backup):
    backup.add(70)
    backup.add(1, "failed")
    assert "may have stopped" in backup()[1]


def test_a_failed_backup_alerts_once(backup):
    done, alerts = backup(source=backup.tmp / "nowhere")
    assert done.returncode == 1
    # One alert, starting with the local time, such as "Dec 29, 6:22 PM: ".
    assert re.fullmatch(r"[A-Z][a-z]{2} \d{1,2}, \d{1,2}:\d{2} [AP]M: "
                        r"Backup failed\. See the backup log\.\n", alerts)


def test_an_expired_login_says_what_to_do(backup):
    backup.tool("rsync", 'echo "Please run: gcloud auth login" >&2; exit 12')
    assert "Run: gcloud auth login" in backup()[1]


def test_one_failure_is_retried_quietly(backup):
    backup.add(10)
    flag = backup.tmp / "failed-once"
    backup.tool("rsync", f'[ -e "{flag}" ] || {{ touch "{flag}"; exit 12; }}\n'
                         f'exec "{shutil.which("rsync")}" "$@"')
    done, alerts = backup()
    assert done.returncode == 0 and "trying once more" in done.stdout and alerts == ""
