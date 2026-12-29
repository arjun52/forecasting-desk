"""Load and validate the TOML config."""

import math
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

# Only hosts that serve reads. The trading hosts are deliberately absent.
READ_BASE_URLS = (
    "https://external-api-read.kalshi.com/trade-api/v2",
    "https://external-api-read.demo.kalshi.co/trade-api/v2",
)
SERIES_PATTERN = re.compile(r"[A-Z0-9][A-Z0-9-]*")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Config:
    series: tuple[str, ...]
    base_url: str
    per_second: float
    max_attempts: int
    backoff_base_seconds: float
    backoff_max_seconds: float
    timeout_seconds: float
    run_deadline_seconds: float
    full_interval_minutes: int
    depth_levels: int
    finalized_retention_days: int
    burst_before_minutes: int
    burst_after_minutes: int
    data_dir: Path


def _section(raw: dict, name: str, keys: set[str]) -> dict:
    section = raw.get(name)
    if not isinstance(section, dict):
        raise ConfigError(f"missing section [{name}]")
    if section.keys() != keys:
        missing, unknown = sorted(keys - section.keys()), sorted(section.keys() - keys)
        raise ConfigError(f"[{name}] missing keys {missing}, unknown keys {unknown}")
    return section


def _number(section: dict, key: str, *, whole: bool = False) -> float:
    value = section[key]
    kinds = (int,) if whole else (int, float)
    if isinstance(value, bool) or not isinstance(value, kinds):
        raise ConfigError(f"{key} must be a {'whole ' if whole else ''}number")
    if not math.isfinite(value) or value <= 0:
        raise ConfigError(f"{key} must be greater than zero")
    return value


def load_config(path: Path) -> Config:
    path = Path(path).resolve()
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"cannot read config {path}: {exc}") from exc
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise ConfigError(f"invalid TOML in {path}: {exc}") from exc

    known = {"series", "api", "requests", "snapshot", "storage"}
    if raw.keys() - known:
        raise ConfigError(f"unknown top-level keys {sorted(raw.keys() - known)}")

    series = raw.get("series")
    if not isinstance(series, list) or not series:
        raise ConfigError("series must be a non-empty list")
    for ticker in series:
        if not isinstance(ticker, str) or not SERIES_PATTERN.fullmatch(ticker):
            raise ConfigError(f"invalid series ticker {ticker!r}")
    if len(set(series)) != len(series):
        raise ConfigError("series contains duplicates")

    api = _section(raw, "api", {"base_url"})
    if api["base_url"] not in READ_BASE_URLS:
        raise ConfigError(f"base_url must be one of {READ_BASE_URLS}")

    req = _section(raw, "requests", {
        "per_second", "max_attempts", "backoff_base_seconds",
        "backoff_max_seconds", "timeout_seconds", "run_deadline_seconds",
    })
    snap = _section(raw, "snapshot", {
        "full_interval_minutes", "depth_levels", "finalized_retention_days",
        "burst_before_minutes", "burst_after_minutes",
    })
    interval = _number(snap, "full_interval_minutes", whole=True)
    if 60 % interval:
        raise ConfigError("full_interval_minutes must divide evenly into 60")
    storage = _section(raw, "storage", {"data_dir"})
    if not isinstance(storage["data_dir"], str) or not storage["data_dir"]:
        raise ConfigError("data_dir must be a path")

    return Config(
        series=tuple(series),
        base_url=api["base_url"],
        per_second=_number(req, "per_second"),
        max_attempts=_number(req, "max_attempts", whole=True),
        backoff_base_seconds=_number(req, "backoff_base_seconds"),
        backoff_max_seconds=_number(req, "backoff_max_seconds"),
        timeout_seconds=_number(req, "timeout_seconds"),
        run_deadline_seconds=_number(req, "run_deadline_seconds"),
        full_interval_minutes=interval,
        depth_levels=_number(snap, "depth_levels", whole=True),
        finalized_retention_days=_number(snap, "finalized_retention_days", whole=True),
        burst_before_minutes=_number(snap, "burst_before_minutes", whole=True),
        burst_after_minutes=_number(snap, "burst_after_minutes", whole=True),
        data_dir=(path.parent / storage["data_dir"]).resolve(),
    )
