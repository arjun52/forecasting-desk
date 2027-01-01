"""The record steps end to end: tick hook, commands, and the promises they keep."""

import shutil
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import partial

import httpx
import pytest
from conftest import REPO
from fake_kalshi import FakeClock, market
from stage2_files import fingerprint, gap_records, make_writable_and_change, row, write_run

import collector.client
from collector import gaps, hashes, lifecycle, records, snapshot, state, storage
from collector.__main__ import _tick, main

CLOSE = "2030-01-02T13:29:00Z"
CONFIG = str(REPO / "config" / "collector.toml")


def moment(when: str) -> datetime:
    if "T" in when:
        return datetime.fromisoformat(when).astimezone(timezone.utc)
    hour, minute = map(int, when.split(":"))
    return datetime(2030, 1, 2, hour, minute, tzinfo=timezone.utc)


@pytest.fixture
def tick(config, clock, api, monkeypatch):
    monkeypatch.setattr(collector.client, "KalshiClient",
                        partial(collector.client.KalshiClient, transport=api.transport))

    def go(when):
        clock.elapsed = (moment(when) - clock.start).total_seconds()
        go.code = _tick(config, clock)
        return go.code
    return go


def lifecycle_records(data_dir):
    found = []
    for path in sorted((data_dir / "snapshots" / "lifecycle").glob("*.gz")):
        found += list(storage.read_records(path))[1:]
    return found


def stage2_day(tick, api, monkeypatch):
    """Collect with the record steps switched off, as stage 2 did."""
    with monkeypatch.context() as patch:
        patch.setattr(records, "update", lambda *args, **kwargs: records.Outcome())
        api.series["KXAAA"] = [market("KXAAA-30JAN02-T1", close_time=CLOSE)]
        for when in ("12:15", "12:30", "12:45", "12:59", "13:10", "13:28"):
            tick(when)
        api.series["KXAAA"][0]["status"] = "closed"
        for when in ("13:29", "13:30", "13:34"):
            tick(when)
        api.hooks.append(lambda request: httpx.Response(400))
        tick("13:45")
        api.hooks.clear()
        tick("13:46")


# --- A8: existing snapshots are never modified ---

def test_existing_snapshots_are_never_modified(tick, api, config, clock, monkeypatch):
    stage2_day(tick, api, monkeypatch)
    original = fingerprint(config.data_dir / "snapshots")
    kinds = {name.split("_")[-1] for name in original}
    assert kinds == {"full.jsonl.gz", "burst.jsonl.gz", "failed.jsonl.gz", "meta.jsonl.gz"}

    # Stage 3 from here: ticks, midnight, the records command, lost state.
    for when in ("14:00", "14:01", "2030-01-03T00:00:00+00:00", "2030-01-03T00:01:00+00:00"):
        tick(when)
    records.update(config, clock)
    shutil.rmtree(config.data_dir / "state")
    records.update(config, clock)
    report = hashes.verify(config.data_dir / "snapshots", config.data_dir / "hashes")
    assert not report.failed and report.checked >= len(original)

    after = fingerprint(config.data_dir / "snapshots")
    assert {name: after[name] for name in original} == original    # bytes, mtime, mode, inode
    assert all(mode == 0o444 for _, _, mode, _ in after.values())
    assert lifecycle_records(config.data_dir)[0]["new_status"] == "closed"


def test_running_again_or_after_losing_state_adds_nothing(tick, api, config, clock, monkeypatch):
    stage2_day(tick, api, monkeypatch)
    clock.elapsed = (moment("2030-01-03T00:00:30+00:00") - clock.start).total_seconds()
    records.update(config, clock)
    before = fingerprint(config.data_dir / "snapshots") | fingerprint(config.data_dir / "hashes")
    assert any(name.startswith("lifecycle/") for name in before)
    assert any(name.startswith("gaps/") for name in before)
    records.update(config, clock)
    shutil.rmtree(config.data_dir / "state")
    records.update(config, clock)
    after = fingerprint(config.data_dir / "snapshots") | fingerprint(config.data_dir / "hashes")
    assert after == before


# --- A7: hashing is independent ---

def at_midnight(config, clock):
    clock.elapsed = (moment("2030-01-03T00:00:00+00:00") - clock.start).total_seconds()
    return config.data_dir / "hashes" / "2030-01-02.sha256"


def test_the_list_is_written_when_lifecycle_always_fails(tick, api, config, clock, monkeypatch):
    stage2_day(tick, api, monkeypatch)
    monkeypatch.setattr(lifecycle, "update", lambda *a, **k: 1 / 0)
    path = at_midnight(config, clock)
    outcome = records.update(config, clock, clock.monotonic())
    assert outcome.list_written == path and outcome.errors == ["lifecycle"]
    assert outcome.gaps_caught_up


def test_the_list_is_written_after_state_is_lost(tick, api, config, clock, monkeypatch):
    stage2_day(tick, api, monkeypatch)
    shutil.rmtree(config.data_dir / "state")
    path = at_midnight(config, clock)
    assert records.update(config, clock, clock.monotonic()).list_written == path


def test_the_list_is_written_when_out_of_time(tick, api, config, clock, monkeypatch):
    stage2_day(tick, api, monkeypatch)
    path = at_midnight(config, clock)
    outcome = records.update(config, clock, started=clock.monotonic() - 1000)
    assert outcome.list_written == path
    assert not outcome.lifecycle_caught_up and not outcome.gaps_caught_up
    assert not (config.data_dir / "snapshots" / "lifecycle").exists()


# --- A11: a backlog is worked through within the budget ---

class SteppingClock(FakeClock):
    """Each reading of either clock moves time on by one second."""

    def now(self):
        self.elapsed += 1
        return super().now()

    def monotonic(self):
        self.elapsed += 1
        return self.elapsed


def backlog(data_dir):
    """300 files: a full pass every minute from 12:00, except 13:10-13:20 and 15:00-15:40."""
    start, made, number = datetime(2030, 1, 2, 12, tzinfo=timezone.utc), 0, 0
    while made < 300:
        when = start + timedelta(minutes=number)
        number += 1
        if when.strftime("%H:%M") in {f"13:{m}" for m in range(10, 21)} or \
                "15:00" <= when.strftime("%H:%M") <= "15:40":
            continue
        status = "active" if (made // 10) % 2 == 0 else "inactive"
        write_run(data_dir, when, "full", [row("KXAAA-30JAN02-T1", status, close_time=CLOSE)])
        made += 1


def test_a_backlog_is_worked_through_within_the_budget(config, tmp_path):
    whole, budgeted = replace(config, data_dir=tmp_path / "whole"), config
    backlog(whole.data_dir)
    backlog(budgeted.data_dir)
    start = datetime(2030, 1, 2, 20, tzinfo=timezone.utc)
    records.update(whole, SteppingClock(start))

    clock, rounds = SteppingClock(start), 0
    while True:
        rounds += 1
        begun = clock.monotonic()
        outcome = records.update(budgeted, clock, begun)
        assert clock.monotonic() - begun <= records.BUDGET_SECONDS + 5
        if outcome.lifecycle_caught_up and outcome.gaps_caught_up:
            break
    assert rounds > 3

    def missed(data_dir):
        return sorted((g["kind"], g.get("event_ticker"), t, g["reason"])
                      for g in gap_records(data_dir) for t in g["missed"])
    assert lifecycle_records(budgeted.data_dir) == lifecycle_records(whole.data_dir)
    assert len(lifecycle_records(whole.data_dir)) == 29
    assert missed(budgeted.data_dir) == missed(whole.data_dir)
    assert {(kind, t[11:16]) for kind, _, t, _ in missed(whole.data_dir)} >= {
        ("full", "15:00"), ("full", "15:15"), ("burst", "13:10"), ("burst", "13:20")}


# --- A12: a crash in one step affects nothing else ---

@pytest.mark.parametrize("broken", ["hashes.write_due_list", "lifecycle.update", "gaps.update"])
def test_a_crash_in_one_record_step(tick, api, config, clock, monkeypatch, broken, caplog):
    stage2_day(tick, api, monkeypatch)
    module, name = broken.split(".")
    monkeypatch.setattr({"hashes": hashes, "lifecycle": lifecycle, "gaps": gaps}[module],
                        name, lambda *a, **k: 1 / 0)
    assert tick("2030-01-03T00:00:00+00:00") == 0      # the collection's own exit code
    assert next(storage.newest_first(config.data_dir, "full")).name.startswith("20300103T0000")
    assert "ZeroDivisionError" in caplog.text
    folders = {"hashes": config.data_dir / "hashes",
               "lifecycle": config.data_dir / "snapshots" / "lifecycle",
               "gaps": config.data_dir / "snapshots" / "gaps"}
    for other, folder in folders.items():
        assert folder.exists() == (other != module), other
    monkeypatch.undo()
    monkeypatch.setattr(collector.client, "KalshiClient",
                        partial(collector.client.KalshiClient, transport=api.transport))
    tick("2030-01-03T00:01:00+00:00")
    assert all(folder.exists() for folder in folders.values())


def test_a_crash_while_collecting_still_runs_the_records(tick, api, config, clock, monkeypatch):
    stage2_day(tick, api, monkeypatch)

    def crash(*args):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(snapshot, "run_snapshot", crash)
    with pytest.raises(OSError):
        tick("2030-01-03T00:00:00+00:00")
    assert (config.data_dir / "hashes" / "2030-01-02.sha256").exists()


# --- A14: stage 2 code ignores the new folders ---

def stage2_view(config, now):
    data_dir = config.data_dir
    return {
        "newest_full": [p.name for p in storage.newest_first(data_dir, "full")],
        "newest_burst": [p.name for p in storage.newest_first(data_dir, "burst")],
        "events": state.load_events(data_dir),
        "slot_done": state.slot_done(data_dir, now, config.full_interval_minutes),
        "meta_done": snapshot._meta_done(data_dir, now),
        "vanished": snapshot._vanished(data_dir, {"KXAAA": set()}),
    }


def test_stage2_code_ignores_the_new_folders(tick, api, config, clock, monkeypatch):
    stage2_day(tick, api, monkeypatch)
    now = moment("13:47")
    before = stage2_view(config, now)
    clock.elapsed = (moment("2030-01-03T00:00:30+00:00") - clock.start).total_seconds()
    records.update(config, clock)
    for decoy in ("snapshots/lifecycle/20300102T134700Z_full.jsonl.gz",
                  "snapshots/gaps/20300102T134700Z_full.jsonl.gz",
                  "hashes/20300102T134700Z_full.jsonl.gz",
                  "snapshots/lifecycle/20300102T134700Z_meta.jsonl.gz"):
        storage.write_once(config.data_dir / decoy, b"not a snapshot")
    assert (config.data_dir / "snapshots" / "lifecycle").is_dir()
    assert (config.data_dir / "state" / "records.json").exists()
    assert stage2_view(config, now) == before


# --- the commands ---

def run_main(*args, data_dir):
    return main(["--config", CONFIG, "--data-dir", str(data_dir), *args])


def everything(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def test_read_only_commands_create_nothing(tmp_path, capsys):
    write_run(tmp_path, "12:00", "full", [row("KXAAA-30JAN02-T1")])
    storage.write_once(tmp_path / "hashes" / "2030-01-01.sha256", b"")
    before = everything(tmp_path)
    assert run_main("gaps", "--days", "10000", data_dir=tmp_path) == 0
    run_main("verify", data_dir=tmp_path)
    assert everything(tmp_path) == before
    out = capsys.readouterr().out
    assert "Gap records:" in out and "Hash lists: 1" in out


def test_verify_exit_codes(config, clock, tmp_path, capsys):
    data = replace(config, data_dir=tmp_path)
    path = write_run(tmp_path, "12:00", "full", [row("KXAAA-30JAN02-T1")])
    assert run_main("verify", data_dir=tmp_path) == 2           # no lists folder yet
    clock.elapsed = 86400
    records.update(data, clock)
    assert run_main("verify", data_dir=tmp_path) == 0
    assert "Result: OK" in capsys.readouterr().out
    make_writable_and_change(path)
    assert run_main("verify", data_dir=tmp_path) == 1
    assert f"CHANGED: 2030-01-02/{path.name}" in capsys.readouterr().out
    copy = tmp_path / "backup"
    shutil.copytree(tmp_path / "snapshots", copy)
    assert main(["--config", CONFIG, "verify", "--snapshots-dir", str(copy),
                 "--lists", str(tmp_path / "hashes")]) == 1


def test_the_records_command_lists_what_it_wrote(tmp_path, capsys, monkeypatch):
    clock = FakeClock(moment("12:30") + timedelta(seconds=5))   # early in a minute
    monkeypatch.setattr("collector.__main__.Clock", lambda: clock)
    write_run(tmp_path, "12:00", "full", [row("KXAAA-30JAN02-T1", "closed")])
    assert run_main("records", data_dir=tmp_path) == 0
    out = capsys.readouterr().out
    assert "new lifecycle files: 1\n  20300102T120000Z.jsonl.gz" in out
    assert "new hash lists: 1" in out
    assert run_main("records", data_dir=tmp_path) == 0
    assert "new lifecycle files: 0" in capsys.readouterr().out


def test_the_gaps_report(tick, api, config, clock, monkeypatch):
    stage2_day(tick, api, monkeypatch)
    clock.elapsed = (moment("15:00") - clock.start).total_seconds()
    records.update(config, clock)
    text = "\n".join(records.report(config, clock.now(), 7))
    # The stage 2 day above skipped most burst minutes and stopped at 13:46.
    assert "Gap records: 4" in text
    assert ("4 full snapshot slots missed from 2030-01-02T14:00:00Z to 2030-01-02T15:00:00Z "
            "(collector_not_running)") in text
    assert "17 burst minutes for KXAAA-30JAN02 missed from 2030-01-02T13:11:00Z" in text
    assert "Failed runs: 1" in text and "20300102T134500Z_failed.jsonl.gz (full)" in text
    assert "lifecycle checked through run 20300102T134600Z" in text
    assert "2030-01-01.sha256 present" in text
    later = "\n".join(records.report(config, moment("2030-01-03T01:00:00+00:00"), 7))
    assert "2030-01-02.sha256 NOT WRITTEN YET" in later


# --- review findings ---

def test_a_lifecycle_run_that_fails_partway_loses_no_records(config, clock, monkeypatch):
    """F1: a run that fails while writing is worked out again in full at the next tick,
    even though the gap step saves the checkpoints after it."""
    ticker = "KXAAA-30JAN02-T1"
    data = config.data_dir
    write_run(data, "12:00", "full", [row(ticker)])
    clock.elapsed = (moment("12:05") - clock.start).total_seconds()
    assert records.update(config, clock).errors == []

    write_run(data, "12:15", "full", [row(ticker, "closed")])
    clock.elapsed = (moment("12:20") - clock.start).total_seconds()

    def disk_full(*args, **kwargs):
        raise OSError(28, "No space left on device")
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_write", disk_full)
        assert records.update(config, clock).errors == ["lifecycle"]
    assert state.read_checkpoints(data)["lifecycle"]["through"] == "20300102T120000Z"

    clock.elapsed = (moment("12:21") - clock.start).total_seconds()
    assert records.update(config, clock).errors == []
    found = lifecycle_records(data)
    assert [(r["ticker"], r["old_status"], r["new_status"]) for r in found] == [
        (ticker, "active", "closed")]


def test_the_records_command_stops_before_the_next_tick(tmp_path, monkeypatch):
    """F3: `records` holds the run lock, so on the live data folder each pass must run
    out of time at second 50 of its minute, as a tick's record steps do, then let the
    next minute's tick have the lock before it carries on."""
    write_run(tmp_path, "12:00", "full", [row("KXAAA-30JAN02-T1")])
    clock = FakeClock(moment("12:30") + timedelta(seconds=5))
    monkeypatch.setattr("collector.__main__.Clock", lambda: clock)
    passes, sleeps, lock_free, tick = [], [], [], ExitStack()

    def long_replay(data_dir, checkpoint, clock_, out_of_time):
        probes = [(clock.now().strftime("%H:%M:%S"), out_of_time())]
        if not passes:            # a long replay: probe at 12:30:49 and 12:30:50
            clock.elapsed += 44
            probes.append((clock.now().strftime("%H:%M:%S"), out_of_time()))
            clock.elapsed += 1
            probes.append((clock.now().strftime("%H:%M:%S"), out_of_time()))
        passes.append(probes)
        return checkpoint, len(passes) == 2

    def sleep(seconds):
        if not sleeps:            # records waits for the next minute without the lock
            with state.run_lock(tmp_path) as locked:
                lock_free.append(locked)
        sleeps.append(seconds)
        clock.elapsed += seconds
        if len(sleeps) == 1:      # that minute's tick takes the lock at 12:31:10 ...
            assert tick.enter_context(state.run_lock(tmp_path))
        if clock.now() >= moment("12:31") + timedelta(seconds=12):
            tick.close()          # ... and lets it go at 12:31:12
    monkeypatch.setattr(lifecycle, "update", long_replay)
    monkeypatch.setattr(clock, "sleep", sleep)

    assert run_main("records", data_dir=tmp_path) == 0
    assert passes == [[("12:30:05", False), ("12:30:49", False), ("12:30:50", True)],
                      [("12:31:12", False)]]
    assert lock_free == [True]
    assert sleeps == [20, 1, 1]
    assert [(g["kind"], g["missed"], g["reason"]) for g in gap_records(tmp_path)] == [
        ("full", ["2030-01-02T12:15:00Z"], "collector_not_running")]


def spy_on_passes(monkeypatch, clock):
    """The times `records` tries to start a pass, as HH:MM:SS."""
    import collector.__main__ as cli
    tries, real = [], cli._records_pass
    def spy(config, clock_):
        tries.append(clock.now().strftime("%H:%M:%S"))
        return real(config, clock_)
    monkeypatch.setattr(cli, "_records_pass", spy)
    return tries


def test_the_records_command_waits_to_start_late_in_a_minute(tmp_path, monkeypatch):
    """PR #2 review: started at second 55, `records` would hold the lock while it reads and
    saves checkpoints and lists files, which can run past :00 and skip that tick. It waits
    until 10 s into the next minute instead."""
    write_run(tmp_path, "12:00", "full", [row("KXAAA-30JAN02-T1")])
    clock = FakeClock(moment("12:30") + timedelta(seconds=55))
    monkeypatch.setattr("collector.__main__.Clock", lambda: clock)
    tries = spy_on_passes(monkeypatch, clock)
    assert run_main("records", data_dir=tmp_path) == 0
    assert tries == ["12:31:10"]
    assert clock.sleeps == [15]


def test_the_records_command_never_takes_the_lock_after_second_50(tmp_path, monkeypatch):
    """PR #2 review: a tick that lets go of the lock at 12:31:58 is followed by the 12:32
    tick, so `records` stops trying at 12:31:50 and starts its next pass at 12:32:10."""
    write_run(tmp_path, "12:00", "full", [row("KXAAA-30JAN02-T1")])
    clock = FakeClock(moment("12:30") + timedelta(seconds=5))
    monkeypatch.setattr("collector.__main__.Clock", lambda: clock)
    calls = []

    def replay(data_dir, checkpoint, clock_, out_of_time):
        calls.append(clock.now().strftime("%H:%M:%S"))
        if len(calls) == 1:
            clock.elapsed += 45          # to 12:30:50, out of time
        return checkpoint, len(calls) >= 2
    monkeypatch.setattr(lifecycle, "update", replay)
    tries = spy_on_passes(monkeypatch, clock)
    slow_tick_ends, held = moment("12:31") + timedelta(seconds=58), []
    with ExitStack() as tick:
        def sleep(seconds):
            clock.elapsed += seconds
            if not held and clock.now() < slow_tick_ends:
                held.append(tick.enter_context(state.run_lock(tmp_path)))   # a slow tick
                assert held == [True]
            elif clock.now() >= slow_tick_ends:
                tick.close()
        monkeypatch.setattr(clock, "sleep", sleep)
        assert run_main("records", data_dir=tmp_path) == 0
    assert calls == ["12:30:05", "12:32:10"]
    assert all(int(t[-2:]) < 50 for t in tries), tries
    assert tries[0] == "12:30:05" and tries[1] == "12:31:10" and tries[-1] == "12:32:10"


def test_a_failing_step_does_not_stop_the_others_catching_up(tmp_path, monkeypatch, capsys):
    """PR #2 review: a hash list step that fails on every pass (an unreadable list, say)
    ended `records` after one pass, with lifecycle and gaps only half done."""
    write_run(tmp_path, "12:00", "full", [row("KXAAA-30JAN02-T1")])
    clock = FakeClock(moment("12:30") + timedelta(seconds=5))
    monkeypatch.setattr("collector.__main__.Clock", lambda: clock)

    def unreadable_list(data_dir, now):
        raise ValueError("cannot read 2030-01-01.sha256")
    monkeypatch.setattr(hashes, "write_due_list", unreadable_list)
    calls = []

    def replay(data_dir, checkpoint, clock_, out_of_time):
        calls.append(clock.now().strftime("%H:%M:%S"))
        if len(calls) == 1:
            clock.elapsed += 45          # to 12:30:50, out of time
        return checkpoint, len(calls) >= 2
    monkeypatch.setattr(lifecycle, "update", replay)
    assert run_main("records", data_dir=tmp_path) == 1
    assert calls == ["12:30:05", "12:31:10"]
    err = capsys.readouterr().err
    assert "failed steps: hash list" in err and "steps not caught up" not in err


def test_records_says_which_steps_are_not_caught_up(tmp_path, monkeypatch, capsys):
    """A step that fails on every pass is given up on once the others are done, and
    `records` says it isn't caught up."""
    write_run(tmp_path, "12:00", "full", [row("KXAAA-30JAN02-T1")])
    clock = FakeClock(moment("12:30") + timedelta(seconds=5))
    monkeypatch.setattr("collector.__main__.Clock", lambda: clock)

    def broken(*args):
        raise OSError("disk error")
    monkeypatch.setattr(lifecycle, "update", broken)
    assert run_main("records", data_dir=tmp_path) == 1
    err = capsys.readouterr().err
    assert "failed steps: lifecycle" in err
    assert "steps not caught up: lifecycle" in err
    assert clock.sleeps == []            # gaps caught up in the first pass


def test_the_records_command_gives_up_if_the_lock_stays_busy(tmp_path, monkeypatch, capsys):
    """If another run keeps the lock for two minutes between passes, records stops
    with exit 2 rather than wait for ever, and still lists what it wrote."""
    write_run(tmp_path, "12:00", "full", [row("KXAAA-30JAN02-T1")])
    clock = FakeClock(moment("12:30") + timedelta(seconds=5))
    monkeypatch.setattr("collector.__main__.Clock", lambda: clock)
    monkeypatch.setattr(lifecycle, "update",
                        lambda data_dir, checkpoint, clock_, out_of_time: (checkpoint, False))
    sleeps = []
    tries = spy_on_passes(monkeypatch, clock)
    with ExitStack() as other_run:
        def sleep(seconds):
            if not sleeps:        # another run takes the lock while records waits
                assert other_run.enter_context(state.run_lock(tmp_path))
            sleeps.append(seconds)
            clock.elapsed += seconds
        monkeypatch.setattr(clock, "sleep", sleep)
        assert run_main("records", data_dir=tmp_path) == 2
    # Tries each second from 12:31:10 to :49, pauses to 12:32:10, and so on; it gives
    # up 120 s after the lock was first found busy, never trying at second 50 or later.
    assert tries[:3] == ["12:30:05", "12:31:10", "12:31:11"] and tries[-1] == "12:33:10"
    assert len(tries) == 1 + 40 + 40 + 1 and all(int(t[-2:]) < 50 for t in tries)
    assert sleeps == [65] + [1] * 40 + [20] + [1] * 40 + [20]
    captured = capsys.readouterr()
    assert "the run lock stayed busy for 120 s" in captured.err
    assert "new hash lists: 1" in captured.out
