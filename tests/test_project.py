import re
import subprocess

import pytest
from conftest import REPO

from collector.__main__ import main


@pytest.mark.parametrize("path", ["snapshots/2030-01-02/x.jsonl.gz", "state/x.json", "logs/x.log",
                                  "hashes/2030-01-02.sha256"])
def test_private_data_is_gitignored(path):
    done = subprocess.run(["git", "check-ignore", "-q", path], cwd=REPO)
    assert done.returncode == 0


def test_no_private_file_is_tracked():
    done = subprocess.run(["git", "ls-files", "snapshots", "state", "logs", "hashes"],
                          cwd=REPO, capture_output=True, text=True, check=True)
    assert done.stdout == ""


def test_collector_is_portable():
    for path in (REPO / "collector").glob("*.py"):
        assert not re.search(r"systemd|launchd|darwin|/Users/|/home/|/var/|/etc/",
                             path.read_text(), re.IGNORECASE), path


def test_unknown_series_is_refused(tmp_path, capsys):
    text = (REPO / "config" / "collector.toml").read_text()
    config = tmp_path / "c.toml"
    config.write_text(text.replace('data_dir = ".."', 'data_dir = "data"'))
    assert main(["--config", str(config), "snapshot", "--series", "KXNOPE"]) == 2
    assert "KXNOPE" in capsys.readouterr().err
