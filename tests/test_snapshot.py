import hashlib
from collections import namedtuple
from dataclasses import replace

import httpx
import pytest
from fake_kalshi import market

from collector import storage

TIME_FIELDS = ("created_time", "updated_time", "open_time", "close_time",
               "expected_expiration_time", "latest_expiration_time",
               "occurrence_datetime", "settlement_ts")


def rows(result):
    return {r["ticker"]: r for r in list(storage.read_records(result.path))[1:]}


def one(run, api, raw):
    api.series["KXAAA"] = [raw]
    return rows(run(("KXAAA",)))[raw["ticker"]]


def break_path(api, ending, response, when=lambda request: True):
    api.hooks.append(lambda r: response if r.url.path.endswith(ending) and when(r) else None)


# --- rows ---

def test_full_run(run, api, config):
    result = run()
    header = storage.read_header(result.path)
    assert header == result.header
    assert header["run_type"] == "full" and header["complete"] is True
    assert header["errors"] == [] and header["row_count"] == 2
    assert header["scheduled_slot"] == "2030-01-02T12:00:00Z"
    assert (header["burst_before_minutes"], header["burst_after_minutes"]) == (
        config.burst_before_minutes, config.burst_after_minutes)
    assert header["exchange_status"]["trading_active"] is True
    assert result.path.name == "20300102T120730Z_full.jsonl.gz"


def test_row_values(run, api):
    row = one(run, api, market("KXAAA-1"))
    assert (row["yes_bid"], row["yes_ask"]) == ("0.4000", "0.4500")   # ask = 1 - best NO bid
    assert (row["listing_yes_bid"], row["listing_yes_ask"]) == ("0.4000", "0.4500")
    assert (row["volume"], row["volume_24h"], row["open_interest"]) == ("126.01", "3.00", "99.50")
    assert row["last_price"] == "0.4200"
    assert row["yes_bids"] == [["0.4000", "10.00"], ["0.3900", "7.00"]]  # best first
    assert row["no_bids"][0] == ["0.5500", "5.25"]
    assert row["series_ticker"] == "KXAAA" and row["floor_strike"] == 1.5
    assert "field_errors" not in row and "book_error" not in row


def test_empty_sides_are_null_not_prices(run, api):
    api.books["KXAAA-1"] = {"yes_dollars": [], "no_dollars": []}
    row = one(run, api, market("KXAAA-1", yes_bid_dollars="0.0000", yes_bid_size_fp="0.00",
                               yes_ask_dollars="1.0000", yes_ask_size_fp="0.00"))
    for key in ("yes_bid", "yes_ask", "listing_yes_bid", "listing_yes_ask"):
        assert row[key] is None
    assert row["yes_bids"] == [] and row["yes_level_count"] == 0
    assert "book_error" not in row


def test_never_traded_has_no_last_price(run, api):
    row = one(run, api, market("KXAAA-1", volume_fp="0.00", last_price_dollars="0.0000"))
    assert row["last_price"] is None and row["volume"] == "0.00"


def test_depth_is_limited_and_counted(run, api):
    levels = [[f"0.{n:02d}00", "1.00"] for n in range(1, 31)]
    api.books["KXAAA-1"] = {"yes_dollars": levels, "no_dollars": []}
    row = one(run, api, market("KXAAA-1"))
    assert len(row["yes_bids"]) == 10 and row["yes_level_count"] == 30
    assert row["yes_bids"][0][0] == "0.3000" == row["yes_bid"]


def test_times_are_utc_and_api_times_unchanged(run, api, clock):
    raw = market("KXAAA-1")
    row = one(run, api, raw)
    for key in TIME_FIELDS:
        assert row[key] == raw.get(key)
    for key in ("snapshot_ts", "quote_ts", "book_api_date", "quote_api_date"):
        assert row[key].endswith("Z")
    assert row["quote_ts"] < row["snapshot_ts"]


@pytest.mark.parametrize("change, field", [
    ({"volume_fp": None}, "volume_fp"), ({"open_interest_fp": "lots"}, "open_interest_fp"),
    ({"yes_bid_dollars": 0.4}, "yes_bid_dollars"), ({"volume_24h_fp": "NaN"}, "volume_24h_fp"),
    ({"status": None}, "status"), ({"close_time": None}, "close_time"),
])
def test_bad_fields_are_flagged_and_the_row_kept(run, api, change, field):
    api.series["KXAAA"] = [market("KXAAA-1", **change), market("KXAAA-2")]
    result = run(("KXAAA",))
    found = rows(result)
    assert found["KXAAA-1"]["field_errors"] == [field]
    assert found["KXAAA-2"]["yes_bid"] == "0.4000"
    assert result.header["complete"] is False


# --- statuses ---

@pytest.mark.parametrize("status", ["initialized", "inactive", "active", "closed",
                                    "determined", "disputed", "amended", "something_new"])
def test_every_unsettled_status_gets_a_row_and_a_book(run, api, status):
    row = one(run, api, market("KXAAA-1", status=status))
    assert row["status"] == status and row["yes_bid"] == "0.4000"


def test_a_pause_stays_in_the_data(run, api, clock):
    seen = []
    for status in ("active", "inactive", "active"):
        api.series["KXAAA"] = [market("KXAAA-1", status=status)]
        seen.append(rows(run())["KXAAA-1"]["status"])
        clock.elapsed += 900
    assert seen == ["active", "inactive", "active"]


def test_finalized_markets_stay_for_seven_days(run, api):
    def settled(name, when):
        return market(name, status="finalized", result="yes", settlement_ts=when)
    api.series["KXAAA"] = [settled("KXAAA-NEW", "2029-12-27T00:00:00Z"),
                           settled("KXAAA-OLD", "2029-12-25T00:00:00Z"),
                           settled("KXAAA-UNKNOWN", None)]
    found = rows(run(("KXAAA",)))
    assert found.keys() == {"KXAAA-NEW", "KXAAA-UNKNOWN"}
    assert found["KXAAA-NEW"]["result"] == "yes"
    assert found["KXAAA-NEW"]["settlement_ts"] == "2029-12-27T00:00:00Z"
    assert api.calls("/orderbooks") == []


# --- books ---

def test_books_are_fetched_in_batches_of_100(run, api):
    api.series["KXAAA"] = [market(f"KXAAA-{n}") for n in range(201)]
    result = run(("KXAAA",))
    sizes = [len(r.url.params.get_list("tickers")) for r in api.calls("/orderbooks")]
    assert sizes == [100, 100, 1]
    assert result.header["complete"] is True
    assert all(r["yes_bid"] for r in rows(result).values())


def test_a_failed_batch_is_marked_not_faked(run, api):
    api.series["KXAAA"] = [market(f"KXAAA-{n}") for n in range(101)]
    break_path(api, "/orderbooks", httpx.Response(400),
               lambda r: len(r.url.params.get_list("tickers")) == 1)
    result = run(("KXAAA",))
    bad = [r for r in rows(result).values() if "book_error" in r]
    assert len(bad) == 1 == result.header["book_error_count"]
    assert bad[0]["yes_bids"] is None and bad[0]["yes_bid"] is None
    assert bad[0]["listing_yes_bid"] == "0.4000"
    assert result.header["complete"] is False


def test_missing_and_unexpected_books_are_reported(run, api):
    break_path(api, "/orderbooks", api.reply(
        {"orderbooks": [{"ticker": "SOMETHING-ELSE", "orderbook_fp": {}}]}))
    result = run(("KXAAA",))
    row = rows(result)["KXAAA-30JAN03-T1"]
    assert "missing" in row["book_error"]
    assert any("SOMETHING-ELSE" in e for e in result.header["errors"])


@pytest.mark.parametrize("book", [
    None, {}, {"yes_dollars": None, "no_dollars": []},
    {"yes_dollars": [["0.4000"]], "no_dollars": []},
    {"yes_dollars": [], "no_dollars": [["cheap", "1.00"]]},
])
def test_unreadable_books_are_errors_not_empty_books(run, api, book):
    api.books["KXAAA-1"] = book
    row = one(run, api, market("KXAAA-1"))
    assert "book_error" in row
    assert row["yes_bids"] is None and row["yes_ask"] is None


# --- failures ---

@pytest.mark.parametrize("response", [
    httpx.Response(500), httpx.Response(429), httpx.Response(200, content=b'{"mark')])
def test_api_down_writes_a_failed_record_without_rows(run, api, response):
    api.hooks.append(lambda request: response)
    result = run()
    assert result.path.name.endswith("_failed.jsonl.gz")
    records = list(storage.read_records(result.path))
    assert len(records) == 1
    assert records[0]["run_type"] == "failed" and records[0]["requested_type"] == "full"
    assert records[0]["complete"] is False and records[0]["errors"]
    assert result.meta_path is None


def test_one_failed_series_keeps_the_rest(run, api):
    break_path(api, "/markets", httpx.Response(400),
               lambda r: r.url.params["series_ticker"] == "KXAAA")
    result = run()
    assert set(rows(result)) == {"KXBBB-30JAN03-T1"}
    assert result.header["run_type"] == "full" and result.header["complete"] is False
    assert result.header["series"]["KXAAA"]["ok"] is False
    assert result.header["series"]["KXBBB"]["ok"] is True


def test_rate_limits_are_saved_even_after_a_good_retry(run, api):
    left = [1]

    def once(request):
        if left[0]:
            left[0] = 0
            return httpx.Response(429, headers={"X-RateLimit-Reset": "2.5"})
    api.hooks.append(once)
    header = run().header
    assert header["complete"] is True
    event, = header["rate_limit_events"]
    assert event["headers"] == {"x-ratelimit-reset": "2.5"}


def test_running_out_of_time_still_saves_what_arrived(run, api, config):
    result = run(cfg=replace(config, run_deadline_seconds=1.5))
    assert result.header["complete"] is False
    assert result.header["series"]["KXAAA"]["ok"] is True
    assert any("deadline" in e for e in result.header["errors"])


def test_empty_series_warns_only(run, api):
    api.series["KXAAA"] = []
    header = run().header
    assert header["complete"] is True
    assert "KXAAA: no active markets" in header["warnings"]


# --- header extras ---

def test_vanished_markets_are_listed_once(run, api, clock):
    api.series["KXAAA"] = [market("KXAAA-1"), market("KXAAA-2"),
                           market("KXAAA-3", status="finalized")]
    assert run().header["missing"] == []
    clock.elapsed += 900
    api.series["KXAAA"] = [market("KXAAA-1")]
    assert run().header["missing"] == ["KXAAA-2"]


def test_vanished_markets_are_found_across_a_failed_listing(run, api, clock):
    api.series["KXAAA"] = [market("KXAAA-1")]
    run()
    clock.elapsed += 900
    break_path(api, "/markets", httpx.Response(400),
               lambda r: r.url.params["series_ticker"] == "KXAAA")
    assert run().header["missing"] == []     # unknown, so not claimed as missing
    clock.elapsed += 900
    api.hooks.clear()
    api.series["KXAAA"] = []
    assert run().header["missing"] == ["KXAAA-1"]


def test_disk_usage_is_recorded_and_low_space_warned(run, monkeypatch):
    disk = run().header["disk"]
    assert disk["total_bytes"] > 0 and disk["free_bytes"] >= 0
    usage = namedtuple("usage", "total used free")(100, 95, 5)
    monkeypatch.setattr(storage.shutil, "disk_usage", lambda path: usage)
    header = run(("KXAAA",)).header
    assert header["disk"] == {"total_bytes": 100, "used_bytes": 95, "free_bytes": 5}
    assert any("disk" in w for w in header["warnings"])


@pytest.mark.parametrize("api_ahead, warned", [(0, False), (3, False), (60, True), (-60, True)])
def test_clock_difference(run, api, api_ahead, warned):
    api.date_offset = api_ahead
    header = run().header
    assert abs(header["clock_offset_seconds"] + api_ahead) <= 1
    assert any("clock" in w for w in header["warnings"]) is warned


# --- daily metadata ---

def test_metadata_is_written_once_per_utc_day(run, api, clock):
    first = run()
    records = list(storage.read_records(first.meta_path))
    assert records[0]["complete"] is True
    raw = [r["market"] for r in records if r["kind"] == "market"]
    assert raw == api.series["KXAAA"] + api.series["KXBBB"]
    assert {r["series_ticker"] for r in records if r["kind"] == "series"} == {"KXAAA", "KXBBB"}
    clock.elapsed += 900
    assert run().meta_path is None
    clock.elapsed += 86400
    assert run().meta_path is not None


def test_incomplete_metadata_is_tried_again(run, api, clock):
    break_path(api, "/markets", httpx.Response(400),
               lambda r: r.url.params["series_ticker"] == "KXAAA")
    assert storage.read_header(run().meta_path)["complete"] is False
    api.hooks.clear()
    clock.elapsed += 900
    assert storage.read_header(run().meta_path)["complete"] is True


def test_a_missing_series_is_an_error(run, api):
    break_path(api, "/series/KXAAA", httpx.Response(404))
    header = run().header
    assert any("daily series check failed" in e for e in header["errors"])


# --- append-only ---

def test_later_runs_never_change_earlier_files(run, config, clock):
    def digests():
        return {p: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in (config.data_dir / "snapshots").rglob("*") if p.is_file()}
    run()
    before = digests()
    for _ in range(3):
        clock.elapsed += 900
        run()
    after = digests()
    assert len(after) == len(before) + 3
    assert before.items() <= after.items()


def test_a_second_run_at_the_same_second_is_refused(run, clock):
    path = run(("KXAAA",)).path
    content = path.read_bytes()
    clock.elapsed = 0
    with pytest.raises(FileExistsError):
        run(("KXAAA",))
    assert path.read_bytes() == content


def test_a_one_series_run_is_never_called_full(run):
    header = run(("KXAAA",)).header
    assert header["run_type"] == "manual" and header["scheduled_slot"] is None
