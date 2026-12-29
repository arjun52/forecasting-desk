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
```

Exit codes: 0 complete, 1 saved but incomplete, 2 nothing collected or bad config.

Each run writes one new file, `snapshots/<UTC date>/<UTC time>_<type>.jsonl.gz`.
The first line describes the run; each later line is one market. Types:

- `full`: every configured series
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
