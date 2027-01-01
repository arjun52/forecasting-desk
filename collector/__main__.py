"""Command line: python -m collector snapshot | tick | records | gaps | verify"""

import argparse
import logging
import sys
import time
from dataclasses import replace
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import hashes, records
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
    """Do whatever is due this minute, then the record steps.

    Meant to be started once a minute. The record steps run after the
    snapshot is written, even if collecting crashed, and their own errors
    never change the exit code.
    """
    with run_lock(config.data_dir) as locked:
        if not locked:
            log.warning("skipping this tick: another run is in progress")
            return 0
        started = clock.monotonic()
        try:
            now = clock.now()
            due = decide(now, slot_done(config.data_dir, now, config.full_interval_minutes),
                         load_events(config.data_dir),
                         config.burst_before_minutes, config.burst_after_minutes)
            if due.kind == "nothing":
                return 0
            return _collect(config, clock, burst=due.events)
        finally:
            try:
                records.update(config, clock, started)
            except Exception:
                log.exception("the record steps crashed; they will run again next tick")


TICK_HEAD_START = 10       # seconds into a minute; by then that minute's tick holds the lock
LOCK_WAIT_SECONDS = 120


def _seconds_into_minute(clock: Clock) -> float:
    now = clock.now()
    return now.second + now.microsecond / 1_000_000


def _records_pass(config: Config, clock: Clock) -> records.Outcome | None:
    """One pass of the record steps under the run lock, or None if another run has it.

    As in a tick, lifecycle and gap work stop at second 50 of the minute the pass
    began in, so the lock is free again before the next minute's tick starts.
    """
    with run_lock(config.data_dir) as locked:
        if not locked:
            return None
        return records.update(config, clock, clock.monotonic() - _seconds_into_minute(clock))


def _behind(outcome: records.Outcome) -> list[str]:
    """The budgeted steps, named as in outcome.errors, that haven't caught up."""
    return [step for step, done in (("lifecycle", outcome.lifecycle_caught_up),
                                    ("gaps", outcome.gaps_caught_up)) if not done]


def _records(config: Config, clock: Clock) -> int:
    """Write whatever hash, lifecycle and gap records are due. No network.

    Meant for copies of the data: on the server each tick already runs these
    steps. A pass starts only before second 50: later, reading and saving the
    checkpoints could still be going when the next minute's tick starts. When a
    pass is not caught up, the next one starts after that tick has had its turn.
    """
    before = records.recent_files(config.data_dir)
    outcome, busy_since, gave_up = None, None, False
    while True:
        if _seconds_into_minute(clock) >= records.BUDGET_SECONDS:
            clock.sleep(60 - _seconds_into_minute(clock) + TICK_HEAD_START)
            continue
        result = _records_pass(config, clock)
        if result is None:
            if outcome is None:
                print("another run is in progress; try again in a minute", file=sys.stderr)
                return 2
            busy_since = clock.monotonic() if busy_since is None else busy_since
            if clock.monotonic() - busy_since >= LOCK_WAIT_SECONDS:
                gave_up = True
                break
            clock.sleep(1)
            continue
        outcome, busy_since = result, None
        # Carry on while a step that worked this pass is still behind; one that fails
        # on every pass (an unreadable list, say) doesn't hold up the others.
        if all(step in outcome.errors for step in _behind(outcome)):
            break
        log.info("records: not caught up yet; going on after the next minute's tick")
        clock.sleep(60 - _seconds_into_minute(clock) + TICK_HEAD_START)
    after = records.recent_files(config.data_dir)
    for kind, label in (("hash lists", "hash lists"), ("lifecycle", "lifecycle files"),
                        ("gaps", "gap files")):
        added = sorted(after[kind] - before[kind])
        print(f"new {label}: {len(added)}")
        for name in added:
            print(f"  {name}")
    if gave_up:
        print(f"the run lock stayed busy for {LOCK_WAIT_SECONDS} s; not caught up yet, "
              "so run records again later", file=sys.stderr)
        return 2
    if outcome.errors:
        print(f"failed steps: {', '.join(outcome.errors)} (see the log)", file=sys.stderr)
        if _behind(outcome):
            print(f"steps not caught up: {', '.join(_behind(outcome))}", file=sys.stderr)
        return 1
    return 0


def _report(config: Config, days: int) -> int:
    for line in records.report(config, Clock().now(), days):
        print(line)
    return 0


def _verify(config: Config, snapshots_dir: Path | None, lists_dir: Path | None) -> int:
    snapshots_dir = snapshots_dir or config.data_dir / "snapshots"
    lists_dir = lists_dir or config.data_dir / "hashes"
    for name, folder in (("snapshot", snapshots_dir), ("hash list", lists_dir)):
        if not folder.is_dir():
            print(f"no such {name} folder: {folder}", file=sys.stderr)
            return 2
    report = hashes.verify(snapshots_dir, lists_dir)
    print(f"Checking {snapshots_dir} against {lists_dir}")
    for line in hashes.describe(report):
        print(line)
    return 1 if report.failed else 0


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
    commands.add_parser("records", help="write any hash, lifecycle and gap records that are "
                                        "due, without collecting")
    gaps = commands.add_parser("gaps", help="report gaps, partial and failed runs and rate "
                                            "limits (reads only)")
    gaps.add_argument("--days", type=int, default=7, help="how far back; default 7")
    check = commands.add_parser("verify", help="check files against the hash lists "
                                               "(reads only)")
    check.add_argument("--snapshots-dir", type=Path,
                       help="default: snapshots/ in the data folder, such as a backup copy")
    check.add_argument("--lists", type=Path,
                       help="folder of .sha256 lists; default: hashes/ in the data folder, "
                            "or a clone of the hash repo")
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
        if args.data_dir:
            config = replace(config, data_dir=args.data_dir.resolve())
        if args.command in ("gaps", "verify"):
            # Read only: no log file, no folders created.
            logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
            if args.command == "gaps":
                return _report(config, args.days)
            return _verify(config, args.snapshots_dir and args.snapshots_dir.expanduser(),
                           args.lists and args.lists.expanduser())
        _set_up_logging(config)
        if args.command == "tick":
            return _tick(config, Clock())
        if args.command == "records":
            return _records(config, Clock())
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
