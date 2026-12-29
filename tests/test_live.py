"""Opt-in check that the real API still has the shape we rely on: pytest -m live"""

import pytest

from collector.client import KalshiClient
from collector.clock import Clock
from collector.discovery import list_markets
from collector.snapshot import run_snapshot


@pytest.mark.live
def test_one_real_series(config, tmp_path):
    with KalshiClient(config) as client:
        result = run_snapshot(config, client, Clock(), ("KXJOBLESSCLAIMS",))
    assert result.header["errors"] == []
    assert result.header["row_count"] > 0
    assert abs(result.header["clock_offset_seconds"]) < 60


@pytest.mark.live
def test_the_event_filter_returns_only_that_event(config):
    """Bursts rely on this."""
    series = "KXJOBLESSCLAIMS"
    with KalshiClient(config) as client:
        everything = [m for m, _ in list_markets(client, series).markets.values()]
        events = {m["event_ticker"] for m in everything}
        assert len(events) > 1      # otherwise an ignored filter would go unnoticed
        wanted = next((m["event_ticker"] for m in everything if m["status"] == "active"),
                      min(events))
        listing = list_markets(client, series, wanted)
    assert listing.ok and listing.markets
    assert {m["event_ticker"] for m, _ in listing.markets.values()} == {wanted}
