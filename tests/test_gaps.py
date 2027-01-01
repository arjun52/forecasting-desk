import json
from datetime import timedelta

import pytest
from fake_kalshi import FakeClock
from stage2_files import at, gap_records, row, write_run

from collector import gaps

EVENT = "KXAAA-30JAN02"
FAR = "2030-01-20T13:29:00Z"      # a close time with no burst window on the test day


def update(data_dir, now, checkpoint=None, configured=(180, 5), **kwargs):
    """The gap step with the shipped burst window as config. Most files here are in
    the old layout (30 minutes), so every test also shows the config isn't used for
    minutes between full snapshots."""
    return gaps.update(data_dir, checkpoint or {}, FakeClock(at(now)), 15, configured,
                       **kwargs)


def fulls(data_dir, *times, close=FAR, **kwargs):
    for when in times:
        write_run(data_dir, when, "full", [row(f"{EVENT}-T1", close_time=close)], **kwargs)


def bursts(data_dir, start, end):
    """Burst files every minute from start to end, both included."""
    minute, last = at(start), at(end)
    while minute <= last:
        write_run(data_dir, minute, "burst", [row(f"{EVENT}-T1")])
        minute += timedelta(minutes=1)


def summary(data_dir):
    return [(g["kind"], g["start"][11:16], g["end"][11:16], len(g["missed"]), g["reason"])
            for g in gap_records(data_dir)]


# --- full snapshot slots ---

def test_a_missing_snapshot_becomes_one_gap(tmp_path):
    fulls(tmp_path, "12:00", "12:15", "13:30")
    checkpoint, done = update(tmp_path, "13:31")
    gap, = gap_records(tmp_path)
    assert gap == {"kind": "full", "start": "2030-01-02T12:30:00Z",
                   "end": "2030-01-02T13:30:00Z",
                   "missed": ["2030-01-02T12:30:00Z", "2030-01-02T12:45:00Z",
                              "2030-01-02T13:00:00Z", "2030-01-02T13:15:00Z"],
                   "reason": "collector_not_running"}
    assert done and checkpoint["slots_through"] == "2030-01-02T13:30:00Z"


def test_a_failed_attempt_is_told_apart(tmp_path):
    fulls(tmp_path, "12:00", "12:15", "13:30")
    write_run(tmp_path, "12:47", "failed")
    update(tmp_path, "13:31")
    assert summary(tmp_path) == [("full", "12:30", "12:45", 1, "collector_not_running"),
                                 ("full", "12:45", "13:00", 1, "api_failure"),
                                 ("full", "13:00", "13:30", 2, "collector_not_running")]


def test_an_incomplete_snapshot_covers_its_slot(tmp_path):
    fulls(tmp_path, "12:00")
    fulls(tmp_path, "12:15", failed_series=["KXBBB"])
    update(tmp_path, "12:31")
    assert gap_records(tmp_path) == []


def test_an_unfinished_slot_is_never_recorded(tmp_path):
    fulls(tmp_path, "12:00")
    for now in ("12:14", "12:20", "12:29"):
        checkpoint, _ = update(tmp_path, now)
        assert gap_records(tmp_path) == []
    update(tmp_path, "12:30", checkpoint)
    assert summary(tmp_path) == [("full", "12:15", "12:30", 1, "collector_not_running")]


def test_nothing_to_compare_before_the_first_full_snapshot(tmp_path):
    write_run(tmp_path, "12:00", "failed")
    assert update(tmp_path, "15:00") == ({}, True)
    assert gap_records(tmp_path) == []


# --- burst minutes ---

def window_day(data_dir):
    """Full passes on time; the event closes at 13:29, so 12:59 to 13:34 is its window."""
    fulls(data_dir, "12:45", "13:00", "13:15", "13:30", close="2030-01-02T13:29:00Z")
    bursts(data_dir, "12:59", "12:59")
    bursts(data_dir, "13:01", "13:10")
    bursts(data_dir, "13:20", "13:29")
    bursts(data_dir, "13:31", "13:34")


def test_missed_burst_minutes_are_recorded(tmp_path):
    window_day(tmp_path)
    update(tmp_path, "13:40")
    found = gap_records(tmp_path)
    assert summary(tmp_path) == [("burst", "13:11", "13:15", 4, "collector_not_running"),
                                 ("burst", "13:16", "13:20", 4, "collector_not_running")]
    assert found[0]["event_ticker"] == EVENT and found[0]["series_ticker"] == "KXAAA"
    # 13:15 had a full pass, which covers the minute.
    assert "2030-01-02T13:15:00Z" not in found[0]["missed"] + found[1]["missed"]


def test_a_failed_burst_is_told_apart(tmp_path):
    window_day(tmp_path)
    write_run(tmp_path, "13:12", "failed", requested="burst", failed_series=[EVENT])
    update(tmp_path, "13:40")
    assert summary(tmp_path) == [("burst", "13:11", "13:12", 1, "collector_not_running"),
                                 ("burst", "13:12", "13:13", 1, "api_failure"),
                                 ("burst", "13:13", "13:15", 2, "collector_not_running"),
                                 ("burst", "13:16", "13:20", 4, "collector_not_running")]


def test_close_times_survive_a_failed_listing(tmp_path):
    fulls(tmp_path, "12:45", close="2030-01-02T13:29:00Z")
    write_run(tmp_path, "13:00", "full", [], failed_series=["KXAAA"])
    update(tmp_path, "13:05")
    found = gap_records(tmp_path)
    assert [g["missed"][0][11:16] for g in found] == ["12:59", "13:01"]


def test_a_close_time_moved_earlier_uses_what_the_scheduler_knew(tmp_path):
    # At 12:45 the close is 13:40; the 13:00 pass shows it moved to 13:20.
    fulls(tmp_path, "12:45", close="2030-01-02T13:40:00Z")
    fulls(tmp_path, "13:00", "13:15", close="2030-01-02T13:20:00Z")
    bursts(tmp_path, "13:01", "13:14")
    bursts(tmp_path, "13:16", "13:25")
    update(tmp_path, "13:44")
    # 12:50 to 12:59 fell inside the new window but before the scheduler
    # could know it, so they are not recorded as missed.
    assert gap_records(tmp_path) == []


# --- the burst window recorded in full snapshot headers ---

CLOSE = "2030-01-02T13:29:00Z"
WIDE = {"burst_before_minutes": 180, "burst_after_minutes": 5}


def quarter_hours(start, end):
    first, last = at(start), at(end)
    times = []
    while first <= last:
        times.append(first.strftime("%H:%M"))
        first += timedelta(minutes=15)
    return times


def missed_minutes(data_dir):
    return sorted(t[11:16] for g in gap_records(data_dir) if g["kind"] == "burst"
                  for t in g["missed"])


def test_snapshots_without_a_recorded_window_keep_the_old_one(tmp_path):
    """Files from before the header had the window used 30 minutes, whatever the config
    says now, so working them out again flags nothing before 12:59."""
    fulls(tmp_path, *quarter_hours("10:00", "13:30"), close=CLOSE)
    bursts(tmp_path, "12:59", "13:34")
    update(tmp_path, "13:40")
    assert gap_records(tmp_path) == []


@pytest.mark.parametrize("configured", [(180, 5), (60, 5), (30, 5)])
def test_a_recorded_window_is_used(tmp_path, configured):
    """Between full snapshots the headers decide, whatever the config says now."""
    fulls(tmp_path, *quarter_hours("10:00", "13:30"), close=CLOSE, **WIDE)
    bursts(tmp_path, "12:59", "13:34")
    _, done = update(tmp_path, "13:40", configured=configured)
    missed = missed_minutes(tmp_path)
    # 10:29 to 12:58 is 150 minutes, 10 of them covered by full passes.
    assert (missed[0], missed[-1], len(missed)) == ("10:29", "12:58", 140)
    assert "10:30" not in missed and "12:45" not in missed
    assert {g["reason"] for g in gap_records(tmp_path)} == {"collector_not_running"}
    assert done


def test_a_wider_window_is_checked_from_the_first_pass_that_has_it(tmp_path):
    """Old files up to 10:45, then the wider window from the 11:00 pass on. Minutes
    between the two passes are checked only where both windows agree (none of them
    here), and every minute after 11:00 against the wider one."""
    fulls(tmp_path, *quarter_hours("09:00", "10:45"), close=CLOSE)
    fulls(tmp_path, *quarter_hours("11:00", "13:30"), close=CLOSE, **WIDE)
    bursts(tmp_path, "12:59", "13:34")
    update(tmp_path, "13:40")
    missed = missed_minutes(tmp_path)
    # 11:01 to 12:58 is 118 minutes, 7 of them covered by full passes.
    assert (missed[0], missed[-1], len(missed)) == ("11:01", "12:58", 111)


def test_a_later_call_keeps_the_window(tmp_path):
    fulls(tmp_path, *quarter_hours("09:00", "10:45"), close=CLOSE)
    fulls(tmp_path, *quarter_hours("11:00", "13:30"), close=CLOSE, **WIDE)
    bursts(tmp_path, "12:59", "13:34")
    checkpoint, _ = update(tmp_path, "11:40")
    update(tmp_path, "13:40", checkpoint)
    missed = missed_minutes(tmp_path)
    assert (missed[0], missed[-1], len(missed)) == ("11:01", "12:58", 111)


def test_an_unreadable_window_keeps_the_one_before(tmp_path, caplog):
    fulls(tmp_path, *quarter_hours("10:00", "10:15"), close=CLOSE, **WIDE)
    fulls(tmp_path, "10:30", close=CLOSE, burst_before_minutes="3h", burst_after_minutes=5)
    fulls(tmp_path, "10:45", close=CLOSE, **WIDE)
    update(tmp_path, "10:50")
    assert missed_minutes(tmp_path) == ["10:29", *[f"10:{m}" for m in range(31, 45)],
                                        *[f"10:{m}" for m in range(46, 50)]]
    assert "20300102T103000Z_full.jsonl.gz has an unreadable burst window ('3h', 5)" \
        in caplog.text


def test_a_narrower_window_adds_no_gaps(tmp_path):
    """Review finding: the window goes from 180 to 60 just after the 13:00 pass. Ticks
    from 13:01 use 60, so nothing is due before 14:29 for a 15:29 close. Those minutes
    must not be recorded as missed, though the 13:00 header still says 180."""
    late = "2030-01-02T15:29:00Z"
    fulls(tmp_path, *quarter_hours("12:00", "13:00"), close=late, **WIDE)
    bursts(tmp_path, "12:29", "12:59")
    narrow = {"burst_before_minutes": 60, "burst_after_minutes": 5}
    # Before the next full pass exists, the configured window stands in for it.
    checkpoint, _ = update(tmp_path, "13:10", configured=(60, 5))
    assert gap_records(tmp_path) == []
    fulls(tmp_path, *quarter_hours("13:15", "13:30"), close=late, **narrow)
    update(tmp_path, "13:40", checkpoint, configured=(60, 5))
    assert gap_records(tmp_path) == []


def test_a_narrower_window_adds_no_gaps_when_worked_out_again(tmp_path):
    late = "2030-01-02T15:29:00Z"
    fulls(tmp_path, *quarter_hours("12:00", "13:00"), close=late, **WIDE)
    bursts(tmp_path, "12:29", "12:59")
    fulls(tmp_path, *quarter_hours("13:15", "13:30"), close=late,
          burst_before_minutes=60, burst_after_minutes=5)
    update(tmp_path, "13:40", configured=(60, 5))
    assert gap_records(tmp_path) == []


def test_the_checkpoint_keeps_the_format_older_code_reads(tmp_path):
    """Review finding: a new checkpoint key makes older code, after a rollback, throw
    the checkpoint away and check every minute since the first snapshot again."""
    fulls(tmp_path, *quarter_hours("10:00", "11:00"), close=CLOSE, **WIDE)
    checkpoint, _ = update(tmp_path, "11:10")
    assert checkpoint.keys() == {"slots_through", "minutes_through", "events"}
    assert gaps.is_valid(checkpoint)


# --- running again ---

def test_running_again_adds_nothing(tmp_path):
    fulls(tmp_path, "12:00", "13:30")
    checkpoint, _ = update(tmp_path, "13:31")
    files = sorted((tmp_path / "snapshots" / "gaps").iterdir())
    update(tmp_path, "13:31", checkpoint)
    update(tmp_path, "13:44")            # as if state/ had been deleted
    assert sorted((tmp_path / "snapshots" / "gaps").iterdir()) == files


def test_later_gaps_go_in_a_new_file(tmp_path):
    fulls(tmp_path, "12:00", "12:30")
    checkpoint, _ = update(tmp_path, "12:31")
    update(tmp_path, "13:01", checkpoint)
    assert summary(tmp_path) == [("full", "12:15", "12:30", 1, "collector_not_running"),
                                 ("full", "12:45", "13:00", 1, "collector_not_running")]
    assert len(list((tmp_path / "snapshots" / "gaps").iterdir())) == 2


def test_the_gap_file_says_when_it_was_found(tmp_path):
    fulls(tmp_path, "12:00", "13:30")
    update(tmp_path, "13:31")
    path, = (tmp_path / "snapshots" / "gaps").iterdir()
    content = json.loads(path.read_text())
    assert path.name == "20300102T133100Z_gap.json"
    assert content["detected_at"] == "2030-01-02T13:31:00Z" and content["schema_version"] == 1
    assert gaps.describe(content["gaps"][0]) == (
        "5 full snapshot slots missed from 2030-01-02T12:15:00Z to 2030-01-02T13:30:00Z "
        "(collector_not_running)")


def test_a_budget_stops_and_resumes_with_the_same_result(tmp_path):
    for target in (tmp_path / "a", tmp_path / "b"):
        window_day(target)
        fulls(target, "13:45", "14:15", close="2030-01-02T14:20:00Z")
    update(tmp_path / "b", "15:00")
    calls = {"n": 0}

    def out_of_time():
        calls["n"] += 1
        return calls["n"] % 3 == 0

    checkpoint, done, rounds = {}, False, 0
    while not done:
        # Each round is a later tick; all fall in the same minute, so they
        # check the same slots and minutes as the single run.
        checkpoint, done = update(tmp_path / "a", f"15:00:{rounds:02d}", checkpoint,
                                  out_of_time=out_of_time)
        rounds += 1
    assert rounds > 2

    def missed(target):
        return sorted((g["kind"], g.get("event_ticker"), t, g["reason"])
                      for g in gap_records(target) for t in g["missed"])
    assert missed(tmp_path / "a") == missed(tmp_path / "b") and missed(tmp_path / "b")


def test_saved_checkpoints_are_checked():
    good = {"slots_through": "2030-01-02T12:00:00Z", "minutes_through": "2030-01-02T12:00:00Z",
            "events": {EVENT: {"series": "KXAAA", "close_times": ["2030-01-02T13:29:00Z"]}}}
    assert gaps.is_valid(good)
    assert not gaps.is_valid({})
    assert not gaps.is_valid(good | {"minutes_through": "soon"})
    assert not gaps.is_valid(good | {"events": {EVENT: {"series": "KXAAA"}}})


# --- review findings ---

def test_no_headers_are_read_when_the_budget_is_already_spent(tmp_path, monkeypatch):
    """F2: a call with no time left reads no burst or failed headers. Each read is a
    gzip open, and after state/ is lost there can be thousands before the first
    budget check."""
    fulls(tmp_path, "12:00")
    bursts(tmp_path, "12:01", "12:40")
    write_run(tmp_path, "12:45", "failed", requested="full")
    read, real = [], gaps._header
    monkeypatch.setattr(gaps, "_header", lambda path: read.append(path.name) or real(path))
    _, done = update(tmp_path, "13:00", out_of_time=lambda: True)
    assert not done
    assert read == []


def test_headers_are_read_only_for_minutes_that_need_them(tmp_path, monkeypatch):
    """F2: with time to spare, a burst header is read only for a window minute with no
    full pass, a failed header only for a slot with no full file, and each just once."""
    window_day(tmp_path)
    write_run(tmp_path, "13:15", "failed", requested="full")   # its slot has a full file
    read, real = [], gaps._header
    monkeypatch.setattr(gaps, "_header", lambda path: read.append(path.name) or real(path))
    _, done = update(tmp_path, "13:40")
    assert done
    assert summary(tmp_path) == [("burst", "13:11", "13:15", 4, "collector_not_running"),
                                 ("burst", "13:16", "13:20", 4, "collector_not_running")]
    assert len(read) == len(set(read)) == 25      # the 25 burst files, in the window
    assert all(name.endswith("_burst.jsonl.gz") for name in read)
