"""Command line: python -m collector snapshot | tick"""

import argparse
import logging
import sys
import time
from dataclasses import replace
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .clock import Clock
from .config import Config, ConfigError, load_config
from .schedule import Event, decide
from .state import load_events, run_lock, slot_done

log = logging.getLogger(__name__)

DEFAULT_CONFIG = Path("config/collector.toml")


def _set_up_logging(config: Config) -> None:
    log_dir = config.data_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)sZ %(levelname)s %(name)s: %(message)s")
    formatter.converter = time.gmtime
    handlers = [
        logging.StreamHandler(),
        RotatingFileHandler(log_dir / "collector.log", maxBytes=5_000_000,
                            backupCount=3, encoding="utf-8"),
    ]
    for handler in handlers:
        handler.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=handlers)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def _snapshot(config: Config, only: list[str] | None) -> int:
    unknown = sorted(set(only or []) - set(config.series))
    if unknown:
        raise ConfigError(f"not in the config's series list: {', '.join(unknown)}")
    chosen = tuple(dict.fromkeys(only)) if only else None

    with run_lock(config.data_dir) as locked:
        if not locked:
            print("another run is in progress; try again in a minute", file=sys.stderr)
            return 2
        return _collect(config, Clock(), chosen)


def _tick(config: Config, clock: Clock) -> int:
    """Do whatever is due this minute. Meant to be started once a minute."""
    with run_lock(config.data_dir) as locked:
        if not locked:
            log.warning("skipping this tick: another run is in progress")
            return 0
        now = clock.now()
        due = decide(now, slot_done(config.data_dir, now, config.full_interval_minutes),
                     load_events(config.data_dir),
                     config.burst_before_minutes, config.burst_after_minutes)
        if due.kind == "nothing":
            return 0
        return _collect(config, clock, burst=due.events)


def _collect(config: Config, clock: Clock, only: tuple[str, ...] | None = None,
             burst: tuple[Event, ...] = ()) -> int:
    # Imported here so that a tick with nothing due never loads the HTTP library.
    from .client import KalshiClient
    from .snapshot import run_snapshot

    with KalshiClient(config, clock) as client:
        result = run_snapshot(config, client, clock, only, burst)
    header = result.header
    print(f"{header['run_type']} snapshot, complete={header['complete']}, "
          f"{header['row_count']} rows, {len(header['errors'])} errors, "
          f"{len(header['rate_limit_events'])} rate-limit responses")
    print(result.path)
    if result.meta_path:
        print(result.meta_path)
    if header["run_type"] == "failed":
        return 2
    return 0 if header["complete"] else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m collector")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--data-dir", type=Path,
                        help="where snapshots/, state/ and logs/ go; overrides the config")
    commands = parser.add_subparsers(dest="command", required=True)
    snap = commands.add_parser("snapshot", help="collect once, now")
    snap.add_argument("--series", action="append", metavar="TICKER",
                      help="only this series (repeatable); saved as a manual run")
    commands.add_parser("tick", help="collect if anything is due; run this every minute")
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
        if args.data_dir:
            config = replace(config, data_dir=args.data_dir.resolve())
        _set_up_logging(config)
        if args.command == "tick":
            return _tick(config, Clock())
        return _snapshot(config, args.series)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    except Exception:
        # Python would exit with 1, which here means "saved but incomplete".
        log.exception("the run crashed")
        return 2


if __name__ == "__main__":
    sys.exit(main())
