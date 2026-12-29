import httpx
from fake_kalshi import market

from collector.discovery import list_markets


def pages(api, *replies):
    """Answer successive /markets calls with these."""
    queue = list(replies)
    api.hooks.append(lambda r: queue.pop(0) if r.url.path.endswith("/markets") else None)


def test_asks_by_series_without_a_status_filter(client, api):
    list_markets(client, "KXAAA")
    assert dict(api.requests[0].url.params) == {"series_ticker": "KXAAA", "limit": "1000"}


def test_new_markets_need_no_config_change(client, api):
    list_markets(client, "KXAAA")
    api.series["KXAAA"].append(market("KXAAA-30JAN10-T1"))
    assert "KXAAA-30JAN10-T1" in list_markets(client, "KXAAA").markets


def test_follows_pages_and_removes_duplicates(client, api):
    pages(api, api.reply({"markets": [market("A"), market("B")], "cursor": "c1"}),
          api.reply({"markets": [market("B", status="closed"), market("C")], "cursor": ""}))
    listing = list_markets(client, "KXAAA")
    assert listing.ok and listing.pages == 2
    assert list(listing.markets) == ["A", "B", "C"]
    assert listing.markets["B"][0]["status"] == "closed"
    assert api.requests[1].url.params["cursor"] == "c1"


def test_repeated_cursor_stops(client, api):
    api.hooks.append(lambda r: api.reply({"markets": [market("A")], "cursor": "same"}))
    listing = list_markets(client, "KXAAA")
    assert "cursor" in listing.errors[0]
    assert len(api.requests) == 2


def test_failure_on_a_later_page_keeps_earlier_ones(client, api):
    pages(api, api.reply({"markets": [market("A")], "cursor": "c1"}), httpx.Response(400))
    listing = list_markets(client, "KXAAA")
    assert not listing.ok
    assert list(listing.markets) == ["A"]


def test_empty_series_is_fine(client, api):
    api.series["KXAAA"] = []
    listing = list_markets(client, "KXAAA")
    assert listing.ok and listing.markets == {}


def test_bad_shapes_are_errors(client, api):
    pages(api, api.reply({"cursor": ""}))
    assert not list_markets(client, "KXAAA").ok
    api.hooks.clear()
    pages(api, api.reply({"markets": [market("A"), {"status": "active"}, "junk"], "cursor": ""}))
    listing = list_markets(client, "KXAAA")
    assert list(listing.markets) == ["A"] and len(listing.errors) == 2
    api.hooks.clear()
    pages(api, api.reply({"markets": [market("A")]}))
    assert "cut short" in list_markets(client, "KXAAA").errors[0]
