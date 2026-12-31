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

## Day 3, Dec 30

**Did:** Built stage 3 locally as PR #1, in a separate git worktree so work in
progress couldn't reach the Mac's backup job. It adds lifecycle records (when
markets close or settle), gap records for missed snapshots, a daily list of
SHA-256 hashes of every file, a `verify` command, and an hourly publisher that
pushes the lists to a separate public repo. On a copy of real data it wrote a list
of 6 files, 114 lifecycle records and one gap record for the 11 slots after the
copy ended. `verify` failed on a flipped byte, a deleted file and a name it
couldn't date.

**Decided:** Publishing runs as its own user, with a deploy key for the hash repo
only, so the collector can't push and the key can't touch the code repo. Hashing
runs first and doesn't depend on the other record steps. Nothing touched the
server until after Thursday's jobless claims close. In the review, any fix that
changed how files are written, the publisher, the systemd units, or the tick's
lock and time budget needed my decision first.

**Surprised / learned:** Two `/code-review` passes found 11 issues in code whose
tests all passed, and eight were real bugs. On real data, all 114 backfilled
lifecycle records were wrongly flagged as observed closes and settlements, and one
failed publish would have stopped publishing for good. Six were fixed before
merging, each with a failing test written first. Two, F2 and F3, are about the
time budget and were left as tests marked to fail until they're fixed.

## Day 4, Dec 31

**Did:** Checked the first real burst, around the jobless claims close at 8:29 AM
ET. Every minute from 7:59 to 8:34 had a file: 33 one-minute bursts plus three
full snapshots, all complete and with no errors, each starting under a second into
its minute. The markets show as active at 8:28 and closed at 8:29. Then I merged
PR #1 and deployed stage 3. The collector was stopped for 12 seconds, and all 243
earlier snapshots kept the same hashes. The first hash list, 103 files from Dec 29
and 30, reached the public hash repo at 5 PM ET. `verify` matched all 103 on the
server and on my Mac's backup, and there were no gaps.

**Decided:** Deploy only after the burst check, and run stage 3 on a copy of the
server's data first. That copy found the 8:29 close from the snapshots alone.
Claude ran the deploy, but every command that changed the server or GitHub was
shown to me first and needed my OK. F2 and F3 were merged as known failing tests,
and I'm fixing them next.

**Surprised / learned:** Two Claude sessions ended up with the same deploy. The
second one found files on the server that the first had written a minute earlier,
traced them to the other session, and stopped before changing anything. Nothing
stops two sessions from acting on the same server at once, so it's worth checking
before handing one a server task.
