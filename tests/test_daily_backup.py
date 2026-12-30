import os
import re
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone

import pytest
from conftest import REPO

SCRIPT = REPO / "deploy" / "daily_backup.sh"

pytestmark = pytest.mark.skipif(not shutil.which("rsync"), reason="rsync is not installed")


@pytest.fixture
def backup(tmp_path):
    """Run the script with a stand-in for osascript that records each alert."""
    server, tools, alerts = tmp_path / "server", tmp_path / "bin", tmp_path / "alerts"
    hashes = tmp_path / "hashes"
    for folder in (server, tools, hashes):
        folder.mkdir()
    now = int(time.time())
    # The list the script expects: yesterday's, or the day before just after midnight UTC.
    (hashes / f"{list_day(now)}.sha256").write_text("")

    def tool(name, body):
        (tools / name).write_text(f"#!/bin/sh\n{body}\n")
        (tools / name).chmod(0o755)

    def add(minutes_old, kind="full"):
        made = datetime.now(timezone.utc) - timedelta(minutes=minutes_old)
        (server / f"{made:%Y%m%dT%H%M%SZ}_{kind}.jsonl.gz").write_text("x")

    def run(source=server, now=now):
        env = os.environ | {"COLLECTOR_BACKUP_DIR": str(tmp_path / "my backup"),
                            "COLLECTOR_RETRY_SECONDS": "0",
                            "COLLECTOR_HASHES_SOURCE": str(hashes),
                            "COLLECTOR_NOW_EPOCH": str(now),
                            "PATH": f"{tools}:{os.environ['PATH']}"}
        done = subprocess.run([str(SCRIPT), str(source)], env=env, capture_output=True, text=True)
        return done, alerts.read_text() if alerts.exists() else ""

    tool("osascript", f'for last; do :; done; echo "$last" >> "{alerts}"')
    run.add, run.tool, run.tmp, run.hashes, run.server = add, tool, tmp_path, hashes, server
    return run


def list_day(epoch: int) -> str:
    moment = datetime.fromtimestamp(epoch, timezone.utc)
    back = 2 if moment.strftime("%H%M") < "0015" else 1
    return (moment - timedelta(days=back)).strftime("%Y-%m-%d")


def test_fresh_data_is_quiet(backup):
    backup.add(10)
    done, alerts = backup()
    assert done.returncode == 0, done.stdout + done.stderr
    assert "New files: 1" in done.stdout and alerts == ""
    assert "present on the server" in done.stdout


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


# --- the hash list check (stage 3) ---

def at(text):
    return int(datetime.fromisoformat(text).timestamp())


def test_a_missing_hash_list_alerts_with_its_date(backup):
    backup.add(10)
    for path in backup.hashes.iterdir():
        path.unlink()
    done, alerts = backup(now=at("2030-01-03T14:00:00+00:00"))
    assert done.returncode == 1
    assert alerts.endswith(": Hash list for 2030-01-02 is missing on the server.\n")
    assert alerts.count("\n") == 1


def test_just_after_midnight_the_day_before_is_checked(backup):
    backup.add(10)
    (backup.hashes / "2030-01-01.sha256").write_text("")
    done, alerts = backup(now=at("2030-01-03T00:10:00+00:00"))
    assert alerts == "" and "Hash list for 2030-01-01: present" in done.stdout
    assert "missing" in backup(now=at("2030-01-03T00:20:00+00:00"))[1]


def test_a_failed_check_is_not_called_missing(backup):
    backup.add(10)
    real = shutil.which("rsync")
    backup.tool("rsync", f'case "$*" in *--list-only*) exit 12;; esac\nexec "{real}" "$@"')
    done, alerts = backup()
    assert done.returncode == 1 and "Could not check the hash list" in alerts
    assert "(rsync exit 12)" in alerts and "missing" not in alerts


def test_stale_data_alerts_before_the_hash_list(backup):
    backup.add(70)
    for path in backup.hashes.iterdir():
        path.unlink()
    alerts = backup()[1]
    assert "may have stopped" in alerts and "Hash list" not in alerts


def test_record_files_do_not_count_as_fresh_data(backup):
    """Lifecycle and gap files are newer than the data but are not market data."""
    backup.add(70)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for folder, name in (("lifecycle", f"{stamp}.jsonl.gz"), ("gaps", f"{stamp}_gap.json")):
        (backup.server / folder).mkdir()
        (backup.server / folder / name).write_text("x")
    done, alerts = backup()
    assert "may have stopped" in alerts
    newest = re.search(r"Newest file in the backup: (\S+)", done.stdout).group(1)
    assert newest.endswith("_full.jsonl.gz")
