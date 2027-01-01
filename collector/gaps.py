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
# The burst window (minutes before and after a close) of every snapshot whose
# header predates the burst_before_minutes and burst_after_minutes fields.
OLD_WINDOW = (30, 5)
CHECKPOINT_KEYS = {"slots_through", "minutes_through", "events"}


def _header(path) -> dict | None:
    try:
        return storage.read_header(path)
    except READ_ERRORS as exc:
        log.warning("gaps: cannot read %s: %r", path.name, exc)
        return None


def _valid_window(window) -> bool:
    return (isinstance(window, (list, tuple)) and len(window) == 2
            and all(type(n) is int and n >= 0 for n in window))


def _window(path, current: tuple) -> tuple:
    """The burst window a full snapshot ran with, as its header records it.

    A header without the fields predates them, so it used OLD_WINDOW. If the
    header can't be read or holds something else, the current window stands.
    """
    try:
        header = storage.read_header(path)
        if "burst_before_minutes" not in header and "burst_after_minutes" not in header:
            return OLD_WINDOW
        window = (header.get("burst_before_minutes"), header.get("burst_after_minutes"))
    except READ_ERRORS as exc:
        log.warning("gaps: cannot read %s, keeping burst window %s: %r", path.name, current, exc)
        return current
    if not _valid_window(window):
        log.warning("gaps: %s has an unreadable burst window %r, keeping %s",
                    path.name, window, current)
        return current
    return window


class _Attempts:
    """Which slots and minutes have files, and which only have failures.

    Full files are known from their names. Burst and failed headers are read
    only when a slot or minute is checked, once each, so the reading happens
    inside the budgeted minute loop rather than all at once.
    """

    def __init__(self, runs, interval: int):
        self.full_slots, self.full_minutes = set(), set()
        self._paths = defaultdict(lambda: defaultdict(list))   # type -> minute -> paths
        self._failed_minutes_in_slot = defaultdict(list)
        self._burst_read, self._failed_read = {}, {}
        for moment, run_type, path in runs:
            minute = slot_start(moment, 1)
            if run_type == "full":
                self.full_slots.add(slot_start(moment, interval))
                self.full_minutes.add(minute)
            elif run_type in ("burst", "failed"):
                if run_type == "failed" and not self._paths["failed"][minute]:
                    self._failed_minutes_in_slot[slot_start(moment, interval)].append(minute)
                self._paths[run_type][minute].append(path)

    def burst_events(self, minute) -> set:
        """Events a burst file in this minute saved."""
        if minute not in self._burst_read:
            found = set()
            for path in self._paths["burst"].get(minute, ()):
                found |= set((_header(path) or {}).get("events") or {})
            self._burst_read[minute] = found
        return self._burst_read[minute]

    def _failed(self, minute) -> tuple[bool, set]:
        """(a full run failed, events a failed burst asked for) in this minute."""
        if minute not in self._failed_read:
            full, events = False, set()
            for path in self._paths["failed"].get(minute, ()):
                header = _header(path) or {}
                if header.get("requested_type") == "full":
                    full = True
                elif header.get("requested_type") == "burst":
                    events |= set(header.get("events") or {})
            self._failed_read[minute] = (full, events)
        return self._failed_read[minute]

    def full_failed_in_slot(self, slot) -> bool:
        return any(self._failed(minute)[0] for minute in self._failed_minutes_in_slot[slot])

    def failed_at(self, minute, event) -> bool:
        full, events = self._failed(minute)
        return full or event in events


def is_valid(checkpoint) -> bool:
    # "window" is missing from checkpoints saved before it was added; those
    # were all worked out with OLD_WINDOW.
    if not isinstance(checkpoint, dict) or checkpoint.keys() not in (
            CHECKPOINT_KEYS, CHECKPOINT_KEYS | {"window"}):
        return False
    if "window" in checkpoint and not _valid_window(checkpoint["window"]):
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


def update(data_dir, checkpoint: dict, clock: Clock, interval: int,
           out_of_time: Callable[[], bool] = lambda: False) -> tuple[dict, bool]:
    """Check finished slots and minutes since the checkpoint. Returns (checkpoint, caught up).

    The burst window for each minute comes from the newest full snapshot before
    it, like its close times, not from the current config.
    """
    if out_of_time():
        return checkpoint, False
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
            reason = ("api_failure" if attempts.full_failed_in_slot(slot)
                      else "collector_not_running")
            missed.append(("full", None, None, slot, reason))
        slot += timedelta(minutes=interval)
    slots_through = max(slots_from, last_slot)

    # Burst minutes: the events and burst window the scheduler would have had
    # then, from the full snapshots before each minute.
    events = checkpoint["events"]
    windows = _windows(events)
    window = tuple(checkpoint.get("window", OLD_WINDOW))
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
            window = _window(pending[0][1], window)
            pending.pop(0)
        checked += 1
        expected = {(event, series) for event, series, close in windows
                    if in_burst(minute, close, *window)}
        for event, series in sorted(expected):
            if minute in attempts.full_minutes or event in attempts.burst_events(minute):
                continue
            missed.append(("burst", event, series, minute,
                           "api_failure" if attempts.failed_at(minute, event)
                           else "collector_not_running"))
        minute += MINUTE

    _record(data_dir, missed, interval, clock)
    return {"slots_through": iso(slots_through), "minutes_through": iso(minute),
            "events": events, "window": list(window)}, done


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
