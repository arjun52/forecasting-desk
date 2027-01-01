# Forecasting desk: Kalshi snapshot collector

Records prices and order books for Kalshi economic markets. Read-only: it uses
public market data, needs no API key and has no trading code.

The full design is in [docs/collector-plan.md](docs/collector-plan.md).

## Setup

```
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
```

## Use

```
.venv/bin/python -m collector snapshot                           # every series
.venv/bin/python -m collector snapshot --series KXJOBLESSCLAIMS  # one series
.venv/bin/python -m collector tick                               # only what is due now
.venv/bin/python -m collector records                            # records due now, no network
.venv/bin/python -m collector gaps                               # report on the last 7 days
.venv/bin/python -m collector verify                             # check files against hash lists
```

`tick` is meant to run every minute. It takes a full snapshot once per 15-minute
slot, and a snapshot every minute for events from 30 minutes before a market
closes until 5 minutes after. If a listing or order book fails, the full snapshot
is retried on the next ticks, up to three per slot. Otherwise it exits without using the network.
`--data-dir DIR`, given before the command, stores everything somewhere else.

To run it on a server, see [deploy/README.md](deploy/README.md).

After collecting, each tick runs three record steps, described below. Each is
separate: an error in one is logged and tried again at the next tick, and never
stops the others or the next collection.

Exit codes: 0 complete or nothing due, 1 saved but incomplete, 2 nothing collected, a
crash, bad config, or (for `snapshot` and `records`) another run in progress. The record
steps don't change a tick's exit code. `verify` exits 0 if every listed file matches, 1
if anything failed, and 2 if a folder doesn't exist.

Each run writes one new file, `snapshots/<UTC date>/<UTC time>_<type>.jsonl.gz`.
The first line describes the run; each later line is one market. Types:

- `full`: every configured series
- `burst`: only the events near their close
- `manual`: only the series given with `--series`
- `failed`: nothing could be collected; holds the errors only
- `meta`: complete market details, including rules, once per UTC day

To look inside one: `gzip -dc <file> | head -2`

## Records

Each tick also writes, when due:

- **A hash list**, `hashes/<UTC date>.sha256`, at the first tick of each UTC day. It
  holds the SHA-256 of every file under `snapshots/` whose name is dated that day or
  earlier and that isn't in an earlier list, in `sha256sum -c` format with paths relative
  to `snapshots/`. A file written later with an earlier date goes into the next list.
  A file whose name the collector can't date is listed anyway, logged as an error, and
  fails `verify` until the code knows that name. Files named exactly `.DS_Store`
  (Finder's) are skipped.
- **Lifecycle records**, `snapshots/lifecycle/<run time>.jsonl.gz`: each change of a
  market's status or `close_time`, between the last run that saw it before
  (`last_seen_before`) and the first that saw it after (`first_seen_after`).
  `observed_close` and `observed_settlement` mark the first run that saw the market
  closed (or later) and finalized. A market already closed when first seen has
  `last_seen_before: null` and neither flag, since no change was seen. `recorded_at` in the header says when the record was
  written, which for older runs is later than the run itself.
- **Gap records**, `snapshots/gaps/<detected time>_gap.json`: full-snapshot slots and
  burst minutes with no file. `api_failure` means a run was attempted and failed;
  `collector_not_running` means no attempt is on disk, whether the server was off, the
  timer stopped, or a tick was skipped or crashed. Burst minutes are judged with the
  close times the scheduler had at the time, so minutes it couldn't have known about
  after a close time moved earlier are not recorded; the lifecycle record of the moved
  close time shows them. Missing data is never filled in.

Lifecycle and gap records work through every snapshot, including those collected before
these steps existed, and carry on from a checkpoint in `state/records.json`. If `state/`
is deleted they start again from the first snapshot and write nothing twice. They stop
50 seconds into a tick and continue at the next one. The hash list uses no state.
`records` is for copies of the data (`--data-dir`); on the server the timer already runs
these steps after each tick. It works in passes that keep the tick's budget: a pass starts
only before second 50 of a minute and stops its lifecycle and gap work there, and the next
starts 10 seconds into the following minute, once that minute's tick is done with the run
lock (it waits up to two minutes, then exits with 2). On a large backlog it keeps going
until caught up, about 40 seconds of work a minute. A step that fails on every pass doesn't
stop the others: once they are caught up it exits with 1, naming the failed steps and any
that aren't caught up.

`verify` recomputes every listed hash and reports changed or missing files, problems in
the lists and names it can't date. To check a backup against the published lists:

```
.venv/bin/python -m collector verify --snapshots-dir ~/kalshi-snapshot-backup --lists ~/HASH-REPO
```

`snapshots/`, `state/`, `logs/` and `hashes/` are gitignored. Raw data is not published.

## Tests

```
.venv/bin/pytest            # offline
.venv/bin/pytest -m live    # one small run against the real API
```
