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


# --- dating names (stage 3) ---

@pytest.mark.parametrize("name", [
    "2030-01-02/20300102T120000Z_full.jsonl.gz", "2030-01-02/20300102T120000Z_burst.jsonl.gz",
    "2030-01-02/20300102T120000Z_manual.jsonl.gz", "2030-01-02/20300102T120000Z_failed.jsonl.gz",
    "2030-01-02/20300102T000001Z_meta.jsonl.gz", "lifecycle/20300102T120000Z.jsonl.gz",
    "gaps/20300102T120000Z_gap.json"])
def test_every_name_the_collector_writes_can_be_dated(name):
    assert storage.file_date(name).isoformat() == "2030-01-02"


@pytest.mark.parametrize("name", [
    "2030-01-02/oddname.jsonl.gz", "newkind/x.json", "x.jsonl.gz",
    "2030-01-02/20300103T000000Z_full.jsonl.gz",      # in the wrong day's folder
    "2030-01-02/20300102T120000Z_newtype.jsonl.gz",   # a type the code doesn't write
    "2030-01-02/20300102T250000Z_full.jsonl.gz",      # not a real time
    "2030-01-02/20300102T120000Z_full.jsonl", "lifecycle/20300102T120000Z_full.jsonl.gz",
    "gaps/20300102T120000Z.json", "2030-01-02/sub/20300102T120000Z_full.jsonl.gz"])
def test_other_names_cannot_be_dated(name):
    assert storage.file_date(name) is None


def test_data_files_and_temporary_files(tmp_path):
    for name in ("2030-01-02/20300102T120000Z_full.jsonl.gz", "gaps/20300102T120000Z_gap.json",
                 "2030-01-02/.tmp-abc"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(b"x")
    assert storage.data_files(tmp_path) == (
        ["2030-01-02/20300102T120000Z_full.jsonl.gz", "gaps/20300102T120000Z_gap.json"],
        ["2030-01-02/.tmp-abc"])
    assert storage.data_files(tmp_path / "none") == ([], [])


def test_run_files_in_time_order(tmp_path):
    late = datetime(2030, 1, 3, 0, 0, 1, tzinfo=timezone.utc)
    early = datetime(2030, 1, 2, 23, 59, 0, tzinfo=timezone.utc)
    for when, kind in ((late, "meta"), (late, "full"), (early, "burst")):
        storage.write_once(storage.snapshot_path(tmp_path, when, kind), b"x")
    storage.write_once(tmp_path / "snapshots/lifecycle/20300102T000000Z.jsonl.gz", b"x")
    storage.write_once(tmp_path / "snapshots/2030-01-02/20300103T000000Z_full.jsonl.gz", b"x")
    found = [(when, kind, path.name) for when, kind, path in storage.run_files(tmp_path)]
    assert found == [(early, "burst", "20300102T235900Z_burst.jsonl.gz"),
                     (late, "full", "20300103T000001Z_full.jsonl.gz"),
                     (late, "meta", "20300103T000001Z_meta.jsonl.gz")]
    assert [kind for _, kind, _ in storage.run_files(tmp_path, since=late)] == ["full", "meta"]


def test_sha256_file(tmp_path):
    path = storage.write_once(tmp_path / "a", b"abc")
    assert storage.sha256_file(path) == (
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
