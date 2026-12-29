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
```

`tick` is meant to run every minute. It takes a full snapshot once per 15-minute
slot, and a snapshot every minute for events from 30 minutes before a market
closes until 5 minutes after. If a listing or order book fails, the full snapshot
is retried on the next ticks, up to three per slot. Otherwise it exits without using the network.
`--data-dir DIR`, given before the command, stores everything somewhere else.

To run it on a server, see [deploy/README.md](deploy/README.md).

Exit codes: 0 complete or nothing due, 1 saved but incomplete, 2 nothing collected, a
crash, bad config, or (for `snapshot`) another run in progress.

Each run writes one new file, `snapshots/<UTC date>/<UTC time>_<type>.jsonl.gz`.
The first line describes the run; each later line is one market. Types:

- `full`: every configured series
- `burst`: only the events near their close
- `manual`: only the series given with `--series`
- `failed`: nothing could be collected; holds the errors only
- `meta`: complete market details, including rules, once per UTC day

To look inside one: `gzip -dc <file> | head -2`

`snapshots/`, `state/` and `logs/` are gitignored. Raw data is not published.

## Tests

```
.venv/bin/pytest            # offline
.venv/bin/pytest -m live    # one small run against the real API
```
