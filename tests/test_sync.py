import os
import shutil
import subprocess

import pytest
from conftest import REPO

SCRIPT = REPO / "deploy" / "sync_snapshots.sh"
NAME = "20300102T120000Z_full.jsonl.gz"

pytestmark = pytest.mark.skipif(not shutil.which("rsync"), reason="rsync is not installed")


@pytest.fixture
def sync(tmp_path):
    (tmp_path / "server" / "2030-01-02").mkdir(parents=True)

    def go(*extra, source=tmp_path / "server", **settings):
        env = os.environ | {"COLLECTOR_BACKUP_DIR": str(tmp_path / "my backup")} | settings
        return subprocess.run([str(SCRIPT), str(source), *extra],
                              env=env, capture_output=True, text=True)
    go.server, go.backup = tmp_path / "server" / "2030-01-02", tmp_path / "my backup" / "2030-01-02"
    return go


def test_copies_new_files_once(sync):
    (sync.server / NAME).write_bytes(b"x" * 2_000_000)
    (sync.server / ".tmp-abc").write_text("unfinished")
    first = sync()
    assert first.returncode == 0, first.stderr
    assert "New files: 1 (2.0 MB)" in first.stdout and NAME in first.stdout
    assert [p.name for p in sync.backup.iterdir()] == [NAME]
    assert "New files: 0" in sync().stdout


def test_never_overwrites_or_deletes(sync):
    (sync.server / NAME).write_text("original")
    sync()
    (sync.server / NAME).write_text("changed on the server")
    assert sync().returncode == 0
    assert (sync.backup / NAME).read_text() == "original"
    (sync.server / NAME).unlink()
    assert sync().returncode == 0
    assert (sync.backup / NAME).read_text() == "original"


def test_size_limit(sync):
    (sync.server / NAME).write_bytes(b"x" * 1_500_000)
    refused = sync(COLLECTOR_MAX_MB="1")
    assert refused.returncode == 1 and "limit" in refused.stderr
    assert not (sync.backup / NAME).exists()
    assert sync("--allow-large", COLLECTOR_MAX_MB="1").returncode == 0
    assert (sync.backup / NAME).exists()


def test_a_failed_sync_is_an_error(sync, tmp_path):
    assert sync(source=tmp_path / "nowhere").returncode != 0
    assert sync("--unknown").returncode == 2
