import pytest
from fake_kalshi import FakeClock
from stage2_files import fingerprint, raw_market, row, write_meta, write_run

from collector import lifecycle, storage

T = "KXAAA-30JAN02-T1"


def update(data_dir, checkpoint=None, **kwargs):
    return lifecycle.update(data_dir, checkpoint or {}, FakeClock(), **kwargs)


def records(data_dir):
    found = []
    for path in sorted((data_dir / "snapshots" / "lifecycle").glob("*.jsonl.gz")):
        found += list(storage.read_records(path))[1:]
    return found


def statuses(tmp_path, *steps):
    """Full snapshots at 12:00, 12:15, ... with the given status of one market."""
    for number, status in enumerate(steps):
        write_run(tmp_path, f"{12 + number // 4}:{number % 4 * 15:02d}", "full", [row(T, status)])


def test_a_normal_close(tmp_path):
    statuses(tmp_path, "active", "active", "closed")
    checkpoint, done = update(tmp_path)
    assert done and checkpoint["through"] == "20300102T123000Z"
    record, = records(tmp_path)
    assert record["changed"] == ["status"]
    assert (record["old_status"], record["new_status"]) == ("active", "closed")
    assert record["last_seen_before"] == "2030-01-02T12:15:02Z"
    assert record["first_seen_after"] == "2030-01-02T12:30:02Z"
    assert record["observed_close"] is True and record["observed_settlement"] is False
    assert record["previous_file"] == "2030-01-02/20300102T121500Z_full.jsonl.gz"
    assert record["source_file"] == "2030-01-02/20300102T123000Z_full.jsonl.gz"
    header = storage.read_header(tmp_path / "snapshots/lifecycle/20300102T123000Z.jsonl.gz")
    assert header["run_started_at"] == "2030-01-02T12:30:00Z" and header["record_count"] == 1
    assert header["recorded_at"] and header["schema_version"] == 1


def test_bursts_narrow_the_close_to_a_minute(tmp_path):
    write_run(tmp_path, "13:00", "full", [row(T)])
    write_run(tmp_path, "13:28", "burst", [row(T)])
    write_run(tmp_path, "13:29", "burst", [row(T, "closed")])
    update(tmp_path)
    record, = records(tmp_path)
    assert (record["last_seen_before"], record["first_seen_after"]) == (
        "2030-01-02T13:28:02Z", "2030-01-02T13:29:02Z")
    assert record["source_file"].endswith("_burst.jsonl.gz")


def test_an_early_close_that_moves_close_time(tmp_path):
    write_run(tmp_path, "12:00", "full", [row(T)])
    write_run(tmp_path, "12:15", "full", [row(T, "closed", close_time="2030-01-02T12:10:00Z")])
    update(tmp_path)
    record, = records(tmp_path)
    assert record["changed"] == ["status", "close_time"] and record["observed_close"]
    assert (record["old_close_time"], record["new_close_time"]) == (
        "2030-01-02T13:29:00Z", "2030-01-02T12:10:00Z")


def test_a_moved_close_time(tmp_path):
    write_run(tmp_path, "12:00", "full", [row(T)])
    write_run(tmp_path, "12:15", "full", [row(T, close_time="2030-01-02T14:00:00Z")])
    write_run(tmp_path, "12:30", "full", [row(T, close_time="2030-01-02T14:00:00.000Z")])
    update(tmp_path)
    record, = records(tmp_path)      # a new spelling of the same time is not a change
    assert record["changed"] == ["close_time"] and record["new_status"] == "active"
    assert not record["observed_close"]


def test_pause_and_reopen(tmp_path):
    statuses(tmp_path, "active", "inactive", "active")
    update(tmp_path)
    assert [(r["old_status"], r["new_status"]) for r in records(tmp_path)] == [
        ("active", "inactive"), ("inactive", "active")]
    assert not any(r["observed_close"] or r["observed_settlement"] for r in records(tmp_path))


def test_only_the_first_close_and_settlement_are_observed(tmp_path):
    statuses(tmp_path, "active", "closed", "active", "closed", "determined", "finalized")
    update(tmp_path)
    found = records(tmp_path)
    assert [r["observed_close"] for r in found] == [True, False, False, False, False]
    assert [r["observed_settlement"] for r in found] == [False] * 4 + [True]


def test_a_settlement_during_a_long_outage_is_read_from_metadata(tmp_path):
    write_run(tmp_path, "12:00", "full", [row(T)])
    # Ten days later the market settled over 7 days ago, so the full
    # snapshot leaves it out; that day's metadata still lists it.
    later = "2030-01-12T00:00:05+00:00"
    write_run(tmp_path, later, "full", [row("KXAAA-30JAN12-T1")])
    write_meta(tmp_path, later, [raw_market(T, settlement_ts="2030-01-03T15:00:00Z"),
                                 raw_market("KXAAA-NEVERSEEN")])
    update(tmp_path)
    record, = records(tmp_path)
    assert (record["ticker"], record["old_status"], record["new_status"]) == (
        T, "active", "finalized")
    assert record["observed_close"] and record["observed_settlement"]
    assert record["last_seen_before"] == "2030-01-02T12:00:02Z"
    assert record["first_seen_after"] == "2030-01-12T00:00:05Z"
    assert record["source_file"] == "2030-01-12/20300112T000005Z_meta.jsonl.gz"
    assert record["settlement_ts"] == "2030-01-03T15:00:00Z" and record["result"] == "yes"


def test_a_market_first_seen_already_closed(tmp_path):
    write_run(tmp_path, "12:00", "full", [row(T, "closed"), row("KXAAA-30JAN02-T2"),
                                          row("KXAAA-30JAN02-T3", "finalized", result="no")])
    checkpoint, _ = update(tmp_path)
    found = {r["ticker"]: r for r in records(tmp_path)}
    assert found.keys() == {T, "KXAAA-30JAN02-T3"}      # the active one has no record
    assert found[T]["changed"] == ["first_seen"] and found[T]["last_seen_before"] is None
    assert found[T]["old_status"] is None
    # F11: nothing was seen to change, so neither the close nor the settlement was
    # observed; the plan says such a market has no observed time.
    assert not (found[T]["observed_close"] or found[T]["observed_settlement"])
    settled = found["KXAAA-30JAN02-T3"]
    assert not (settled["observed_close"] or settled["observed_settlement"])
    # A settlement seen later, between two sightings, is observed. Its close wasn't.
    write_run(tmp_path, "12:15", "full", [row(T, "finalized", result="yes")])
    update(tmp_path, checkpoint)
    later, = [r for r in records(tmp_path) if r["first_seen_after"] == "2030-01-02T12:15:02Z"]
    assert (later["old_status"], later["new_status"]) == ("closed", "finalized")
    assert later["observed_settlement"] and not later["observed_close"]


def test_an_unknown_status_is_recorded_without_flags(tmp_path):
    statuses(tmp_path, "active", "something_new")
    update(tmp_path)
    record, = records(tmp_path)
    assert record["new_status"] == "something_new"
    assert not record["observed_close"] and not record["observed_settlement"]


def test_failed_files_are_ignored(tmp_path):
    write_run(tmp_path, "12:00", "full", [row(T)])
    write_run(tmp_path, "12:15", "failed")
    write_run(tmp_path, "12:16", "full", [row(T, "closed")])
    update(tmp_path)
    assert records(tmp_path)[0]["previous_file"].endswith("120000Z_full.jsonl.gz")


def test_an_unreadable_file_is_skipped(tmp_path, caplog):
    write_run(tmp_path, "12:00", "full", [row(T)])
    storage.write_once(tmp_path / "snapshots/2030-01-02/20300102T121500Z_full.jsonl.gz", b"junk")
    write_run(tmp_path, "12:30", "full", [row(T, "closed")])
    checkpoint, done = update(tmp_path)
    assert done and checkpoint["through"] == "20300102T123000Z"
    assert len(records(tmp_path)) == 1 and "skipping unreadable" in caplog.text


def test_running_again_adds_nothing(tmp_path, caplog):
    statuses(tmp_path, "active", "closed", "finalized")
    checkpoint, _ = update(tmp_path)
    before = fingerprint(tmp_path)
    assert update(tmp_path, checkpoint)[0] == checkpoint
    update(tmp_path)              # as if state/ had been deleted
    assert fingerprint(tmp_path) == before and "differs" not in caplog.text


def test_a_record_worked_out_differently_keeps_the_original(tmp_path, caplog):
    write_run(tmp_path, "12:00", "full", [row(T)])
    write_run(tmp_path, "12:30", "full", [row(T, "closed")])
    update(tmp_path)
    before = fingerprint(tmp_path)
    # An older file appears later, as after restoring from a backup.
    write_run(tmp_path, "12:15", "full", [row(T, "inactive")])
    update(tmp_path)
    after = fingerprint(tmp_path)
    assert all(after[name] == value for name, value in before.items())
    assert "kept the existing 20300102T123000Z.jsonl.gz" in caplog.text


def test_new_runs_continue_from_the_checkpoint(tmp_path):
    statuses(tmp_path, "active", "active")
    checkpoint, _ = update(tmp_path)
    write_run(tmp_path, "12:30", "full", [row(T, "closed")])
    checkpoint, _ = update(tmp_path, checkpoint)
    assert [r["new_status"] for r in records(tmp_path)] == ["closed"]
    assert checkpoint["through"] == "20300102T123000Z"


def test_a_budget_stops_and_resumes_with_the_same_result(tmp_path):
    statuses(tmp_path, *["active", "inactive"] * 6)
    other = tmp_path / "other"
    statuses(other, *["active", "inactive"] * 6)
    update(other)

    calls = {"n": 0}

    def out_of_time():
        calls["n"] += 1
        return calls["n"] % 4 == 0      # three groups per call

    checkpoint, done, rounds = {}, False, 0
    while not done:
        checkpoint, done = update(tmp_path, checkpoint, out_of_time=out_of_time)
        rounds += 1
    assert rounds == 4
    assert records(tmp_path) == records(other) and len(records(other)) == 11


@pytest.mark.parametrize("saved, valid", [
    ({}, False), ([], False), ({"through": "bad", "markets": {}}, False),
    ({"through": None, "markets": {}}, True), ({"through": "20300102T120000Z"}, False),
    ({"through": "20300102T120000Z", "markets": {"T": {"status": "active"}}}, False)])
def test_saved_checkpoints_are_checked(saved, valid):
    assert lifecycle.is_valid(saved) is valid


def test_a_record_reads_as_a_sentence(tmp_path):
    statuses(tmp_path, "active", "closed")
    update(tmp_path)
    text = lifecycle.describe(records(tmp_path)[0])
    assert text == (f"{T}: status: active -> closed; between 2030-01-02T12:00:02Z and "
                    "2030-01-02T12:15:02Z [observed_close]")
