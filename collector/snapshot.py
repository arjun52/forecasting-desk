"""One collection run: list markets, fetch books, write one new file."""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from itertools import islice
from pathlib import Path

from . import __version__, storage
from .client import ApiError, ApiResponse, KalshiClient
from .clock import Clock, iso, parse_iso
from .config import Config
from .discovery import list_markets
from .schedule import Event, slot_start

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1
BOOK_BATCH_SIZE = 100  # the API's maximum
CLOCK_WARNING_SECONDS = 5
DISK_WARNING_FRACTION = 0.10
LOOKBACK_FILES = 100   # how far back to look for a series' last good listing

REQUIRED_TIMES = ("created_time", "updated_time", "open_time", "close_time",
                  "latest_expiration_time")
OPTIONAL_TIMES = ("expected_expiration_time", "occurrence_datetime", "settlement_ts")


@dataclass(frozen=True)
class RunResult:
    path: Path
    header: dict
    meta_path: Path | None


def _decimal(value) -> Decimal | None:
    if not isinstance(value, str):
        return None
    try:
        number = Decimal(value)
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def build_row(series: str, market: dict, listed: ApiResponse) -> dict:
    """Turn a raw market into a stored row, without its book.

    Prices and sizes stay as the API's strings. Problems are named in
    field_errors and the value is stored as null, never guessed.
    """
    bad: list[str] = []

    def text(key):
        value = market.get(key)
        if not isinstance(value, str):
            bad.append(key)
            return None
        return value

    def number(key):
        if _decimal(market.get(key)) is None:
            bad.append(key)
            return None
        return market[key]

    def quote(price_key, size_key):
        price, size = number(price_key), number(size_key)
        # An empty side is reported as 0.0000 or 1.0000 with size zero.
        return price if size is not None and Decimal(size) > 0 else None

    volume, last_price = number("volume_fp"), number("last_price_dollars")
    if volume is not None and Decimal(volume) == 0:
        last_price = None  # never traded; the API reports 0.0000

    row = {
        "ticker": market["ticker"],
        "event_ticker": text("event_ticker"),
        "series_ticker": series,
        "status": text("status"),
        "result": text("result"),
        "strike_type": market.get("strike_type"),
        "floor_strike": market.get("floor_strike"),
        "cap_strike": market.get("cap_strike"),
        "quote_ts": iso(listed.received_at),
        "quote_api_date": iso(listed.api_date),
        "snapshot_ts": None,
        "book_api_date": None,
        **{key: text(key) for key in REQUIRED_TIMES},
        **{key: market.get(key) for key in OPTIONAL_TIMES},
        "yes_bid": None,
        "yes_ask": None,
        "listing_yes_bid": quote("yes_bid_dollars", "yes_bid_size_fp"),
        "listing_yes_ask": quote("yes_ask_dollars", "yes_ask_size_fp"),
        "last_price": last_price,
        "volume": volume,
        "volume_24h": number("volume_24h_fp"),
        "open_interest": number("open_interest_fp"),
        "yes_bids": None,
        "no_bids": None,
        "yes_level_count": None,
        "no_level_count": None,
    }
    if bad:
        row["field_errors"] = bad
    return row


def _best_first(levels) -> list[list[str]]:
    """Validate one side of a book and sort it best (highest) price first."""
    if not isinstance(levels, list):
        raise ValueError("book side is not a list")
    for level in levels:
        if (not isinstance(level, list) or len(level) != 2
                or any(_decimal(part) is None for part in level)):
            raise ValueError(f"unreadable book level {level!r}")
    return sorted(levels, key=lambda level: Decimal(level[0]), reverse=True)


def add_book(row: dict, book, fetched: ApiResponse, depth: int) -> None:
    try:
        if not isinstance(book, dict):
            raise ValueError("book is not an object")
        yes = _best_first(book.get("yes_dollars"))
        no = _best_first(book.get("no_dollars"))
    except ValueError as exc:
        row["book_error"] = str(exc)
        return
    row["snapshot_ts"] = iso(fetched.received_at)
    row["book_api_date"] = iso(fetched.api_date)
    row["yes_bid"] = yes[0][0] if yes else None
    # The book holds bids only: a NO bid at p is a YES ask at 1 - p.
    row["yes_ask"] = str(Decimal("1.0000") - Decimal(no[0][0])) if no else None
    row["yes_bids"], row["no_bids"] = yes[:depth], no[:depth]
    row["yes_level_count"], row["no_level_count"] = len(yes), len(no)


def _fetch_books(client, rows, depth, errors) -> list[ApiResponse]:
    responses = []
    for start in range(0, len(rows), BOOK_BATCH_SIZE):
        batch = {row["ticker"]: row for row in rows[start:start + BOOK_BATCH_SIZE]}
        try:
            response = client.get("/markets/orderbooks", {"tickers": list(batch)})
            books = response.data.get("orderbooks")
            if not isinstance(books, list):
                raise ApiError("bad_shape", "/markets/orderbooks", "no orderbooks list", 200)
        except ApiError as exc:
            errors.append(f"books for {len(batch)} markets: {exc}")
            for row in batch.values():
                row["book_error"] = str(exc)
            continue
        responses.append(response)
        for entry in books:
            ticker = entry.get("ticker") if isinstance(entry, dict) else None
            row = batch.pop(ticker, None) if isinstance(ticker, str) else None
            if row is None:
                errors.append(f"unexpected or repeated book in response: {ticker!r}")
                continue
            add_book(row, entry.get("orderbook_fp"), response, depth)
            if "book_error" in row:
                errors.append(f"book for {ticker}: {row['book_error']}")
        for ticker, row in batch.items():
            row["book_error"] = "missing from the API response"
            errors.append(f"book for {ticker}: missing from the API response")
    return responses


def _is_old(market: dict, now: datetime, days: int) -> bool:
    """Finalized longer ago than the retention window."""
    if market.get("status") != "finalized":
        return False
    settled = parse_iso(market.get("settlement_ts"))
    return settled is not None and now - settled > timedelta(days=days)


def _vanished(data_dir: Path, listed: dict[str, set[str]]) -> list[str]:
    """Unsettled markets in a series' last good listing that the API no longer returns."""
    waiting = dict(listed)
    gone = []
    for path in islice(storage.newest_first(data_dir, "full"), LOOKBACK_FILES):
        if not waiting:
            break
        try:
            records = storage.read_records(path)
            header = next(records)
            good = {s for s in waiting if header["series"].get(s, {}).get("ok")}
            if not good:
                continue
            found = [r["ticker"] for r in records
                     if r["series_ticker"] in good and r["status"] != "finalized"
                     and r["ticker"] not in waiting[r["series_ticker"]]]
        except (OSError, EOFError, ValueError, KeyError, StopIteration) as exc:
            log.warning("cannot read earlier snapshot %s: %r", path, exc)
            continue
        gone += found
        for series in good:
            del waiting[series]
    return sorted(gone)


def _meta_done(data_dir: Path, started: datetime) -> bool:
    day = storage.snapshot_path(data_dir, started, "meta").parent
    for path in day.glob("[0-9]*_meta.jsonl.gz"):
        try:
            if storage.read_header(path)["complete"]:
                return True
        except (OSError, EOFError, ValueError, KeyError, StopIteration) as exc:
            log.warning("cannot read metadata file %s: %r", path, exc)
    return False


def _clock_offset(responses: list[ApiResponse]) -> float | None:
    """Our clock minus the API's. Date has 1s precision, so take the closest."""
    offsets = [(r.received_at - r.api_date).total_seconds()
               for r in responses if r.api_date is not None]
    return round(min(offsets, key=abs), 3) if offsets else None


def run_snapshot(config: Config, client: KalshiClient, clock: Clock,
                 only_series: tuple[str, ...] | None = None,
                 burst: tuple[Event, ...] = ()) -> RunResult:
    """Collect once and write one new file.

    A run limited to some series is saved as "manual", and one limited to
    events near their close as "burst", so neither can be mistaken for a full
    pass.
    """
    started = clock.now()
    if burst:
        requested = "burst"
        targets = [(event.series, event.ticker) for event in burst]
    else:
        requested = "full" if only_series is None else "manual"
        targets = [(series, None) for series in only_series or config.series]
    is_full = requested == "full"
    config.data_dir.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    warnings: list[str] = []
    uncached: list[ApiResponse] = []   # best for comparing clocks
    listed_responses: list[ApiResponse] = []

    exchange_status = None
    try:
        response = client.get("/exchange/status")
        exchange_status = response.data
        uncached.append(response)
    except ApiError as exc:
        errors.append(f"exchange status: {exc}")

    want_meta = is_full and not _meta_done(config.data_dir, started)
    meta_lines: list[str] = []
    rows: list[dict] = []
    listing_info: dict[str, dict] = {}   # by series, or by event in a burst
    good_listings: dict[str, set[str]] = {}

    for series, event in targets:
        name = event or series
        listing = list_markets(client, series, event)
        errors += [f"{name}: {message}" for message in listing.errors]
        series_rows = []
        for market, response in listing.markets.values():
            if want_meta:
                meta_lines.append(storage.to_line(
                    {"kind": "market", "series_ticker": series, "market": market}))
            if not _is_old(market, started, config.finalized_retention_days):
                series_rows.append(build_row(series, market, response))
        if listing.markets:
            listed_responses.append(next(iter(listing.markets.values()))[1])
        active = sum(row["status"] == "active" for row in series_rows)
        if listing.ok:
            good_listings[series] = set(listing.markets)
            if not active and not event:
                warnings.append(f"{series}: no active markets")
            if event and not listing.markets:
                warnings.append(f"{event}: the API returned no markets for this event")
        listing_info[name] = {
            "ok": listing.ok, "pages": listing.pages, "markets_listed": len(listing.markets),
            "rows": len(series_rows), "active": active, "errors": listing.errors,
        }
        if event:
            listing_info[name]["series_ticker"] = series
        rows += series_rows

    collected = any(info["pages"] for info in listing_info.values())
    uncached += _fetch_books(
        client, [row for row in rows if row["status"] != "finalized"],
        config.depth_levels, errors)

    for row in rows:
        if "field_errors" in row:
            errors.append(f"{row['ticker']}: missing or unreadable {row['field_errors']}")

    if want_meta and collected:
        _check_series(client, config.series, meta_lines, errors)

    vanished = _vanished(config.data_dir, good_listings) if is_full else []
    if vanished:
        warnings.append(f"{len(vanished)} unsettled market(s) vanished from the API")

    offset = _clock_offset(uncached or listed_responses)
    if offset is not None and abs(offset) > CLOCK_WARNING_SECONDS:
        warnings.append(f"our clock differs from the API's by {offset} seconds")
    disk = storage.disk_usage(config.data_dir)
    if disk["free_bytes"] < DISK_WARNING_FRACTION * disk["total_bytes"]:
        warnings.append("disk is over 90% full")

    slot = None
    if is_full:
        slot = slot_start(started, config.full_interval_minutes)
    elif burst:
        slot = slot_start(started, 1)

    run_type = requested if collected else "failed"
    header = {
        "kind": "header",
        "schema_version": SCHEMA_VERSION,
        "collector_version": __version__,
        "run_type": run_type,
        "requested_type": requested,
        "started_at": iso(started),
        "finished_at": iso(clock.now()),
        "scheduled_slot": iso(slot),
        # The burst window this run was configured with. The gap step reads it
        # from full snapshots to know which minutes were due at the time.
        "burst_before_minutes": config.burst_before_minutes,
        "burst_after_minutes": config.burst_after_minutes,
        "complete": not errors,
        "exchange_status": exchange_status,
        "disk": disk,
        "clock_offset_seconds": offset,
        "requests_sent": client.requests_sent,
        "row_count": len(rows),
        "book_error_count": sum("book_error" in row for row in rows),
        "series": {} if burst else listing_info,
        "events": listing_info if burst else {},
        "missing": vanished,
        "errors": errors,
        "warnings": warnings,
        "rate_limit_events": client.rate_limit_events,
    }
    for message in errors:
        log.error("%s", message)
    for message in warnings:
        log.warning("%s", message)

    path = storage.write_once(
        storage.snapshot_path(config.data_dir, started, run_type),
        storage.encode_lines(storage.to_line(record) for record in [header, *rows]))

    meta_path = None
    if want_meta and collected:
        meta_header = {
            "kind": "header", "schema_version": SCHEMA_VERSION, "run_type": "meta",
            "started_at": iso(started),
            # Judged on listings only: a failed book doesn't affect metadata.
            "complete": all(info["ok"] for info in listing_info.values()),
        }
        meta_path = storage.write_once(
            storage.snapshot_path(config.data_dir, started, "meta"),
            storage.encode_lines([storage.to_line(meta_header), *meta_lines]))
    return RunResult(path, header, meta_path)


def _check_series(client, series_list, meta_lines, errors) -> None:
    """Once a day, confirm each configured series still exists."""
    for series in series_list:
        try:
            response = client.get(f"/series/{series}")
        except ApiError as exc:
            errors.append(f"{series}: daily series check failed: {exc}")
            continue
        meta_lines.append(storage.to_line(
            {"kind": "series", "series_ticker": series, "series": response.data.get("series")}))
