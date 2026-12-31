"""Record when markets change status or close time, as seen across snapshots.

Snapshots are read in time order, so files collected before this module
existed are worked through the same way as new ones. Each run whose rows
show a change gets one write-once file, snapshots/lifecycle/<run time>.jsonl.gz.
"""

import logging
from collections.abc import Callable

from . import __version__, storage
from .clock import Clock, iso, parse_iso

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1
OPEN_STATUSES = {"initialized", "inactive", "active"}
CLOSED_STATUSES = {"closed", "determined", "disputed", "amended", "finalized"}
# Within one run, rows are read before the metadata file.
OBSERVED_TYPES = {"full": 0, "burst": 0, "manual": 0, "meta": 1}
READ_ERRORS = (OSError, EOFError, ValueError, KeyError, TypeError, AttributeError,
               StopIteration)


def _close(value):
    """close_time in one spelling, so a change of format alone isn't a change."""
    moment = parse_iso(value)
    return iso(moment) if moment else value


def _observations(path, run_type: str, relative: str, known: dict) -> list[dict]:
    """What one file says about each market."""
    records = storage.read_records(path)
    header = next(records)
    started = header.get("started_at")
    found = []
    for line in records:
        if run_type == "meta":
            # Metadata lists every market in each series, including ones settled
            # long ago. Only markets seen before matter here: those that settled
            # while the collector was off for longer than full snapshots keep
            # finalized markets.
            if line.get("kind") != "market" or line["market"].get("ticker") not in known:
                continue
            market = line["market"]
            found.append({
                "ticker": market["ticker"], "event_ticker": market.get("event_ticker"),
                "series_ticker": line.get("series_ticker"), "status": market.get("status"),
                "close_time": market.get("close_time"),
                "settlement_ts": market.get("settlement_ts"), "result": market.get("result"),
                "seen_at": started, "file": relative})
        else:
            found.append({
                "ticker": line["ticker"], "event_ticker": line.get("event_ticker"),
                "series_ticker": line.get("series_ticker"), "status": line.get("status"),
                "close_time": line.get("close_time"),
                "settlement_ts": line.get("settlement_ts"), "result": line.get("result"),
                # Status comes from the listing, so this is when it was seen.
                "seen_at": line.get("quote_ts") or started, "file": relative})
    return found


def _compare(seen: dict, before: dict | None) -> dict | None:
    """A lifecycle record if this sighting differs from the last one."""
    status, close = seen["status"], _close(seen["close_time"])
    if before is None:
        if status in OPEN_STATUSES:
            return None
        changed = ["first_seen"]
        old_status = old_close = last_seen = previous = None
        # Already closed or settled when first seen: no change was seen, so neither
        # the close nor the settlement was observed.
        observed_close = observed_settlement = False
    else:
        changed = [name for name, old, new in (("status", before["status"], status),
                                               ("close_time", before["close_time"], close))
                   if old != new]
        if not changed:
            return None
        old_status, old_close = before["status"], before["close_time"]
        last_seen, previous = before["seen_at"], before["file"]
        observed_close = status in CLOSED_STATUSES and not before["closed"]
        observed_settlement = status == "finalized" and not before["settled"]
    return {
        "kind": "lifecycle", "ticker": seen["ticker"], "event_ticker": seen["event_ticker"],
        "series_ticker": seen["series_ticker"], "changed": changed,
        "old_status": old_status, "new_status": status,
        "old_close_time": old_close, "new_close_time": close,
        "last_seen_before": last_seen, "first_seen_after": seen["seen_at"],
        "close_time": seen["close_time"], "settlement_ts": seen["settlement_ts"],
        "result": seen["result"],
        "observed_close": observed_close, "observed_settlement": observed_settlement,
        "previous_file": previous, "source_file": seen["file"],
    }


def _write(data_dir, stamp: str, records: list[dict], sources: list[str], clock: Clock) -> None:
    path = data_dir / "snapshots" / "lifecycle" / f"{stamp}.jsonl.gz"
    header = {"kind": "header", "schema_version": SCHEMA_VERSION, "record_type": "lifecycle",
              "collector_version": __version__, "run_started_at": iso(storage.parse_stamp(stamp)),
              "recorded_at": iso(clock.now()), "source_files": sources,
              "record_count": len(records)}
    try:
        storage.write_once(path, storage.encode_lines(map(storage.to_line, [header, *records])))
    except FileExistsError:
        # Worked out again, for example after state/ was deleted. The first
        # file stands; say so if this attempt came out differently.
        try:
            existing = list(storage.read_records(path))[1:]
        except READ_ERRORS as exc:
            existing = exc
        if existing != records:
            log.warning("kept the existing %s, which differs from the records worked out "
                        "again now", path.name)


def update(data_dir, checkpoint: dict, clock: Clock,
           out_of_time: Callable[[], bool] = lambda: False) -> tuple[dict, bool]:
    """Work through runs newer than the checkpoint. Returns (checkpoint, caught up)."""
    through = checkpoint.get("through")
    # A copy, so a run that fails partway leaves the caller's checkpoint as it was
    # and is worked out again in full. Entries are replaced, never changed in
    # place, so copying the outer dict is enough.
    markets = dict(checkpoint.get("markets", {}))
    groups: dict[str, list] = {}
    since = storage.parse_stamp(through) if through else None
    for moment, run_type, path in storage.run_files(data_dir, since):
        stamp = moment.strftime(storage.STAMP_FORMAT)
        if run_type in OBSERVED_TYPES and (through is None or stamp > through):
            groups.setdefault(stamp, []).append((OBSERVED_TYPES[run_type], run_type, path))

    for stamp, files in sorted(groups.items()):
        if out_of_time():
            return {"through": through, "markets": markets}, False
        records, sources = [], []
        for _, run_type, path in sorted(files, key=lambda item: (item[0], item[2].name)):
            relative = f"{path.parent.name}/{path.name}"
            try:
                seen_rows = _observations(path, run_type, relative, markets)
            except READ_ERRORS as exc:
                log.warning("lifecycle: skipping unreadable %s: %r", relative, exc)
                continue
            sources.append(relative)
            for seen in seen_rows:
                before = markets.get(seen["ticker"])
                record = _compare(seen, before)
                if record:
                    records.append(record)
                markets[seen["ticker"]] = {
                    "status": seen["status"], "close_time": _close(seen["close_time"]),
                    "seen_at": seen["seen_at"], "file": seen["file"],
                    "closed": bool((before or {}).get("closed")
                                   or seen["status"] in CLOSED_STATUSES),
                    "settled": bool((before or {}).get("settled")
                                    or seen["status"] == "finalized"),
                }
        if records:
            _write(data_dir, stamp, records, sources, clock)
        through = stamp
    return {"through": through, "markets": markets}, True


def is_valid(checkpoint) -> bool:
    """Whether a saved checkpoint can be trusted; if not, start again."""
    if not isinstance(checkpoint, dict) or not checkpoint:
        return False
    through, markets = checkpoint.get("through"), checkpoint.get("markets")
    if not (through is None or (isinstance(through, str) and storage.parse_stamp(through))):
        return False
    keys = {"status", "close_time", "seen_at", "file", "closed", "settled"}
    return isinstance(markets, dict) and all(
        isinstance(info, dict) and info.keys() == keys for info in markets.values())


def describe(record: dict) -> str:
    """One line for people reading the records."""
    what = ", ".join(record["changed"])
    close = (f" close {record['old_close_time']} -> {record['new_close_time']}"
             if "close_time" in record["changed"] else "")
    flags = "".join(f" [{flag}]" for flag in ("observed_close", "observed_settlement")
                    if record[flag])
    return (f"{record['ticker']}: {what}: {record['old_status']} -> {record['new_status']}"
            f"{close}; between {record['last_seen_before']} and {record['first_seen_after']}"
            f"{flags}")
