# Read-only Kalshi snapshot collector

## Context

The paper-trading forecaster needs a history of market prices and order books to test forecasts against. Kalshi does not document any way to get past order books, so data that isn't collected now is lost. This first piece only collects data: no forecasting, no trading, no API key.

The repo is empty (no commits). The Mac has Python 3.13.5 and Ubuntu 24.04 LTS ships 3.12, so target 3.12+ with `venv` + `pip`.

**Decisions made**
- Series: headline and core CPI, payrolls, U3, plus the other six topics (12 series).
- Cadence: every 15 minutes, plus every minute from 3 hours before a market closes until 5 minutes after. Until the change in January 2027 the minute window started 30 minutes before the close; trading in the Dec 31 jobless claims markets peaked 1 to 3 hours before it.
- Host: a Google Cloud e2-micro run by systemd. The owner creates it; no cloud resources are created from here. The Mac is for development, tests and backups only.
- Hashes go to a separate public repo, pushed daily by the server.

## Build stages

Save this plan to `docs/collector-plan.md` first. Then build in stages, **stopping after each for review**.

| Stage | Contents | Owner then does |
|---|---|---|
| 1 | `.gitignore`, `pyproject.toml`, config, client, discovery, snapshot, storage, the `snapshot` command, and their tests | Runs a manual snapshot on the Mac |
| 2 | `schedule.py` and the `tick` command with tests, systemd files, `deploy/README.md`, backup script | Sets up the server |
| 3 | Lifecycle, gaps, hashes, `verify`, hash publishing, with tests | Creates the hash repo and deploy key |

- `schedule.py` and `tick` are in stage 2 because the systemd timer can't run without them.
- Nothing is lost between stages 2 and 3. On first run, stage 3 works through the existing snapshots to record earlier gaps, closes and settlements, and hashes every earlier file.

## What the docs and live API show (checked 2026-12-28)

| Finding | Effect on design |
|---|---|
| Market data needs no authentication | No keys anywhere |
| `external-api.kalshi.com` stops accepting `GET` on 2027-01-14 | Use `https://external-api-read.kalshi.com/trade-api/v2` |
| `GET /markets/orderbooks` takes up to 100 tickers (101 returns 400) | About 6 calls cover every book |
| Books contain only YES bids and NO bids, sorted worst to best | Best YES ask = 1.00 − best NO bid |
| An unknown ticker returns 200 with an empty book, not 404 | Only request discovered tickers; check the returned tickers match |
| Prices and sizes are strings; sizes can be fractional (`126.01`) | Keep as strings, calculate with `Decimal`, never float |
| `/markets` responses are cached (`max-age=15` seen) | Quote and book can differ by seconds; timestamp each separately |
| Anonymous limit seen on 429s: 600-token bucket, about 200/s refill, 100 tokens per `/markets?limit=1000` call | Send 1 request per second, one at a time |
| Trading pauses Thursdays 3:00–5:00 AM ET | Record exchange status in every run |

## Series

| Topic | Series ticker | Open markets |
|---|---|---|
| Initial jobless claims | `KXJOBLESSCLAIMS` | 11 |
| 30-year mortgage rate | `KX30YMORTW` | 20 |
| US gas price, weekly (source: AAA) | `KXAAAGASW` | 21 |
| TSA check-ins, weekly | `KXTSAW` | 21 |
| CPI MoM / YoY | `KXCPI` / `KXCPIYOY` | 178 / 186 (12 monthly events each) |
| Core CPI MoM / YoY | `KXCPICORE` / `KXCPICOREYOY` | 11 / 15 |
| Payrolls / unemployment | `KXPAYROLLS` / `KXU3` | 13 / 16 |
| Core PCE | `KXPCECORE` | 5 |
| Retail sales MoM | `KXUSRETAIL` | 11 |

Total: 508 open markets, plus recently closed and settled ones. A full pass is about 19 requests, or roughly 20 seconds.

## File structure

```
docs/collector-plan.md    # this plan
pyproject.toml            # runtime dep: httpx; dev dep: pytest
config/collector.toml     # series, cadence, burst window, depth, request rate
collector/
  __main__.py             # commands: tick, snapshot, records, gaps, verify
  config.py               # load and validate the TOML
  client.py               # GET-only client: allowlist, pacing, retries
  discovery.py            # series -> markets in every status
  snapshot.py             # join markets and books into records
  schedule.py             # pure function: (now, state, config) -> what is due
  state.py                # run lock and saved close times (disposable)
  storage.py              # write-once files, file names and their dates
  lifecycle.py            # record observed closes and settlements
  gaps.py                 # find and record missed slots
  hashes.py               # daily hash lists and verify
  records.py              # runs the hash, lifecycle and gap steps after each tick
deploy/README.md          # VM settings, hardening, install, backup
deploy/systemd/           # collector and hash-publishing services and timers
deploy/publish_hashes.sh  # commit and push new hash lists (server, as hashpub)
deploy/sync_snapshots.sh  # private backup (run on the Mac)
deploy/daily_backup.sh    # runs it on a schedule, with alerts (Mac)
tests/                    # made-up responses in the API's format, no real market data
snapshots/  state/  logs/ # gitignored, never published
hashes/                   # gitignored; published only through the hash repo
README.md
```

## Market discovery

- The config lists **series** tickers only. Market tickers are never written down.
- Each full pass calls `GET /markets?series_ticker=X&limit=1000` per series with **no status filter**, follows `cursor` until empty, and removes duplicates by ticker. It stops with an error if a cursor repeats, because the docs warn that a damaged cursor silently restarts at page one.
- New weekly and monthly events are picked up on the next full pass, within 15 minutes of opening. For example, next week's jobless claims market needs no config change.
- **Status is recorded on every row.** Every market that isn't `finalized` gets a row and an order book request, including paused (`inactive`), unopened, closed and disputed ones. A pause before a release therefore stays in the data.
- Finalized markets get a row with their `result` for 7 days after settlement, without a book request. After that they are left out of new snapshots.
- A market that isn't finalized but vanishes from the API is listed in the run header as `missing`.
- No close-time filter is used: on 2026-12-28, 21 `KXAAAGASW` markets that closed over 7 days earlier were still unsettled, and a 7-day filter would have missed them.
- Once a day, `GET /series/{ticker}` confirms each series still exists. A series with no open markets is a warning, not an error, since gaps between events are possible.

## Schedule

The scheduler does one thing: run `python -m collector tick` every minute. Each tick is a short-lived process that decides what is due and exits.

1. **Full pass** if the current 15-minute UTC slot has no full snapshot yet. After downtime, the next tick catches the current slot. If a listing or order book failed, the next ticks try again, up to three full snapshots per slot. Every attempt is kept.
2. **Otherwise, burst** for any event with a market closing in the next 3 hours or whose `close_time` passed in the last 5 minutes, whatever its status. Both numbers are `burst_before_minutes` and `burst_after_minutes` in the config. The extra 5 minutes capture the observed close. It fetches only those events, also without a status filter, so a paused market keeps its one-minute snapshots.
3. **Otherwise** exit without a network call.

Close times come from `state/open_events.json`, refreshed by each full pass. That file is disposable and is not part of the dataset. A file lock prevents overlapping runs, and each run has a 55-second deadline.

All times are UTC, and paths come from config or flags, so the same command runs on the Mac and the server.

## Server

| Setting | Choice |
|---|---|
| Machine | `e2-micro` (x86, 1 GB RAM), `us-east1`, not preemptible |
| Image | Ubuntu 24.04 LTS, x86 |
| Disk | 30 GB **standard** persistent disk (the console may default to balanced) |
| Network | Ephemeral external IP, Premium tier; SSH only through Google's IAP tunnel |

- **systemd:** `collector.service` is a one-shot running `python -m collector tick` as an unprivileged user, with a read-only system, write access only to its data folder, and `MemoryMax=300M`. `collector.timer` starts it every minute.
- **Memory:** series are fetched one at a time and trimmed to the stored fields at once. Ticks with nothing due exit before loading the HTTP library.
- **Disk:** every run header records total, used and free bytes, with a warning below 10% free. At about 42 KB per full snapshot (measured), growth is roughly 1.5 GB a year.
- **Possible cost, to confirm before creating the VM:** Google's pricing page lists external IPv4 addresses at $0.005 an hour, with one free hour a month. That would be about **$3.65 a month**. The free-tier page doesn't say whether the free e2-micro is exempt. Removing the IP doesn't help, because the VM needs one, or a paid NAT, to reach Kalshi. Set a billing budget alert.

`deploy/README.md` covers:
1. **VM creation:** the settings above, no snapshot schedule, a budget alert.
2. **Hardening:** SSH keys only, password and root login off; before the VM exists, the firewall is set to allow inbound SSH only from Google's IAP tunnel (`35.235.240.0/20`), and the default SSH, RDP, ICMP and internal rules are deleted. Access then doesn't depend on the owner's IP, which changes. SSH straight to the external IP must fail; automatic security updates, with any reboot at 07:00 UTC, away from US release times; time sync checked with `chronyc tracking` or `timedatectl`.
3. **Install:** service user, clone over HTTPS (no credentials), venv, systemd units, checks.
4. **Hash publishing:** creating the deploy key and repo (added in stage 3).
5. **Backup:** running the sync and restoring from it. The server is reached by an SSH alias through the tunnel, so its IP doesn't matter. The zone is set once, in a gcloud configuration.

## Private backup

`deploy/sync_snapshots.sh`, run four times a day on the Mac by `launchd` through `deploy/daily_backup.sh`, pulls `snapshots/` from the server with `rsync` over SSH.

- It copies only new files, never deletes, and never overwrites an existing backup file.
- The default destination is outside the repo, so it can't be committed.
- It does a dry run first, prints the size, and stops above 250 MB unless told to continue.
- **Egress:** about 125 MB a month for snapshots, estimated from one measurement, plus the collector's own requests. That is well within 1 GB.
- It exits with an error if the sync fails, and prints the date of the newest file so a stalled collector is noticeable. The scheduled job retries once, then shows a notification if the sync fails, the Google login has expired, or the newest data is over an hour old.
- No Google Cloud disk snapshots are used.

## Storage format

One new gzipped JSONL file per run:

`snapshots/2026-12-28/20261228T214500Z_full.jsonl.gz` (or `_burst`)

- **Line 1, run header:** schema version, run type, start and end time, exchange status, disk usage, series requested, counts, errors, `complete: true|false`, and the burst window the run was configured with (`burst_before_minutes`, `burst_after_minutes`; older headers don't have them, and those runs used 30 and 5).
- **Then one line per market:**
  - `snapshot_ts` (our clock, when the book arrived), `quote_ts` (our clock, when the listing arrived)
  - `book_api_date`, `quote_api_date`: the API's HTTP `Date` header for each response. Order books carry no timestamp of their own, so this is the only server time available
  - Every timestamp the API gives for the market, under its original name: `created_time`, `updated_time`, `open_time`, `close_time`, `expected_expiration_time`, `latest_expiration_time`, `occurrence_datetime`, `settlement_ts`. Absent ones are `null`. The docs say `updated_time` tracks metadata changes only, not prices
  - `ticker`, `event_ticker`, `series_ticker`, `status` (as reported), `result`, strike fields
  - `yes_bid`, `yes_ask`: taken from the book, so they match the depth; `null` if that side is empty
  - `listing_yes_bid`, `listing_yes_ask`: as reported by `/markets`, kept for cross-checking
  - `last_price` (`null` if volume is zero; the API reports `0.0000`), `volume`, `volume_24h`, `open_interest`
  - `yes_bids`, `no_bids`: top 10 levels, best first, as `[price, size]`, plus the total level count per side
- **Daily metadata file** (`_meta`): the complete raw market objects, including rules text, from the first full pass each UTC day.

**Timestamps:** everything is UTC, ISO 8601 with a `Z`. The run header also records the scheduled slot and the difference between our clock and the API's, with a warning above 5 seconds.

**Never modified:** records are built in memory, written to a temporary file, flushed to disk, then hard-linked to the final name. Linking fails if the name exists, so the collector has no code path that overwrites a snapshot. All files under `snapshots/`, including metadata, lifecycle, failure and gap records, go through this one function. Files are then set read-only. A crash leaves only a temporary file, never a partial snapshot.

JSONL is readable without special tools and tolerates new fields. It can be converted to Parquet later as a derived copy.

## Observed close and settlement times

The API's times and what we actually saw are both kept, because `close_time` can move and markets can close early.

- After each tick, the lifecycle step reads the snapshot files written since it last ran, in time order (full, burst and manual rows; `_failed` files have none), and compares every market's status and `close_time` with what it last saw. Changes go into a new write-once file, `snapshots/lifecycle/<run timestamp>.jsonl.gz`, named after the run that saw them. Its header's `recorded_at` is when the file was written, so records worked out later show it.
- Each record holds the ticker, event, series, old and new status, old and new `close_time`, `last_seen_before` and `first_seen_after` (both our UTC clock: the listing time of each row), the API's `close_time` and `settlement_ts`, `result`, and the two snapshot files compared.
- **Observed close** is the first run that sees the market `closed`, `determined`, `disputed`, `amended` or `finalized` (`observed_close: true`). **Observed settlement** is the first that sees `finalized` (`observed_settlement: true`). The true moment lies between the two `seen` times: about 1 minute apart during bursts, 15 minutes otherwise, longer across a gap. An unknown status is recorded with neither flag.
- Pauses and reopenings are recorded the same way.
- A market already closed or settled when first seen has no observed time: `last_seen_before` is `null`, neither flag is set, and only the API's times are known.
- A settlement is always recorded, even if the server was off for longer than the 7-day window for finalized markets: the daily `_meta` file lists every market in every status, so the first one after the outage shows it.
- The step's place in the files is saved in `state/records.json`. If `state/` is lost, the records are worked out again from the first snapshot, and a file that already exists is kept as it is.
- Pre-stage-3 snapshots are read as they are. The first stage 3 ticks work through them, so closes and settlements from Dec 29 on are recorded.

## Public repo and private data

The repo will be public, so raw Kalshi data stays out of it.

| Public (committed) | Private (gitignored) |
|---|---|
| Code, config, tests with made-up data | `snapshots/`, including metadata, lifecycle and gap files |
| Separate hash repo: daily hash lists only | `state/`, `logs/` |
| Later: forecasts, each with the market price when it was locked | |

- **Hash lists:** on the first tick of each UTC day, the collector writes `<previous day>.sha256` to `hashes/` in its data folder, with the same write-once function. It is in `sha256sum -c` format, with paths relative to `snapshots/`. It lists every file under `snapshots/` that is dated that day or earlier and isn't in an earlier list: snapshot, metadata, lifecycle, failure and gap files. A file's date comes from its name, so a list never holds a file from a later day, and a file written late with an earlier date goes into the next list. Hashing runs before the lifecycle and gap steps and needs neither, so a bug or a long catch-up there can't delay it.
- **Names that can't be dated** (a new file type, an odd name, a day folder that doesn't match the file's date) still go into the next list, and are logged as errors. `verify` fails on them until the code is taught the name.
- **Checking:** `python -m collector verify [--snapshots-dir DIR] [--lists DIR]` recomputes the hashes. It exits 1 for a changed or missing file, a malformed list line, an absolute or `..` path, a file listed twice with different hashes, or any file whose name can't be dated. Files not listed yet (normally today's) and leftover `.tmp-` files are shown but don't fail it. Files named exactly `.DS_Store` (Finder's, in a copy browsed on a Mac) are skipped; any other dot-file fails it like any undatable name.
- **Forecasts (built later):** each locked forecast will store the ticker, lock time, market price, snapshot filename and that file's hash, so it doesn't wait for the daily list.
- **What this proves:** a hash shows a file hasn't changed since the hash was *published*. Local commit dates can be edited, so the evidence starts when the commit is pushed to GitHub. If a push is delayed, so is the proof.
- **Publishing:** a separate hourly service runs `publish_hashes.sh` as its own user, `hashpub`, which can read the lists but not change them. It copies new lists into its clone of the hash repo, then commits and pushes them. The collector itself never uses git and can't read the key. The script adds only `.sha256` files and never force-pushes. It refuses, committing nothing, if an existing list has changed, if the clone has other changes, or if GitHub's `main` has a commit the clone doesn't, such as an edit made on the website (recovery is in `deploy/README.md`). A failed push is logged and retried the next hour with all unpushed lists.
- **Deploy key:** made on the server by `hashpub`, with write access to the hash repo only. It can't touch the code repo. Commits use a generic author name and email. GitHub's host key is pinned.
- **Mac check:** the backup job alerts when yesterday's list is missing on the server. It checks only that the file exists.
- **If the server is compromised,** the key could rewrite the hash repo's history. Turn on GitHub's rule blocking force pushes and deletions for its main branch.
- **Backup:** a hash can't restore a lost file; see Private backup.

## Gap records

Gaps are written to disk as they are found, not just worked out on request.

- **Failed run:** if nothing succeeds, the run writes a `_failed` file containing only the header and the errors. It holds no market rows, and the slot still counts as missing.
- **Missed slots:** each tick compares the slots that should exist since the first snapshot with the files on disk. Any finished slot that is missing and not already recorded goes into a new write-once file, `snapshots/gaps/<detected_at>_gap.json`. It holds the start, end, missed slots, detection time and reason.
- **Reasons:** `collector_not_running` (no attempt was made) or `api_failure` (attempts were made and failed). The collector can't tell a reboot from a stopped timer, so it doesn't guess.
- **Missed burst minutes** are recorded the same way. The close times used for each minute are the ones the scheduler had then, worked out from the full snapshots before that minute with the scheduler's own rule. The burst window comes from the run headers too (30 and 5 for headers without it): a minute is checked against the narrower of the window in the newest full snapshot before it and the one in the next full snapshot after it, or the window ticks use now if there is no later one yet. The scheduler used one of the two, so widening or narrowing the window never records a minute as missed that wasn't due, whether now or when the records are worked out again. The cost is that, between a change and the next successful full pass (15 minutes, longer if full passes fail), only minutes both windows cover are checked. This assumes the window changes at most once between two full passes. A minute counts as covered by a burst file listing the event, or by a full pass in that minute.
- **A close time that moves earlier** is learned only from the next successful full pass, up to about 15 minutes later (longer if listings fail). Burst minutes before that aren't run and aren't recorded as gaps either, since the scheduler didn't expect them. The lifecycle record of the moved `close_time` shows when it changed, which tells how much of the window was missed.
- A gap file is named after its detection time. Before writing, the step drops any slot or minute already in an earlier gap file, so working it out again adds no duplicate. Only finished slots and minutes are checked.
- **Partial runs** list each missing series and ticker in their header. `python -m collector gaps` reports these alongside the gap files.

Missing data is never filled in, interpolated or carried forward. While the server is down nothing can be written, so the gap is recorded on the first tick after it returns.

## Request rate

Set in `config/collector.toml`, so changing it needs no code change:

```toml
[requests]
per_second = 1.0
max_attempts = 4
backoff_base_seconds = 1.0
backoff_max_seconds = 15.0
timeout_seconds = 10
run_deadline_seconds = 55
```

- Every request, including retries, goes through the same pacing.
- **Every 429 is logged**, even if the retry succeeds: UTC time, endpoint, attempt number, wait chosen, `Retry-After` and all `X-RateLimit-*` headers. These go to `logs/` and into the run header as `rate_limit_events`, so they stay with the data.
- The rate is never raised or lowered automatically. `python -m collector gaps` shows the 429 count per day, so you can tell when to lower it.

## Error handling

| Problem | Response |
|---|---|
| 429 | Wait for `Retry-After` or `X-RateLimit-Reset` if given, otherwise exponential backoff with jitter; 4 attempts |
| Timeout, connection error, 5xx | Same backoff, 4 attempts |
| 400, 404, 410 | No retry; log and record. 410 `read_endpoint_moved` gets a clear message |
| One series or book batch fails | Save the rest, set `complete: false`, list the failure in the header |
| Book missing for a market | Keep the market row with `book_error`, never a fake empty book |
| Unexpected or missing field | Record the error on that row; don't drop the run |
| Nothing succeeds (API or network down) | Write a `_failed` record, retry on the next tick |
| Server down | Permanent gap; recorded in `snapshots/gaps/` on the first tick after it returns |
| Disk nearly full | Warn below 10% free; a failed write leaves no partial snapshot |

**Read-only is enforced in code:** the client has only a `get` method, accepts only the few paths listed above plus `/exchange/status`, uses the read host, and sends no credentials.

## Tests

Offline by default, using `httpx.MockTransport`, made-up responses in the API's format and an injected clock (no real sleeping):

- **Client:** rejects paths outside the allowlist; sends no auth headers; 429 and 5xx retries; no retry on 400; deadline respected.
- **Discovery:** multi-page results, duplicates, repeated cursor, empty series.
- **Snapshot:** ask derived from NO bids, empty sides, zero-volume last price, fractional sizes unchanged, 101+ tickers split into batches, mismatched tickers caught.
- **Schedule:** slot boundaries, catch-up after downtime, burst window edges, full pass taking priority over burst.
- **Failed API call:** API fully down writes a `_failed` record and no market rows; one failed series still saves the rest with `complete: false`; malformed or truncated JSON is recorded as an error.
- **Gaps:** an overnight outage gives one gap record covering every missed slot; running again adds no duplicate; API failures and not running are told apart; missed burst minutes are recorded.
- **Timestamps:** all output is UTC, API `Date` is parsed, every API timestamp is kept unchanged, absent ones are `null`, clock difference is computed.
- **Storage:** refuses to overwrite, a simulated crash leaves no final file, files read back identically.
- **Request rate:** the configured rate and backoff are used, retries are paced too, invalid values are rejected, and each 429 appears in the log and run header even after a successful retry.
- **Lifecycle:** normal close, early close, moved `close_time`, pause and reopen, settlement during a long gap, and a market first seen already closed; running again adds no duplicate.
- **Status:** paused, unopened, closed and disputed markets all get rows and book requests; a market going active, paused, active stays in every snapshot; a paused market still gets bursts; finalized markets stop after 7 days.
- **Hashes:** lists match the files, `verify` catches a changed or deleted file and a name that can't be dated, a list is never overwritten, and hashing still runs when the lifecycle step fails. Publishing is tested against a local throwaway git repo: normal push, failed push then retry, and refusal when an old list was changed.
- **Backup script:** tested on local folders: new files only, nothing deleted or overwritten, size limit enforced.
- **Disk usage:** present in every run header.
- **Privacy:** `git check-ignore` confirms `snapshots/`, `state/` and `logs/` are ignored.
- **Portability:** nothing in `collector/` refers to systemd, macOS or fixed paths.
- **Live (opt-in, `pytest -m live`):** one series against the real API, checking that the expected fields still exist.

## Open questions

None of these block the build.

1. **Anonymous rate limits** are only described as "separate limits". Our numbers are observed and could change. It is also unclear whether the 100-token cost depends on `limit`.
2. **Order book freshness** is not documented. The response has no cache header, which suggests it is live but doesn't prove it.
3. **Open interest** is defined as contracts bought "disconsidering netting", which is ambiguous. Store it as given and settle the meaning before building the liquidity filter.
4. **Early closes:** some markets can close before `close_time`, so a burst could miss the end.
5. **Retail sales source:** the rules text names no source or release, and the series metadata lists BLS. Check the contract terms before modelling.
6. **Terms of use** are still unread. Raw data stays private either way, but check whether publishing the market price with each forecast is allowed.

**Answered by checking the live API**
- An empty side is reported by `/markets` as bid `0.0000` or ask `1.0000` with size `0.00`. Store these as `null` in the `listing_*` fields, and add a test for it.
- Mortgage markets settle on Freddie Mac PMMS, first published value, despite the series metadata naming the New York Fed. Gas settles on AAA, TSA on the weekly average, and core PCE on the month-over-month change.

## Not included

Forecasting, paper trades, WebSockets (they need a key), and scoring forecasts against results. Results are captured as markets settle, and older ones are available from `/historical/markets`.

## Verification

**Stage 1 (Mac)**
1. `pytest` passes offline; then `pytest -m live`.
2. `python -m collector snapshot --series KXJOBLESSCLAIMS`: compare a few prices with the Kalshi website.
3. One full snapshot: every series present, `complete: true`, under 55 seconds, no 429s, disk usage in the header, peak memory well under 300 MB.
4. `git status` shows no snapshot files.

**Stage 2 (server)**
1. Two `tick` runs in the same slot make only one full snapshot, and its checksum doesn't change.
2. After an hour on the timer there are four full snapshots.
3. The backup sync copies them to the Mac, and a second run copies nothing.
4. If running by Thursday 2026-12-31, jobless claims close at 13:29 UTC: expect one-minute snapshots from 12:59 to 13:34. Otherwise use the next release.

**Stage 3 (server)**
0. Before turning it on, run `records` on a copy of the server's snapshots and inspect the output (`deploy/README.md`, section 9a).
1. Stop the timer for over 30 minutes and confirm a `collector_not_running` record appears.
2. Observed closes and settlements appear, including ones from before stage 3.
3. After UTC midnight the hash list is in the public repo, and `verify` passes on the server and on the Mac's backup.
