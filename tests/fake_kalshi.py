"""A made-up Kalshi API and clock. Contains no real market data."""

import json
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx

START = datetime(2030, 1, 2, 12, 7, 30, tzinfo=timezone.utc)


class FakeClock:
    """Moves only when something sleeps."""

    def __init__(self, start=START):
        self.start, self.elapsed, self.sleeps = start, 0.0, []

    def now(self):
        return self.start + timedelta(seconds=self.elapsed)

    def monotonic(self):
        return self.elapsed

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.elapsed += seconds


def market(ticker, status="active", **changes):
    base = {
        "ticker": ticker, "event_ticker": ticker.rsplit("-", 1)[0], "status": status,
        "result": "", "strike_type": "greater", "floor_strike": 1.5,
        "created_time": "2030-01-01T00:00:00.123456Z", "updated_time": "2030-01-01T00:00:01Z",
        "open_time": "2030-01-01T01:00:00Z", "close_time": "2030-01-03T13:29:00Z",
        "latest_expiration_time": "2030-01-10T15:00:00Z",
        "expected_expiration_time": "2030-01-03T15:00:00Z",
        "yes_bid_dollars": "0.4000", "yes_bid_size_fp": "10.00",
        "yes_ask_dollars": "0.4500", "yes_ask_size_fp": "5.25",
        "last_price_dollars": "0.4200", "volume_fp": "126.01", "volume_24h_fp": "3.00",
        "open_interest_fp": "99.50", "rules_primary": "Invented rules.",
    }
    return base | changes


BOOK = {"yes_dollars": [["0.3900", "7.00"], ["0.4000", "10.00"]],
        "no_dollars": [["0.5000", "1.00"], ["0.5500", "5.25"]]}


class FakeKalshi:
    """Set .series and .books; add to .hooks to break things.

    A hook takes the request and returns a Response, raises, or returns None.
    """

    def __init__(self, clock, series):
        self.clock, self.series = clock, series
        self.books, self.hooks, self.requests = {}, [], []
        self.date_offset = 0.0

    @property
    def transport(self):
        return httpx.MockTransport(self.handle)

    def calls(self, ending):
        return [r for r in self.requests if r.url.path.endswith(ending)]

    def reply(self, data, status=200, headers=None):
        date = self.clock.now() + timedelta(seconds=self.date_offset)
        return httpx.Response(status, content=json.dumps(data).encode(),
                              headers={"Date": format_datetime(date, usegmt=True)} | (headers or {}))

    def handle(self, request):
        self.requests.append(request)
        for hook in self.hooks:
            response = hook(request)
            if response is not None:
                return response
        path, params = request.url.path.removeprefix("/trade-api/v2"), request.url.params
        if path == "/exchange/status":
            return self.reply({"exchange_active": True, "trading_active": True})
        if path == "/markets":
            if "event_ticker" in params:
                found = [m for group in self.series.values() for m in group
                         if m["event_ticker"] == params["event_ticker"]]
            else:
                found = self.series[params["series_ticker"]]
            return self.reply({"markets": found, "cursor": ""})
        if path == "/markets/orderbooks":
            tickers = params.get_list("tickers")
            if len(tickers) > 100:
                return self.reply({"msg": "too many"}, 400)
            return self.reply({"orderbooks": [
                {"ticker": t, "orderbook_fp": self.books.get(t, BOOK)} for t in tickers]})
        if path.startswith("/series/"):
            return self.reply({"series": {"ticker": path.rsplit("/", 1)[1]}})
        return self.reply({"error": "not found"}, 404)
