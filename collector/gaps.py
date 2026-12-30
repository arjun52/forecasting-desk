"""Find full-snapshot slots and burst minutes that have no file, and record them.

Gaps are written to disk as they are found, in write-once files
snapshots/gaps/<detected at>_gap.json. Missing data is never filled in.

Reasons, judged only from what is on disk:
- api_failure: a run was attempted then and saved a _failed file.
- collector_not_running: no attempt is on disk. The server may have been
  off, the timer stopped, the tick skipped or crashed before writing.
"""

import json
import logging
from collections import defaultdict
from collections.abc import Callable
from datetime import timedelta

from . import __version__, storage
from .clock import Clock, iso, parse_iso
from .schedule import in_burst, slot_start
from .state import READ_ERRORS, refresh_events

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1
MINUTE = timedelta(minutes=1)
CHECK_TIME_EVERY_MINUTES = 500


def _header(path) -> dict | None:
    try:
        return storage.read_header(path)
    except READ_ERRORS as exc:
        log.warning("gaps: cannot read %s: %r", path.name, exc)
        return None


class _Attempts:
    """Which slots and minutes have files, and which only have failures."""

    def __init__(self, runs, interval: int):
        self.full_slots, self.full_minutes = set(), set()
        self.failed_slots, self.failed_minutes = set(), set()
        self.burst_events = defaultdict(set)
        self.failed_burst_events = defaultdict(set)
        for moment, run_type, path in runs:
            minute = slot_start(moment, 1)
            if run_type == "full":
                self.full_slots.add(slot_start(moment, interval))
                self.full_minutes.add(minute)
            elif run_type == "burst":
                header = _header(path)
                if header:
                    self.burst_events[minute] |= set(header.get("events") or {})
            elif run_type == "failed":
                header = _header(path) or {}
                if header.get("requested_type") == "full":
                    self.failed_slots.add(slot_start(moment, interval))
                    self.failed_minutes.add(minute)
                elif header.get("requested_type") == "burst":
                    self.failed_burst_events[minute] |= set(header.get("events") or {})


def is_valid(checkpoint) -> bool:
    if not isinstance(checkpoint, dict) or checkpoint.keys() != {
            "slots_through", "minutes_through", "events"}:
        return False
    events = checkpoint["events"]
    return (parse_iso(checkpoint["slots_through"]) is not None
            and parse_iso(checkpoint["minutes_through"]) is not None
            and isinstance(events, dict)
            and all(isinstance(info, dict) and isinstance(info.get("series"), str)
                    and isinstance(info.get("close_times"), list)
                    and all(parse_iso(t) for t in info["close_times"])
                    for info in events.values()))


def _windows(events: dict) -> list[tuple]:
    return [(event, info["series"], parse_iso(close))
            for event, info in sorted(events.items()) for close in info["close_times"]]


def update(data_dir, checkpoint: dict, clock: Clock, interval: int, before: int, after: int,
           out_of_time: Callable[[], bool] = lambda: False) -> tuple[dict, bool]:
    """Check finished slots and minutes since the checkpoint. Returns (checkpoint, caught up)."""
    now = clock.now()
    if not is_valid(checkpoint):
        fulls = [moment for moment, run_type, _ in storage.run_files(data_dir)
                 if run_type == "full"]
        if not fulls:
            return {}, True          # nothing to compare with until the first full snapshot
        checkpoint = {"slots_through": iso(slot_start(fulls[0], interval)),
                      "minutes_through": iso(slot_start(fulls[0], 1)), "events": {}}
    slots_from = parse_iso(checkpoint["slots_through"])
    minutes_from = parse_iso(checkpoint["minutes_through"])
    earliest = min(slots_from, minutes_from - MINUTE)
    runs = [run for run in storage.run_files(data_dir, since=earliest) if run[0] >= earliest]
    attempts = _Attempts(runs, interval)
    missed = []   # (kind, event, series, time, reason)

    # Full snapshots: every finished slot.
    slot, last_slot = slots_from, slot_start(now, interval)
    while slot < last_slot:
        if slot not in attempts.full_slots:
            reason = "api_failure" if slot in attempts.failed_slots else "collector_not_running"
            missed.append(("full", None, None, slot, reason))
        slot += timedelta(minutes=interval)
    slots_through = max(slots_from, last_slot)

    # Burst minutes: the events the scheduler would have known about then,
    # from the full snapshots before each minute.
    events = checkpoint["events"]
    windows = _windows(events)
    # Before checking minute m, every full snapshot that started before m is
    # read. At the start of each loop, those from the minute before m are still
    # unread, so that is where a later call picks up.
    pending = [(moment, path) for moment, run_type, path in runs
               if run_type == "full" and moment >= minutes_from - MINUTE]
    minute, last_minute, done = minutes_from, slot_start(now, 1), True
    checked = 0
    while minute < last_minute:
        due = pending and pending[0][0] < minute
        if (due or (checked and checked % CHECK_TIME_EVERY_MINUTES == 0)) and out_of_time():
            done = False
            break
        while pending and pending[0][0] < minute:
            try:
                events = refresh_events(events, pending[0][1])["events"]
            except READ_ERRORS as exc:
                log.warning("gaps: cannot read %s, keeping earlier close times: %r",
                            pending[0][1].name, exc)
            windows = _windows(events)
            pending.pop(0)
        checked += 1
        expected = {(event, series) for event, series, close in windows
                    if in_burst(minute, close, before, after)}
        for event, series in sorted(expected):
            if minute in attempts.full_minutes or event in attempts.burst_events[minute]:
                continue
            failed = (minute in attempts.failed_minutes
                      or event in attempts.failed_burst_events[minute])
            missed.append(("burst", event, series, minute,
                           "api_failure" if failed else "collector_not_running"))
        minute += MINUTE

    _record(data_dir, missed, interval, clock)
    return {"slots_through": iso(slots_through), "minutes_through": iso(minute),
            "events": events}, done


def recorded(data_dir) -> set[tuple]:
    """(kind, event, time) for every slot and minute already in a gap file."""
    found = set()
    for path in sorted((data_dir / "snapshots" / "gaps").glob("*_gap.json")):
        try:
            for gap in json.loads(path.read_text(encoding="utf-8"))["gaps"]:
                found |= {(gap["kind"], gap.get("event_ticker"), t) for t in gap["missed"]}
        except READ_ERRORS as exc:
            log.warning("gaps: cannot read %s: %r", path.name, exc)
    return found


def _record(data_dir, missed: list[tuple], interval: int, clock: Clock) -> None:
    if not missed:
        return
    already = recorded(data_dir)
    new = [item for item in missed if (item[0], item[1], iso(item[3])) not in already]
    if not new:
        return
    gaps = []
    for kind, event, series, moment, reason in sorted(
            new, key=lambda item: (item[0], item[1] or "", item[3])):
        step = timedelta(minutes=interval) if kind == "full" else MINUTE
        last = gaps[-1] if gaps else None
        if (last and (last["kind"], last.get("event_ticker"), last["reason"]) == (
                kind, event, reason) and parse_iso(last["end"]) == moment):
            last["missed"].append(iso(moment))
            last["end"] = iso(moment + step)
            continue
        gap = {"kind": kind, "start": iso(moment), "end": iso(moment + step),
               "missed": [iso(moment)], "reason": reason}
        if kind == "burst":
            gap = {"kind": kind, "event_ticker": event, "series_ticker": series} | gap
        gaps.append(gap)
    detected = clock.now()
    content = {"schema_version": SCHEMA_VERSION, "record_type": "gaps",
               "collector_version": __version__, "detected_at": iso(detected), "gaps": gaps}
    path = (data_dir / "snapshots" / "gaps"
            / f"{detected.strftime(storage.STAMP_FORMAT)}_gap.json")
    storage.write_once(path, (json.dumps(content, indent=1) + "\n").encode("utf-8"))
    for gap in gaps:
        log.warning("gap recorded: %s", describe(gap))


def describe(gap: dict) -> str:
    what = f"burst minutes for {gap['event_ticker']}" if gap["kind"] == "burst" else (
        "full snapshot slots")
    return (f"{len(gap['missed'])} {what} missed from {gap['start']} to {gap['end']} "
            f"({gap['reason']})")
