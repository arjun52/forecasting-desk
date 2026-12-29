"""Command line: python -m collector snapshot"""

import argparse
import logging
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .clock import Clock
from .config import Config, ConfigError, load_config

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
    from .client import KalshiClient
    from .snapshot import run_snapshot

    unknown = sorted(set(only or []) - set(config.series))
    if unknown:
        raise ConfigError(f"not in the config's series list: {', '.join(unknown)}")
    chosen = tuple(dict.fromkeys(only)) if only else None

    clock = Clock()
    with KalshiClient(config, clock) as client:
        result = run_snapshot(config, client, clock, chosen)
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
    commands = parser.add_subparsers(dest="command", required=True)
    snap = commands.add_parser("snapshot", help="collect once, now")
    snap.add_argument("--series", action="append", metavar="TICKER",
                      help="only this series (repeatable); saved as a manual run")
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
        _set_up_logging(config)
        return _snapshot(config, args.series)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
