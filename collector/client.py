"""GET-only Kalshi client: path allowlist, pacing, retries. Sends no credentials."""

import logging
import random
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx

from . import __version__
from .clock import Clock, iso
from .config import Config

log = logging.getLogger(__name__)

ALLOWED_PATHS = re.compile(
    r"/exchange/status|/markets|/markets/orderbooks|/series/[A-Z0-9][A-Z0-9-]*"
)


class ForbiddenPathError(ValueError):
    """The path is not on the read-only allowlist."""


class ApiError(Exception):
    def __init__(self, kind: str, path: str, message: str, status: int | None = None):
        super().__init__(f"{kind} on GET {path}: {message}")
        self.kind = kind
        self.path = path
        self.status = status


@dataclass(frozen=True)
class ApiResponse:
    data: dict
    received_at: datetime          # our clock
    api_date: datetime | None      # the server's Date header


def _http_date(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        moment = parsedate_to_datetime(text)
    except ValueError:
        return None
    return moment.astimezone(timezone.utc) if moment.tzinfo else None


def _error_text(response: httpx.Response) -> str:
    return response.text[:300]


class KalshiClient:
    """One instance per run: the run deadline starts when it is created."""

    def __init__(self, config: Config, clock: Clock | None = None,
                 transport: httpx.BaseTransport | None = None):
        self._config = config
        self._clock = clock or Clock()
        # trust_env=False stops httpx adding credentials from ~/.netrc.
        self._http = httpx.Client(
            transport=transport, trust_env=False, follow_redirects=False,
            headers={"User-Agent": f"kalshi-snapshot-collector/{__version__}"},
        )
        self._deadline = self._clock.monotonic() + config.run_deadline_seconds
        self._last_start: float | None = None
        self.requests_sent = 0
        self.rate_limit_events: list[dict] = []

    def close(self) -> None:
        self._http.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def get(self, path: str, params: dict | None = None) -> ApiResponse:
        if not ALLOWED_PATHS.fullmatch(path):
            raise ForbiddenPathError(path)

        attempt = 0
        while True:
            attempt += 1
            result = self._attempt(path, params)
            if isinstance(result, ApiResponse):
                return result
            error, server_wait, headers = result

            wait = self._backoff(attempt)
            if server_wait is not None:
                wait = max(server_wait, self._config.backoff_base_seconds)
            out_of_time = self._clock.monotonic() + wait >= self._deadline
            retry = attempt < self._config.max_attempts and not out_of_time

            if error.status == 429:
                self._record_rate_limit(path, attempt, wait if retry else None, headers)
            if not retry:
                log.error("giving up after %d attempt(s): %s", attempt, error)
                raise error
            log.warning("attempt %d failed, retrying in %.1fs: %s", attempt, wait, error)
            self._clock.sleep(wait)

    def _attempt(self, path, params):
        """Return an ApiResponse, or (error, server_wait, headers) if retryable."""
        self._pace()
        remaining = self._deadline - self._clock.monotonic()
        if remaining <= 0:
            raise ApiError("deadline", path, "run deadline reached")
        self._last_start = self._clock.monotonic()
        self.requests_sent += 1
        try:
            response = self._http.get(
                self._config.base_url + path, params=params,
                timeout=min(self._config.timeout_seconds, remaining),
            )
        except httpx.RequestError as exc:
            return ApiError("network", path, f"{type(exc).__name__}: {exc}"), None, {}

        received_at = self._clock.now()
        status = response.status_code
        if status == 200:
            try:
                data = response.json()
            except ValueError:
                return ApiError("bad_json", path, "body is not valid JSON", 200), None, {}
            if not isinstance(data, dict):
                return ApiError("bad_json", path, "body is not an object", 200), None, {}
            return ApiResponse(data, received_at, _http_date(response.headers.get("Date")))
        if status == 429:
            error = ApiError("rate_limited", path, _error_text(response), 429)
            return error, self._server_wait(response, received_at), response.headers
        if status >= 500:
            return ApiError("server_error", path, f"HTTP {status}: {_error_text(response)}",
                            status), None, {}

        message = f"HTTP {status}: {_error_text(response)}"
        if status == 410 and "read_endpoint_moved" in response.text:
            message = "Kalshi has moved this read endpoint; update base_url. " + message
        error = ApiError("rejected", path, message, status)
        log.error("not retrying: %s", error)
        raise error

    def _pace(self) -> None:
        if self._last_start is None:
            return
        ready = self._last_start + 1 / self._config.per_second
        wait = ready - self._clock.monotonic()
        if wait > 0:
            self._clock.sleep(wait)

    def _backoff(self, attempt: int) -> float:
        ceiling = min(self._config.backoff_max_seconds,
                      self._config.backoff_base_seconds * 2 ** (attempt - 1))
        return ceiling * random.uniform(0.5, 1.0)

    @staticmethod
    def _server_wait(response: httpx.Response, received_at: datetime) -> float | None:
        retry_after = response.headers.get("Retry-After")
        until = _http_date(retry_after)
        if until is not None:
            return max(0.0, (until - received_at).total_seconds())
        for value in (retry_after, response.headers.get("X-RateLimit-Reset")):
            try:
                seconds = float(value)
            except (TypeError, ValueError):
                continue
            if 0 <= seconds < float("inf"):
                return seconds
        return None

    def _record_rate_limit(self, path, attempt, wait, headers) -> None:
        event = {
            "at": iso(self._clock.now()),
            "path": path,
            "attempt": attempt,
            "wait_seconds": None if wait is None else round(wait, 3),
            "headers": {k.lower(): v for k, v in headers.items()
                        if k.lower() == "retry-after" or k.lower().startswith("x-ratelimit-")},
        }
        self.rate_limit_events.append(event)
        log.warning("rate limited: %s", event)
