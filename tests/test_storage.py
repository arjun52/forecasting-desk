import os
import stat
from datetime import datetime, timezone

import pytest

from collector import storage


def test_refuses_to_overwrite(tmp_path):
    path = tmp_path / "day" / "a.gz"
    storage.write_once(path, b"first")
    with pytest.raises(FileExistsError):
        storage.write_once(path, b"second")
    assert path.read_bytes() == b"first"
    assert [p.name for p in path.parent.iterdir()] == ["a.gz"]


def test_files_are_read_only(tmp_path):
    path = storage.write_once(tmp_path / "a.gz", b"x")
    assert stat.S_IMODE(path.stat().st_mode) == 0o444


@pytest.mark.parametrize("broken", ["fsync", "link"])
def test_a_failed_write_leaves_nothing_behind(tmp_path, monkeypatch, broken):
    def fail(*_):
        raise OSError("disk full")
    monkeypatch.setattr(os, broken, fail)
    with pytest.raises(OSError, match="disk full"):
        storage.write_once(tmp_path / "a.gz", b"x")
    assert list(tmp_path.iterdir()) == []


def test_records_survive_a_round_trip(tmp_path):
    records = [{"price": "0.0100", "size": "126.01"}, {"none": None, "text": "é\nline"}]
    content = storage.encode_lines(map(storage.to_line, records))
    path = storage.write_once(tmp_path / "a.jsonl.gz", content)
    assert list(storage.read_records(path)) == records
    assert storage.read_header(path) == records[0]


def test_path_and_ordering(tmp_path):
    late = datetime(2030, 1, 2, 23, 59, 59, tzinfo=timezone.utc)
    early = datetime(2030, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    paths = [storage.snapshot_path(tmp_path, when, "full") for when in (early, late)]
    assert paths[1] == tmp_path / "snapshots/2030-01-02/20300102T235959Z_full.jsonl.gz"
    for path in [*paths, storage.snapshot_path(tmp_path, late, "manual")]:
        storage.write_once(path, b"x")
    assert list(storage.newest_first(tmp_path, "full")) == paths[::-1]
    assert list(storage.newest_first(tmp_path / "none", "full")) == []
