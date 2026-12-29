"""Find every market in a series, whatever its status."""

from dataclasses import dataclass, field

from .client import ApiError, ApiResponse, KalshiClient

PAGE_LIMIT = 1000


@dataclass
class SeriesListing:
    series: str
    # ticker -> (raw market, the response it came from)
    markets: dict[str, tuple[dict, ApiResponse]] = field(default_factory=dict)
    pages: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def list_markets(client: KalshiClient, series: str, event: str | None = None) -> SeriesListing:
    """Fetch all pages. On failure, keep the pages that arrived and note the error.

    There is no status filter, so paused and closed markets are included.
    With an event, only that event's markets are listed.
    """
    listing = SeriesListing(series)
    cursor = ""
    seen_cursors = set()
    while True:
        params = {"event_ticker": event} if event else {"series_ticker": series}
        params["limit"] = PAGE_LIMIT
        if cursor:
            params["cursor"] = cursor
        try:
            response = client.get("/markets", params)
        except ApiError as exc:
            listing.errors.append(str(exc))
            return listing

        markets = response.data.get("markets")
        if not isinstance(markets, list):
            listing.errors.append("response has no markets list")
            return listing
        listing.pages += 1
        for market in markets:
            ticker = market.get("ticker") if isinstance(market, dict) else None
            if not isinstance(ticker, str) or not ticker:
                listing.errors.append("a market in the response has no ticker")
                continue
            # Pages can overlap; the later copy is the fresher one.
            listing.markets[ticker] = (market, response)

        cursor = response.data.get("cursor", None)
        if cursor == "":
            return listing
        if not isinstance(cursor, str):
            listing.errors.append("response has no cursor, so the listing may be cut short")
            return listing
        # Kalshi answers a damaged cursor with page one, which would loop forever.
        if cursor in seen_cursors:
            listing.errors.append("the API repeated a page cursor")
            return listing
        seen_cursors.add(cursor)
