"""The record steps run after each tick: hash list, lifecycle, gaps.

Each step is separate: an error in one is logged and retried at the next
tick, and never stops the others or the collection. The hash list uses no
state and no time budget. Lifecycle and gaps stop when the tick's budget runs
out and carry on at the next tick. This module writes no files itself: the
steps write through storage.write_once and the checkpoints through state.py.
"""

import json
import logging
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from . import gaps, hashes, lifecycle, state, storage
from .clock import Clock, iso, parse_iso
from .config import Config

log = logging.getLogger(__name__)

BUDGET_SECONDS = 50   # from the start of the tick; the next tick starts at 60


@dataclass
class Outcome:
    list_written: Path | None = None
    lifecycle_caught_up: bool = False
    gaps_caught_up: bool = False
    errors: list[str] = field(default_factory=list)


def _checkpoint(checkpoints: dict, name: str, is_valid) -> dict:
    saved = checkpoints.get(name)
    if saved and not is_valid(saved):
        log.warning("%s checkpoint is unreadable; starting again from the first snapshot", name)
        return {}
    return saved or {}


def update(config: Config, clock: Clock, started: float | None = None) -> Outcome:
    """Run the three steps. With started (a monotonic time), stop the
    lifecycle and gap steps BUDGET_SECONDS after it."""
    def out_of_time() -> bool:
        return started is not None and clock.monotonic() >= started + BUDGET_SECONDS

    outcome = Outcome()
    data_dir = config.data_dir
    try:
        outcome.list_written = hashes.write_due_list(data_dir, clock.now())
    except Exception:
        log.exception("hash list step failed; it will be tried again at the next tick")
        outcome.errors.append("hash list")

    checkpoints = state.read_checkpoints(data_dir)
    try:
        saved = _checkpoint(checkpoints, "lifecycle", lifecycle.is_valid)
        checkpoints["lifecycle"], outcome.lifecycle_caught_up = lifecycle.update(
            data_dir, saved, clock, out_of_time)
        state.save_checkpoints(data_dir, checkpoints)
    except Exception:
        log.exception("lifecycle step failed; it will be tried again at the next tick")
        outcome.errors.append("lifecycle")

    try:
        saved = _checkpoint(checkpoints, "gaps", gaps.is_valid)
        checkpoints["gaps"], outcome.gaps_caught_up = gaps.update(
            data_dir, saved, clock, config.full_interval_minutes,
            (config.burst_before_minutes, config.burst_after_minutes), out_of_time)
        state.save_checkpoints(data_dir, checkpoints)
    except Exception:
        log.exception("gap step failed; it will be tried again at the next tick")
        outcome.errors.append("gaps")
    return outcome


# --- the read-only report for `python -m collector gaps` ---

def _merged(found: list[dict]) -> list[dict]:
    """Gap records next to each other with the same kind, event and reason, as one."""
    merged = []
    for gap in sorted(found, key=lambda g: (g["kind"], g.get("event_ticker") or "", g["start"])):
        last = merged[-1] if merged else None
        if last and (last["kind"], last.get("event_ticker"), last["reason"], last["end"]) == (
                gap["kind"], gap.get("event_ticker"), gap["reason"], gap["start"]):
            last["missed"] = last["missed"] + gap["missed"]
            last["end"] = gap["end"]
        else:
            merged.append(dict(gap))
    return sorted(merged, key=lambda g: g["start"])


def report(config: Config, now: datetime, days: int) -> list[str]:
    """Gaps, partial and failed runs, rate limits and record backlog. Reads only."""
    data_dir = config.data_dir
    since = now - timedelta(days=days)
    lines = [f"Since {iso(since)} ({days} days), as of {iso(now)}", ""]

    found = []
    for path in sorted((data_dir / "snapshots" / "gaps").glob("*_gap.json")):
        try:
            found += json.loads(path.read_text(encoding="utf-8"))["gaps"]
        except (OSError, ValueError, KeyError) as exc:
            lines.append(f"cannot read {path.name}: {exc!r}")
    recent = [g for g in _merged(found) if parse_iso(g["end"]) >= since]
    lines.append(f"Gap records: {len(recent)}")
    lines += [f"  {gaps.describe(gap)}" for gap in recent]

    partial, failed, limited = [], [], Counter()
    for moment, run_type, path in storage.run_files(data_dir, since=since):
        if moment < since or run_type == "meta":
            continue
        try:
            header = storage.read_header(path)
        except (OSError, EOFError, ValueError, StopIteration) as exc:
            partial.append(f"  {path.name}: unreadable: {exc!r}")
            continue
        limited[moment.date().isoformat()] += len(header.get("rate_limit_events") or [])
        if run_type == "failed":
            failed.append(f"  {path.name} ({header.get('requested_type')}): "
                          f"{'; '.join(header.get('errors') or [])[:200]}")
        elif not header.get("complete", True):
            listing = {**(header.get("series") or {}), **(header.get("events") or {})}
            bad = sorted(name for name, info in listing.items() if not info.get("ok"))
            partial.append(f"  {path.name}: failed listings {bad or 'none'}, "
                           f"{header.get('book_error_count', 0)} book errors, "
                           f"missing {header.get('missing') or 'none'}, "
                           f"{len(header.get('errors') or [])} errors")
    lines += ["", f"Partial runs: {len(partial)}", *partial]
    lines += ["", f"Failed runs: {len(failed)}", *failed]
    lines += ["", "Rate-limit (429) responses per day:"]
    lines += [f"  {day}: {count}" for day, count in sorted(limited.items())] or ["  none"]

    checkpoints = state.read_checkpoints(data_dir)
    newest = storage.run_files(data_dir, since=now - timedelta(days=1))
    newest_stamp = newest[-1][2].name.split("_")[0] if newest else None
    through = (checkpoints.get("lifecycle") or {}).get("through")
    gaps_through = (checkpoints.get("gaps") or {}).get("minutes_through")
    lists = hashes.read_lists(data_dir / "hashes").names
    due = f"{hashes.list_day(now).isoformat()}.sha256"
    lines += ["", "Records:",
              f"  lifecycle checked through run {through or 'none yet'}"
              f" (newest run {newest_stamp or 'none'})",
              f"  gaps checked through {gaps_through or 'none yet'}",
              f"  hash lists: {len(lists)}, newest {lists[-1] if lists else 'none'}; "
              f"{due} {'present' if due in lists else 'NOT WRITTEN YET'}"]
    return lines


def recent_files(data_dir: Path) -> dict[str, set[str]]:
    """Lifecycle, gap and hash list file names, to show what a run added."""
    found = defaultdict(set)
    for kind, folder, pattern in (("lifecycle", data_dir / "snapshots" / "lifecycle", "*.gz"),
                                  ("gaps", data_dir / "snapshots" / "gaps", "*.json"),
                                  ("hash lists", data_dir / "hashes", "*.sha256")):
        if folder.is_dir():
            found[kind] = {path.name for path in folder.glob(pattern)}
    return found
