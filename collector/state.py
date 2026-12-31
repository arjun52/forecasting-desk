"""The run lock, a disposable summary of when each event closes, and the
checkpoints of the lifecycle and gap records.

state/ is not part of the dataset. If it is deleted, the next tick rebuilds it
from the snapshots. This is the only module that writes under state/.
"""

import fcntl
import json
import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from . import storage
from .clock import iso, parse_iso
from .schedule import Event, slot_start

log = logging.getLogger(__name__)

MAX_FULL_PER_SLOT = 3   # stops a lasting fault causing a full pass every minute

READ_ERRORS = (OSError, EOFError, ValueError, KeyError, TypeError, AttributeError, StopIteration)


@contextmanager
def run_lock(data_dir: Path) -> Iterator[bool]:
    """Yield True if we hold the lock, False if another run does.

    The system releases the lock when the process ends, even after a crash.
    """
    directory = data_dir / "state"
    directory.mkdir(parents=True, exist_ok=True)
    with open(directory / "run.lock", "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def slot_done(data_dir: Path, now: datetime, minutes: int) -> bool:
    """Whether the current slot needs no (further) full snapshot.

    One with a failed listing or book is retried on later ticks, up to a limit.
    Each attempt is kept as its own file.
    """
    slot = slot_start(now, minutes)
    day = storage.snapshot_path(data_dir, now, "full").parent
    attempts = [
        path for path in day.glob("[0-9]*_full.jsonl.gz")
        if slot_start(datetime.strptime(path.name.split("_")[0], "%Y%m%dT%H%M%S%z"),
                      minutes) == slot]
    return len(attempts) >= MAX_FULL_PER_SLOT or any(map(_nothing_to_retry, attempts))


def _nothing_to_retry(path: Path) -> bool:
    # Not "complete": that is also false for an odd field, which a retry can't fix.
    try:
        header = storage.read_header(path)
        return (header["book_error_count"] == 0
                and all(info["ok"] for info in header["series"].values()))
    except READ_ERRORS as exc:
        log.warning("cannot read %s, so its slot is not done: %r", path, exc)
        return False


def load_events(data_dir: Path) -> tuple[Event, ...]:
    """Events and close times, refreshed whenever there is a newer full snapshot."""
    path = data_dir / "state" / "open_events.json"
    saved = _read_state(path)
    newest = next(storage.newest_first(data_dir, "full"), None)
    if newest is not None and saved["source"] != newest.name:
        try:
            saved = refresh_events(saved["events"], newest)
        except READ_ERRORS as exc:
            log.warning("cannot read %s, keeping earlier close times: %r", newest, exc)
        else:
            _write_state(path, saved)
    return tuple(
        Event(info["series"], ticker, tuple(parse_iso(t) for t in info["close_times"]))
        for ticker, info in saved["events"].items())


def _read_state(path: Path) -> dict:
    empty = {"source": None, "events": {}}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        for info in state["events"].values():
            if (not isinstance(info["series"], str)
                    or not all(parse_iso(t) for t in info["close_times"])):
                raise ValueError("bad event entry")
        return {"source": state["source"], "events": state["events"]}
    except FileNotFoundError:
        return empty
    except READ_ERRORS as exc:
        log.warning("rebuilding unreadable state file %s: %r", path, exc)
        return empty


def refresh_events(earlier: dict, snapshot: Path) -> dict:
    """Close times by event from a full snapshot, as the scheduler uses them."""
    records = storage.read_records(snapshot)
    series_ok = {name: info["ok"] for name, info in next(records)["series"].items()}
    # If a series failed to list, what we knew about it before still stands.
    times = {ticker: (info["series"], set(info["close_times"]))
             for ticker, info in earlier.items() if series_ok.get(info["series"]) is False}
    for row in records:
        close = parse_iso(row["close_time"])
        if row["event_ticker"] and close:
            times.setdefault(row["event_ticker"], (row["series_ticker"], set()))[1].add(iso(close))
    return {"source": snapshot.name,
            "events": {ticker: {"series": series, "close_times": sorted(closes)}
                       for ticker, (series, closes) in sorted(times.items())}}


def _write_state(path: Path, state: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state), encoding="utf-8")
    os.replace(temporary, path)


def _checkpoint_path(data_dir: Path) -> Path:
    return data_dir / "state" / "records.json"


def read_checkpoints(data_dir: Path) -> dict:
    """Where the lifecycle and gap records got to. Empty if lost or unreadable,
    which makes them start again from the first snapshot."""
    path = _checkpoint_path(data_dir)
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(saved, dict):
            raise ValueError("not an object")
        return saved
    except FileNotFoundError:
        return {}
    except READ_ERRORS as exc:
        log.warning("starting the records again from the first snapshot; cannot read %s: %r",
                    path, exc)
        return {}


def save_checkpoints(data_dir: Path, checkpoints: dict) -> None:
    path = _checkpoint_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_state(path, checkpoints)
