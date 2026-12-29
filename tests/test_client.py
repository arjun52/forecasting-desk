from dataclasses import replace
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx
import pytest

from collector.client import ApiError, ForbiddenPathError, KalshiClient


def fail_times(api, count, make):
    """Break the first `count` requests."""
    left = [count]

    def hook(request):
        if left[0] > 0:
            left[0] -= 1
            return make()
    api.hooks.append(hook)


@pytest.mark.parametrize("path", [
    "/portfolio/orders", "/portfolio/events/orders", "/portfolio/balance", "/markets/X/orderbook",
    "/markets/../portfolio/orders", "/series/X/../../portfolio", "/series/", "/markets/", "/markets\n",
    "https://example.com/markets",
])
def test_paths_off_the_allowlist_are_refused(client, api, path):
    with pytest.raises(ForbiddenPathError):
        client.get(path)
    assert api.requests == []


def test_client_offers_no_write_methods(client):
    assert not any(hasattr(client, name) for name in ("post", "put", "patch", "delete", "request"))


def test_only_gets_without_credentials(client, api, tmp_path, monkeypatch):
    (tmp_path / ".netrc").write_text(
        "machine external-api-read.kalshi.com login someone password secret\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("NETRC", str(tmp_path / ".netrc"))
    client.get("/exchange/status")
    request = api.requests[0]
    assert request.method == "GET"
    assert request.url.host == "external-api-read.kalshi.com"
    names = {name.lower() for name in request.headers}
    assert not names & {"authorization", "cookie"}
    assert not any(name.startswith("kalshi") for name in names)


def test_records_both_clocks(client, api, clock):
    response = client.get("/exchange/status")
    assert response.received_at == clock.now()
    assert response.api_date == clock.now().replace(microsecond=0)
    assert response.received_at.tzinfo == timezone.utc


@pytest.mark.parametrize("make", [
    lambda: httpx.Response(500), lambda: httpx.Response(503),
    lambda: httpx.Response(429),
    lambda: httpx.Response(200, content=b'{"markets": [{"tick'),
    lambda: httpx.Response(200, content=b'[]'),
])
def test_temporary_failures_are_retried(client, api, make):
    fail_times(api, 2, make)
    assert client.get("/exchange/status").data["trading_active"] is True
    assert len(api.requests) == 3


def test_network_errors_are_retried_then_raised(client, api):
    def down(request):
        raise httpx.ConnectError("no route", request=request)
    api.hooks.append(down)
    with pytest.raises(ApiError) as caught:
        client.get("/exchange/status")
    assert caught.value.kind == "network"
    assert len(api.requests) == 4


@pytest.mark.parametrize("status", [301, 400, 401, 404, 410])
def test_rejections_are_not_retried(client, api, status):
    api.hooks.append(lambda request: httpx.Response(status, headers={"Location": "/x"}))
    with pytest.raises(ApiError) as caught:
        client.get("/exchange/status")
    assert caught.value.status == status
    assert len(api.requests) == 1


def test_moved_endpoint_has_a_clear_message(client, api):
    api.hooks.append(lambda r: httpx.Response(410, json={"code": "read_endpoint_moved"}))
    with pytest.raises(ApiError, match="update base_url"):
        client.get("/exchange/status")


def test_backoff_grows_and_is_capped(config, clock, api):
    config = replace(config, per_second=1000, max_attempts=6, backoff_max_seconds=4,
                     run_deadline_seconds=1000)
    api.hooks.append(lambda request: httpx.Response(500))
    with KalshiClient(config, clock, api.transport) as client, pytest.raises(ApiError):
        client.get("/exchange/status")
    assert len(clock.sleeps) == 5
    for wait, ceiling in zip(clock.sleeps, [1, 2, 4, 4, 4]):
        assert ceiling / 2 <= wait <= ceiling


@pytest.mark.parametrize("headers, expected", [
    ({"Retry-After": "7"}, 7),
    ({"Retry-After": "7", "X-RateLimit-Reset": "2.5"}, 7),
    ({"X-RateLimit-Reset": "2.5"}, 2.5),
    ({"Retry-After": "0"}, 1.0),
])
def test_rate_limit_waits_as_told_and_is_recorded(client, api, clock, headers, expected):
    fail_times(api, 1, lambda: httpx.Response(429, headers=headers))
    client.get("/exchange/status")
    assert clock.sleeps[0] == expected
    event, = client.rate_limit_events
    assert event["wait_seconds"] == expected
    assert (event["path"], event["attempt"]) == ("/exchange/status", 1)
    assert event["at"].endswith("Z")
    assert event["headers"] == {k.lower(): v for k, v in headers.items()}


def test_retry_after_as_a_date(client, api, clock):
    when = format_datetime(clock.now() + timedelta(seconds=9), usegmt=True)
    fail_times(api, 1, lambda: httpx.Response(429, headers={"Retry-After": when}))
    client.get("/exchange/status")
    assert clock.sleeps[0] == 9


def test_every_429_is_recorded_when_giving_up(client, api):
    api.hooks.append(lambda request: httpx.Response(429))
    with pytest.raises(ApiError) as caught:
        client.get("/exchange/status")
    assert caught.value.status == 429
    assert [e["attempt"] for e in client.rate_limit_events] == [1, 2, 3, 4]
    assert client.rate_limit_events[-1]["wait_seconds"] is None


@pytest.mark.parametrize("per_second, gap", [(1.0, 1.0), (4.0, 0.25)])
def test_requests_and_retries_are_paced(config, clock, api, per_second, gap):
    starts = []
    api.hooks.append(lambda request: starts.append(clock.elapsed))
    fail_times(api, 1, lambda: httpx.Response(500))
    config = replace(config, per_second=per_second, backoff_base_seconds=0.01)
    with KalshiClient(config, clock, api.transport) as client:
        for _ in range(4):
            client.get("/exchange/status")
    assert len(starts) == 5
    assert all(b - a >= gap - 1e-9 for a, b in zip(starts, starts[1:]))


def test_a_wait_past_the_deadline_gives_up_at_once(client, api, clock):
    api.hooks.append(lambda request: httpx.Response(429, headers={"Retry-After": "3600"}))
    with pytest.raises(ApiError):
        client.get("/exchange/status")
    assert clock.elapsed == 0


def test_no_request_starts_after_the_deadline(client, api, clock):
    clock.elapsed = 56
    with pytest.raises(ApiError) as caught:
        client.get("/exchange/status")
    assert caught.value.kind == "deadline"
    assert api.requests == []
