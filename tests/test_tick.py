import json
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timezone
from functools import partial

import httpx
import pytest
from conftest import REPO
from fake_kalshi import market
from stage2_files import gap_records

import collector.client
from collector import storage
from collector.__main__ import _tick, main
from collector.state import load_events, run_lock

CLOSE = "2030-01-02T13:29:00Z"   # the fake clock starts at 12:07:30 that day


@pytest.fixture
def tick(config, clock, api, monkeypatch):
    monkeypatch.setattr(collector.client, "KalshiClient",
                        partial(collector.client.KalshiClient, transport=api.transport))

    def go(when=None):
        """Run one tick, optionally at a time of day; return its new file names."""
        if when:
            hour, minute = map(int, when.split(":"))
            target = datetime(2030, 1, 2, hour, minute, tzinfo=timezone.utc)
            assert target >= clock.now()
            clock.elapsed = (target - clock.start).total_seconds()
        before = names(config)
        go.code = _tick(config, clock)
        return sorted(names(config) - before)
    return go


def names(config):
    return {p.name for p in (config.data_dir / "snapshots").rglob("*.gz") if "_meta" not in p.name}


def newest(config, kind):
    return next(storage.newest_first(config.data_dir, kind))


def closing_soon(api, status="active"):
    api.series["KXAAA"] = [market("KXAAA-30JAN02-T1", status=status, close_time=CLOSE)]


def test_one_full_snapshot_per_slot(tick, config, api):
    first, = tick()
    assert first.endswith("_full.jsonl.gz")
    content = newest(config, "full").read_bytes()
    sent = len(api.requests)
    assert tick() == [] and tick("12:14") == []
    assert len(api.requests) == sent                # nothing due, so no network call
    assert newest(config, "full").read_bytes() == content
    assert tick("12:15") == ["20300102T121500Z_full.jsonl.gz"]


def test_the_current_slot_is_caught_after_downtime(tick):
    tick()
    assert tick("15:52") == ["20300102T155200Z_full.jsonl.gz"]
    assert tick("15:53") == []


def test_a_failed_full_pass_is_retried_next_minute(tick, api):
    api.hooks.append(lambda request: httpx.Response(400))
    assert tick("12:15")[0].endswith("_failed.jsonl.gz") and tick.code == 2
    api.hooks.clear()
    assert tick("12:16")[0].endswith("_full.jsonl.gz") and tick.code == 0


def break_series(api, series="KXAAA"):
    api.hooks.append(lambda r: httpx.Response(400)
                     if r.url.params.get("series_ticker") == series else None)


def test_a_partly_failed_full_pass_is_retried_next_minute(tick, api, config):
    break_series(api)
    tick("12:15")
    partial_file = newest(config, "full")
    content = partial_file.read_bytes()
    assert storage.read_header(partial_file)["series"]["KXAAA"]["ok"] is False
    api.hooks.clear()
    assert tick("12:16") == ["20300102T121600Z_full.jsonl.gz"] and tick.code == 0
    assert storage.read_header(newest(config, "full"))["complete"] is True
    assert partial_file.read_bytes() == content     # kept, not replaced
    assert tick("12:17") == []


def test_failed_books_are_retried(tick, api):
    api.hooks.append(lambda r: httpx.Response(400)
                     if r.url.path.endswith("/orderbooks") else None)
    tick("12:15")
    api.hooks.clear()
    assert tick("12:16") == ["20300102T121600Z_full.jsonl.gz"]
    assert tick("12:17") == []


def test_retries_stop_at_the_limit_and_start_again_next_slot(tick, api):
    break_series(api)
    made = [len(tick(f"12:{minute}")) for minute in range(15, 31)]
    assert made == [1, 1, 1] + [0] * 12 + [1]


def test_an_odd_field_is_not_retried(tick, api):
    api.series["KXAAA"] = [market("KXAAA-30JAN03-T1", volume_fp=None)]
    tick("12:15")
    assert tick.code == 1 and tick("12:16") == []


@pytest.mark.parametrize("status", ["active", "inactive", "closed"])
def test_bursts_fetch_only_the_closing_event(tick, api, config, status):
    closing_soon(api, status)
    tick("12:45")
    assert tick("12:58") == []
    api.requests.clear()
    assert tick("12:59") == ["20300102T125900Z_burst.jsonl.gz"]
    listing, = api.calls("/markets")
    assert listing.url.params["event_ticker"] == "KXAAA-30JAN02"
    assert "status" not in listing.url.params and "series_ticker" not in listing.url.params
    header, row = storage.read_records(newest(config, "burst"))
    assert header["complete"] is True and header["series"] == {} and header["warnings"] == []
    assert header["events"]["KXAAA-30JAN02"]["series_ticker"] == "KXAAA"
    assert header["scheduled_slot"] == "2030-01-02T12:59:00Z"
    assert row["series_ticker"] == "KXAAA" and row["status"] == status and row["yes_bid"]


def test_a_whole_window_has_a_snapshot_every_minute(tick, api):
    closing_soon(api)
    tick("12:45")
    kinds = []
    for minute in range(59, 96):    # 12:59 to 13:35
        new = tick(f"{12 + minute // 60}:{minute % 60:02d}")
        kinds.append(new[0].split("_")[1].split(".")[0] if new else None)
    assert kinds[-1] is None and None not in kinds[:-1]
    assert kinds.count("full") == 3     # 13:00, 13:15 and 13:30
    assert kinds.count("burst") == 33


def test_a_three_hour_window_is_collected_and_checked(tick, api, config, clock):
    """With the shipped 180-minute window, a 13:29 close is due from 10:29, so every
    tick from the clock's start is a burst. Each header records the window, and the
    gap step checks the minutes it made due: here 12:11 to 12:14, when no tick ran."""
    wide = replace(config, burst_before_minutes=180)
    closing_soon(api)

    def run_at(when):
        hour, minute = map(int, when.split(":"))
        clock.elapsed = (datetime(2030, 1, 2, hour, minute, tzinfo=timezone.utc)
                         - clock.start).total_seconds()
        before = names(wide)
        _tick(wide, clock)
        return sorted(names(wide) - before)

    assert run_at("12:08") == ["20300102T120800Z_full.jsonl.gz"]
    assert run_at("12:09") == ["20300102T120900Z_burst.jsonl.gz"]
    assert run_at("12:10") == ["20300102T121000Z_burst.jsonl.gz"]
    assert run_at("12:15") == ["20300102T121500Z_full.jsonl.gz"]
    assert run_at("12:16") == ["20300102T121600Z_burst.jsonl.gz"]
    for kind in ("full", "burst"):
        header = storage.read_header(newest(wide, kind))
        assert (header["burst_before_minutes"], header["burst_after_minutes"]) == (180, 5)
    gap, = gap_records(wide.data_dir)
    assert (gap["kind"], gap["event_ticker"], gap["reason"]) == (
        "burst", "KXAAA-30JAN02", "collector_not_running")
    assert gap["missed"] == [f"2030-01-02T12:{m}:00Z" for m in range(11, 15)]


def test_a_failed_burst_is_recorded(tick, api, config):
    closing_soon(api)
    tick("12:45")
    api.hooks.append(lambda request: httpx.Response(400))
    assert tick("12:59") == ["20300102T125900Z_failed.jsonl.gz"]
    assert storage.read_header(newest(config, "failed"))["requested_type"] == "burst"


# --- state ---

@pytest.mark.parametrize("damage", [
    None, "", "[]", '{"source": 1}',
    '{"source": "x", "events": {"E": {"series": "S", "close_times": ["soon"]}}}'])
def test_lost_or_damaged_state_is_rebuilt(tick, api, config, damage):
    closing_soon(api)
    tick("12:45")
    tick("12:46")
    path = config.data_dir / "state" / "open_events.json"
    good = path.read_text()
    path.unlink() if damage is None else path.write_text(damage)
    assert tick("12:59")[0].endswith("_burst.jsonl.gz")
    assert json.loads(path.read_text()) == json.loads(good)


def test_close_times_follow_the_newest_full_snapshot(tick, api, config):
    closing_soon(api)
    tick("12:15")
    api.series["KXAAA"][0]["close_time"] = "2030-01-02T20:00:00Z"
    tick("12:45")
    assert tick("12:59") == []


def test_close_times_survive_a_failed_series_listing(tick, api):
    closing_soon(api)
    tick("12:15")
    tick("12:16")
    break_series(api)
    for when in ("12:45", "12:46", "12:47"):    # until the retries run out
        tick(when)
        assert tick.code == 1
    assert tick("12:59")[0].endswith("_burst.jsonl.gz")


def test_an_unreadable_snapshot_does_not_stop_ticks(tick, api, config):
    closing_soon(api)
    tick("12:15")
    known = load_events(config.data_dir)
    storage.write_once(newest(config, "full").with_name("20300102T124500Z_full.jsonl.gz"), b"junk")
    assert load_events(config.data_dir) == known
    assert tick("12:46") == ["20300102T124600Z_full.jsonl.gz"]
    assert tick("12:59")[0].endswith("_burst.jsonl.gz")


# --- process behaviour ---

def test_overlapping_runs_are_skipped(tick, config, api):
    with run_lock(config.data_dir) as locked:
        assert locked
        assert tick() == [] and tick.code == 0 and api.requests == []
    assert len(tick()) == 1


def test_a_manual_snapshot_waits_its_turn(tmp_path, capsys):
    with run_lock(tmp_path):
        assert main(["--config", str(REPO / "config" / "collector.toml"),
                     "--data-dir", str(tmp_path), "snapshot"]) == 2
    assert "another run" in capsys.readouterr().err
    assert not (tmp_path / "snapshots").exists()


def test_the_http_library_is_not_loaded_until_needed():
    code = "import sys, collector.__main__; sys.exit('httpx' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], cwd=REPO).returncode == 0


def test_a_crash_is_not_reported_as_an_incomplete_save(tmp_path, monkeypatch, caplog):
    def full_disk(*args):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr("collector.snapshot.run_snapshot", full_disk)
    assert main(["--config", str(REPO / "config" / "collector.toml"),
                 "--data-dir", str(tmp_path), "tick"]) == 2
    assert "No space left" in caplog.text
