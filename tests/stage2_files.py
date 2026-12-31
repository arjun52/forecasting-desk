"""Made-up files in the layout stage 2 writes (schema version 1).

Stage 3 must read files collected before it existed, so these are built by
hand rather than by the current code. Contains no real market data.
"""

import hashlib
import json
import os
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

from collector import storage

DAY = "2030-01-02"
CLOSE = "2030-01-02T13:29:00Z"


def at(when: str) -> datetime:
    """'12:15' or '12:15:30' on the test day, or a full ISO time."""
    if "T" in when:
        return datetime.fromisoformat(when).astimezone(timezone.utc)
    parts = [int(part) for part in when.split(":")] + [0]
    return datetime(2030, 1, 2, parts[0], parts[1], parts[2], tzinfo=timezone.utc)


def iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def row(ticker: str, status: str = "active", close_time: str = CLOSE, **changes) -> dict:
    """One market row, with every field stage 2 writes."""
    base = {
        "ticker": ticker, "event_ticker": ticker.rsplit("-", 1)[0],
        "series_ticker": ticker.split("-")[0], "status": status, "result": "",
        "strike_type": "greater", "floor_strike": 1.5, "cap_strike": None,
        "quote_ts": None, "quote_api_date": None, "snapshot_ts": None, "book_api_date": None,
        "created_time": "2030-01-01T00:00:00Z", "updated_time": "2030-01-01T00:00:01Z",
        "open_time": "2030-01-01T01:00:00Z", "close_time": close_time,
        "latest_expiration_time": "2030-01-10T15:00:00Z",
        "expected_expiration_time": None, "occurrence_datetime": None, "settlement_ts": None,
        "yes_bid": "0.4000", "yes_ask": "0.4500",
        "listing_yes_bid": "0.4000", "listing_yes_ask": "0.4500", "last_price": "0.4200",
        "volume": "126.01", "volume_24h": "3.00", "open_interest": "99.50",
        "yes_bids": [["0.4000", "10.00"]], "no_bids": [["0.5500", "5.25"]],
        "yes_level_count": 1, "no_level_count": 1,
    }
    return base | changes


def header(run_type: str, started: datetime, *, requested: str | None = None,
           series: dict | None = None, events: dict | None = None, row_count: int = 0,
           complete: bool = True, **changes) -> dict:
    requested = requested or run_type
    slot = None
    if requested == "full":
        slot = started.replace(minute=started.minute - started.minute % 15, second=0)
    elif requested == "burst":
        slot = started.replace(second=0)
    base = {
        "kind": "header", "schema_version": 1, "collector_version": "0.1.0",
        "run_type": run_type, "requested_type": requested,
        "started_at": iso(started), "finished_at": iso(started + timedelta(seconds=20)),
        "scheduled_slot": iso(slot) if slot else None, "complete": complete,
        "exchange_status": {"exchange_active": True, "trading_active": True},
        "disk": {"total_bytes": 100, "used_bytes": 10, "free_bytes": 90},
        "clock_offset_seconds": 0.1, "requests_sent": 4, "row_count": row_count,
        "book_error_count": 0, "series": series or {}, "events": events or {},
        "missing": [], "errors": [], "warnings": [], "rate_limit_events": [],
    }
    return base | changes


def _info(ok: bool, count: int) -> dict:
    return {"ok": ok, "pages": 1 if ok else 0, "markets_listed": count, "rows": count,
            "active": count, "errors": [] if ok else ["rejected on GET /markets: HTTP 400"]}


def write_run(data_dir: Path, when: str | datetime, run_type: str = "full", rows=(),
              *, failed_series=(), requested: str | None = None, **changes) -> Path:
    """A full, burst, manual or failed file, written as stage 2 writes it."""
    started = at(when) if isinstance(when, str) else when
    rows = [dict(r) for r in rows]
    for r in rows:
        r["quote_ts"] = r["quote_ts"] or iso(started + timedelta(seconds=2))
        r["snapshot_ts"] = r["snapshot_ts"] or iso(started + timedelta(seconds=3))
    requested = requested or ("full" if run_type == "failed" else run_type)
    groups = {}
    for r in rows:
        key = r["event_ticker"] if requested == "burst" else r["series_ticker"]
        groups.setdefault(key, []).append(r)
    listing = {key: _info(True, len(found)) for key, found in groups.items()}
    for name in failed_series:
        listing[name] = _info(False, 0)
    if requested == "burst":
        for key, found in groups.items():
            listing[key]["series_ticker"] = found[0]["series_ticker"]
    head = header(run_type, started, requested=requested, row_count=len(rows),
                  complete=not failed_series and run_type != "failed",
                  series={} if requested == "burst" else listing,
                  events=listing if requested == "burst" else {}, **changes)
    path = storage.snapshot_path(data_dir, started, run_type)
    return storage.write_once(path, storage.encode_lines(
        storage.to_line(record) for record in [head, *rows]))


def write_meta(data_dir: Path, when: str | datetime, markets) -> Path:
    """A daily metadata file: raw market objects in the API's field names."""
    started = at(when) if isinstance(when, str) else when
    lines = [{"kind": "header", "schema_version": 1, "run_type": "meta",
              "started_at": iso(started), "complete": True}]
    lines += [{"kind": "market", "series_ticker": m["ticker"].split("-")[0], "market": m}
              for m in markets]
    lines.append({"kind": "series", "series_ticker": "KXAAA", "series": {"ticker": "KXAAA"}})
    return storage.write_once(storage.snapshot_path(data_dir, started, "meta"),
                              storage.encode_lines(map(storage.to_line, lines)))


def raw_market(ticker: str, status: str = "finalized", **changes) -> dict:
    base = {"ticker": ticker, "event_ticker": ticker.rsplit("-", 1)[0], "status": status,
            "result": "yes", "close_time": CLOSE, "settlement_ts": None}
    return base | changes


def fingerprint(root: Path) -> dict[str, tuple]:
    """Every file under root: (sha256, mtime_ns, mode, inode)."""
    found = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            info = path.stat()
            found[path.relative_to(root).as_posix()] = (
                hashlib.sha256(path.read_bytes()).hexdigest(), info.st_mtime_ns,
                stat.S_IMODE(info.st_mode), info.st_ino)
    return found


def make_writable_and_change(path: Path, data: bytes | None = None) -> None:
    """Simulate damage to a file: make it writable, then flip its first byte."""
    os.chmod(path, 0o644)
    content = path.read_bytes() if data is None else data
    if data is None:
        content = bytes([content[0] ^ 0xFF]) + content[1:]
    path.write_bytes(content)


def gap_records(data_dir: Path) -> list[dict]:
    found = []
    for path in sorted((data_dir / "snapshots" / "gaps").glob("*_gap.json")):
        found += json.loads(path.read_text())["gaps"]
    return found
