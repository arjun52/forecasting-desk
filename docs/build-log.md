# Build log

## Day 1, Dec 28

**Did:** Planned a read-only Kalshi collector in plan mode. The plan went
through three revisions before any code, then got built in stages with a
review after each. It checks every minute and takes a full snapshot, a
one-minute burst near a market's close, or nothing.

**Decided:** Snapshot files are written once and made read-only. Gaps are
never filled in, and will be recorded in stage 3, so the record stays
honest. The collector needs an always-on server because order book history
can't be recovered later.

**Surprised / learned:** Claude's "done" isn't proof. Verifying behavior
myself and asking what it didn't test caught more than reading the code.
161 tests pass, and jobless claims prices matched Kalshi's site to the
cent. That evening's data showed a sharp cliff, about 49% for claims
reaching 190k but only 11% for 195k.

## Day 2, Dec 29

**Did:** Deployed the collector to a Google Cloud e2-micro VM. SSH only works
through Google's tunnel, and a direct connection to the server times out. The
first automatic snapshot had all 508 open markets across the 12 series. Backups
to my Mac run four times a day, with an alert if one fails or the data goes
stale. The first copies matched the server's files exactly.

**Decided:** Auto mode for local work, with ask rules on ssh, scp, rsync and
gcloud. Rewind can't undo actions on a remote server or in the cloud, so those
are the commands where I want to see each one before it runs. I used Google's
tunnel instead of allowing one IP address, because mine will change at school.
Backups run several times a day instead of weekly, because order book data can't
be recovered if the server's disk fails.

**Surprised / learned:** The collector worked on its first Linux run. The only
thing that stopped the install was its own safety check. It expected the hostname
`collector`, but the server reported `collector.us-east1-b.c...internal`, so the
check was changed to expect the full name. Claude's report said everything passed
but left out the direct SSH test, the zone check and the first-run details until
I asked. It also told me the first backup alert never appeared, and my own
screenshot showed that it had. From now on I check Claude's reports against the
plan's verification list instead of trusting its summary.
