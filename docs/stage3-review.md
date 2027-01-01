# Stage 3 review findings

The 11 findings from the two Claude code reviews of PR #1 (branch `stage-3`), worked
through one at a time. Each one is judged as:

- **Real bug**: wrong data, a crash, or a broken rule from the plan. A test that fails
  because of the bug comes first, then the fix, in its own commit.
- **Needs Arjun**: a real bug whose fix would change `storage.write_once`, how hash lists
  are written, `publish_hashes.sh`, the systemd units, or the tick's order, lock or time
  budget. The failing test is written and shown failing, the fix is proposed here, and
  nothing is applied.
- **Doesn't apply**: the reviewer misread the design. No code change.
- **Minor**: style, naming, refactors. No code change.

Line numbers are those the review named, on the branch as it was reviewed.

## F1. A failed lifecycle run saves a half-updated checkpoint

- **Where:** `collector/lifecycle.py:119`
- **Problem:** `lifecycle.update` changes the checkpoint's `markets` dict in place. If a
  run's group raises partway (for example `ENOSPC` in `_write`), the markets are already
  updated but `through` isn't, and the gap step then saves that checkpoint. The run is
  replayed next tick, sees no change, and the record is never written.
- **Suggested fix:** work on a copy of `markets`, or put back the original checkpoint
  when the lifecycle step raises.
- **Status:** real bug (records lost for good), fixed in `2adea8c`: `lifecycle.update`
  works on a copy of `markets`. Test: `test_a_lifecycle_run_that_fails_partway_loses_no_records`
  (failed before the fix with no record after the replay).

## F2. The gap step reads every burst and failed header outside the budget

- **Where:** `collector/gaps.py:98`
- **Problem:** `_Attempts` reads the header of every burst and failed file from the
  checkpoint on before the first budget check, and again each tick until caught up.
  After `state/` is lost with a long history, a tick can run past the minute and the
  next minute is skipped.
- **Suggested fix:** read headers only for the minutes this call will check, and check
  the budget before building them.
- **Status:** real bug (a skipped tick loses a minute's data, breaking the plan's "a
  long catch-up can never make the collector miss a minute"). **Needs Arjun:** the fix
  changes how the time budget is applied. Test:
  `test_no_headers_are_read_when_the_budget_is_already_spent`, marked
  `xfail(strict=True)` until the fix lands. It reads 41 headers (40 burst, 1 failed)
  with no time left; it should read none.
- **Proposed fix (not applied):**
  1. In `gaps.update`, call `out_of_time()` before listing runs; if it's already true,
     return the checkpoint unchanged with `done=False`.
  2. Make `_Attempts` lazy: at construction, keep only the full slots and minutes
     (from file names, no reads) and the burst and failed paths grouped by minute.
     Read a minute's headers the first time the slot or minute loop asks about that
     minute, and cache them. Header reads then happen inside the budgeted minute
     loop, at most a few per checked minute, and the slot loop reads failed headers
     only for slots that have no full file.
  3. Remove the `xfail` marker; the test must then pass.
- **Decision (Arjun):** leave the test marked `xfail` and file a GitHub issue for the fix.
- **Decision (Arjun, 2026-12-31):** fix it after all, as proposed. Done in `3173952`, before
  any issue was filed, and the `xfail` mark is removed. A second test,
  `test_headers_are_read_only_for_minutes_that_need_them`, shows that with time to spare
  only the 25 burst headers in the event's window are read, each once; on the code before
  the fix it read 26, including a failed header for a slot that had a full file.

## F3. The records command holds the run lock with no time budget

- **Where:** `collector/__main__.py:85`
- **Problem:** `python -m collector records` calls `records.update` with no start time,
  so lifecycle and gaps have no budget, and it holds the run lock throughout. Run on the
  live data folder, every tick in that time is skipped and collects nothing.
- **Suggested fix:** give `records` the tick's budget, or release the lock between steps,
  and say in README.md that the command is meant for copies.
- **Status:** real bug (run on the server's folder, it makes ticks skip and lose
  snapshots, breaking the same plan rule as F2). **Needs Arjun:** the fix changes the
  lock and time budget. Test: `test_the_records_command_stops_before_the_next_tick`,
  marked `xfail(strict=True)`. With a replay that runs 70 s from 12:30:05, `records`
  still has time left after the 12:31 tick should have started (`[False]`, expected
  `[True]`).
- **Proposed fix (not applied):**
  1. In `_records`, give each pass the tick's rule: lifecycle and gap work stop at
     second 50 of the minute the pass started in (`started = clock.monotonic()` minus
     the seconds already into that minute). The lock is then free before the next
     tick starts. The hash list step stays unbudgeted, as in the tick.
  2. Loop: when a pass isn't caught up, release the lock, wait until a few seconds
     into the next minute and the lock is free (so a tick goes first), then run the
     next pass. On a copy, where no tick runs, a big backlog is still worked through,
     in 50-second passes.
  3. In README.md, say that the timer already runs these steps on the server, and that
     `records` is for copies; on the live folder it waits for ticks.
  4. Remove the `xfail` marker; the test must then pass.
- **Decision (Arjun):** README.md now says `records` is for copies of the data
  (`59db753`). The code fix is left open: the test stays marked `xfail`, and a GitHub
  issue is to be filed.
- **Decision (Arjun, 2026-12-31):** fix it after all, as proposed. Done in `9078602`, before
  any issue was filed, and the `xfail` mark is removed. Details the proposal left open:
  the next pass starts 10 s into the next minute; if a run still holds the lock then,
  `records` tries again each second for up to 120 s, then exits with 2 and still lists
  what it wrote; a first pass that finds the lock busy exits with 2 at once, as before.
  The `xfail` test was rewritten, since its replay never caught up and would now run
  forever: it checks that the budget ends at 12:30:50 for a pass begun at 12:30:05, that
  the lock is free while `records` waits, and that the second pass starts only after a
  tick holding the lock until 12:31:12 lets go. A new test covers the 120 s limit, and
  `test_the_records_command_lists_what_it_wrote` now uses a fake clock 5 s into a
  minute, so it never waits for real.

## F4. verify against a clone of the hash repo always fails

- **Where:** `collector/hashes.py:49`
- **Problem:** `read_lists` reported every entry that isn't `YYYY-MM-DD.sha256` as a list
  problem, so a clone's `.git` and `README.md` made `verify` fail.
- **Suggested fix:** skip dot-entries and files not ending in `.sha256`, still report a
  `.sha256` file with a bad name, and test with a real clone.
- **Status:** real bug, fixed in `932d13b`. Tests:
  `test_verify_works_against_a_clone_of_the_hash_repo`,
  `test_only_sha256_files_are_lists_but_bad_list_names_still_fail`.

## F5. verify on a backup that lags the lists reports MISSING

- **Where:** `collector/hashes.py:135`
- **Problem:** every listed path absent from `--snapshots-dir` is reported missing. List D
  is published just after midnight UTC and covers files to 23:59, but the Mac backup runs
  at 15, 19, 23 and 03 UTC, so between about 00:05 and 03:00 UTC the newest hour of
  yesterday isn't in the backup yet.
- **Suggested fix:** treat listed files newer than the copy's newest file as "not backed
  up yet", or document checking only lists older than the last backup.
- **Status:** doesn't apply. A listed file that isn't in the copy is missing from it, and the plan makes that a failure; calling the newest ones "not backed up yet" would also hide real deletions at the end of a backup, and the lag only shows if verify runs between about 7 and 10 PM ET, before that night's backup. No code change.
- **Decision (Arjun):** section 9d now says to run verify after the 10 PM ET backup
  or the next day (`9537176`). No code change.

## F6. .DS_Store and rsync temp files fail verify

- **Where:** `collector/hashes.py:142` (`storage.data_files`, `collector/storage.py:111`)
- **Problem:** every file but `.tmp-*` counts as data, so Finder's `.DS_Store` or rsync's
  in-progress `.name.XXXXXX` files become `CANNOT DATE NAME` entries and fail the run.
- **Suggested fix:** skip dot-files other than the collector's own `.tmp-` files.
- **Status:** doesn't apply. Your rule is that verify fails on any file under `snapshots/` whose name it can't date; `.DS_Store` and rsync's temporary files are such files, and skipping dot-files would let an unknown file through unchecked. No code change.
- **Decision (Arjun):** skip files named exactly `.DS_Store`; every other file whose
  name can't be dated, other dot-files included, still fails verify. Done in
  `f7f1b59`. Test: `test_ds_store_files_are_skipped_but_other_dot_files_still_fail`
  (failed before with `CANNOT DATE NAME: .DS_Store`).

## F7. An interrupted publish leaves the clone dirty for good

- **Where:** `deploy/publish_hashes.sh:72`
- **Problem:** if `cp`, `git add` or `git commit` fails after copying, or the unit is
  killed, the copied lists stay in the clone, and from then on line 38 refuses every run
  ("uncommitted changes or untracked files"). The README's recovery is for GitHub edits,
  and its `reset --hard` doesn't remove untracked files.
- **Suggested fix:** on any failure after copying, put the clone back; document recovery
  for this refusal.
- **Status:** real bug (publishing stops for good after one failed run, and the
  documented recovery doesn't clear it). **Needs Arjun:** the fix changes
  `publish_hashes.sh`. Test: `test_a_run_that_fails_after_copying_does_not_stop_publishing`,
  marked `xfail(strict=True)`. A pre-commit hook that fails once stands in for a full
  disk; the next run is then refused with "the clone has uncommitted changes or
  untracked files".
- **Proposed fix (not applied):**
  1. In `publish_hashes.sh`, just before the copy loop, set
     `trap undo EXIT` and `trap 'exit 1' TERM INT HUP`, where `undo` runs
     `git reset --quiet -- "${new[@]}"` and `rm -f -- "${new[@]}"`. Clear the EXIT trap
     (`trap - EXIT`) right after the commit succeeds, so a failed push keeps its commit
     as it does today.
  2. A `SIGKILL` (systemd's last resort after a timeout) can't be trapped, so also add to
     "If the publisher refuses" in `deploy/README.md`, for "uncommitted changes or
     untracked files":
     ```
     sudo -u hashpub -H git -C /var/lib/hashpub/hash-repo status --short
     sudo -u hashpub -H git -C /var/lib/hashpub/hash-repo reset --quiet
     sudo -u hashpub -H git -C /var/lib/hashpub/hash-repo clean -n -- '*.sha256'
     sudo -u hashpub -H git -C /var/lib/hashpub/hash-repo clean -f -- '*.sha256'
     sudo systemctl start publish-hashes.service
     ```
     Run `clean -f` only if `clean -n` listed nothing but lists the collector has.
  3. Remove the `xfail` marker; the test must then pass.
- **Decision (Arjun):** apply the proposed fix and the README recovery. Done in
  `94289a3`, and the `xfail` mark is removed. One change from the proposal: `undo`
  leaves any list already in HEAD, so a run stopped just as its commit finishes
  keeps the commit for the next run to push. The first version deleted it, which
  `test_a_run_stopped_as_the_commit_finishes_keeps_the_commit` caught. The README
  recovery also covers an `index.lock` left by a killed run.

## F8. A restore doesn't bring back hashes/, so lists collide

- **Where:** `deploy/README.md:340`
- **Problem:** the restore steps put back `snapshots/` only. On a rebuilt server, the
  first tick lists every restored file again under yesterday's date; if the hash repo
  already has that day's list, the publisher refuses every hour ("differs from the
  collector's copy").
- **Suggested fix:** in the restore procedure, copy the `*.sha256` files from a clone of
  the hash repo into `/var/lib/collector/hashes/` before starting the timer, and test that
  a restored folder lists nothing again.
- **Status:** real bug (publishing stops for good after a documented restore), fixed in
  `79456e2`: the restore section of `deploy/README.md` now copies the published lists
  back before the timer starts, checks them with `cmp`, and says what to do if the new
  server already wrote one of those days. Test:
  `test_a_restored_server_gets_its_lists_back_and_keeps_publishing`. It replays a
  same-day rebuild: with snapshots only, the publisher refuses ("2030-01-02.sha256 in
  the clone differs"); with the lists put back, no list is written again and the
  publisher succeeds. Its README check failed before the fix.

## F9. An unreadable list crashes the hash step and verify

- **Where:** `collector/hashes.py:53`
- **Problem:** `read_lists` calls `read_text` with no error handling, so a list with
  invalid UTF-8, a permission error, or a folder named like a list raises from
  `write_due_list` every tick, and `verify` ends in a traceback.
- **Suggested fix:** catch `OSError` and `ValueError` per file in `read_lists` and record
  a problem; `write_due_list` already logs problems and goes on.
- **Status:** real bug (a crash). **Fixed in part** in `f074e75`: `read_lists` reports
  an unreadable list as `cannot read`, so verify fails with a report, not a traceback,
  and still checks the other lists. `write_due_list` still writes nothing while a list
  can't be read, as before, but the error now names the list. Tests:
  `test_an_unreadable_list_fails_verify_without_a_traceback` (raised
  `UnicodeDecodeError` before the fix) and
  `test_an_unreadable_list_stops_new_lists_with_a_clear_error` (raised a bare decoding
  error before). **Needs Arjun** for the rest: whether the hash step should carry on
  past an unreadable list. That changes how hash lists are written.
- **Proposed fix for the rest (not applied):** keep stopping, and document the recovery
  rather than carry on. If the step carried on, the next list would list again every
  file from the unreadable one; and the publisher refuses anyway, since that list now
  differs from its published copy. So add to `deploy/README.md`, "If the publisher
  refuses": put the published copy back with
  `sudo install -o collector -g collector -m 444 /var/lib/hashpub/hash-repo/DAY.sha256 /var/lib/collector/hashes/`
  after moving the damaged one aside. The next tick then writes yesterday's list, which
  covers every file not yet listed (days missed in between get no list of their own).
  The Mac's daily hash-list alert already makes the stop visible.
- **Decision (Arjun):** keep stopping, and add the README recovery only. Done in
  `adcf294`: section "If a hash list is damaged" in `deploy/README.md`. Test:
  `test_a_damaged_list_is_put_back_from_the_hash_repo`.

## F10. records.json grows forever and is rewritten twice a tick

- **Where:** `collector/records.py:61`
- **Problem:** the lifecycle checkpoint keeps every market ever seen, and `records.update`
  saves after lifecycle and again after gaps on every tick. It was 136 KB after one day.
- **Suggested fix:** save once per tick and only when changed, and drop markets that are
  settled and no longer listed.
- **Status:** minor. It's a cost, not wrong data, a crash or a broken plan rule (`state/` is disposable): at 25,000 markets the file is 5.3 MB (212 bytes each), and one read plus two saves took 41 ms on the Mac, a few tenths of a second on the e2-micro, well inside the 50-second budget, though about 10 MB of writes a minute. Worth a later change (drop finalized markets, save once a tick); no code change now.

## F11. Markets first seen already closed are flagged as observed

- **Where:** `collector/lifecycle.py:89`
- **Problem:** for a first sighting, `was_closed` and `was_settled` are false, so
  `observed_close` and `observed_settlement` come out true though no change was seen.
  On real data, all 114 backfilled records carried both flags.
- **Suggested fix:** set both flags to false for `first_seen` records.
- **Status:** real bug (wrong data: the plan says such a market "has no observed
  time"), fixed in `a7b02f2`: first sightings carry neither flag; README.md and
  `docs/collector-plan.md` say so. Test: `test_a_market_first_seen_already_closed`,
  changed to expect no flags (it failed before the fix with `observed_close` true),
  and extended: a settlement seen later, between two sightings, is still flagged.
  Lifecycle files already written on a copy keep their old flags; none exist on the
  server yet.

## Review of PR #2 (the F2 and F3 fixes)

The Claude code review of PR #2 found two more problems in the new `records` loop, both
real bugs, fixed test-first on the same branch at Arjun's request.

### R1. records could take the lock late in a minute and run past the next tick

- **Where:** `collector/__main__.py`, `_records_pass`
- **Problem:** a pass started whenever the lock was free, even at second 58: on the first
  try, or while waiting for a tick that let go of the lock late. Lifecycle and gap work
  then stopped at once, but reading and saving the checkpoints and listing files still ran
  under the lock and could reach :00, so that minute's tick was skipped.
- **Fix:** `f65a1d4`. A pass starts only before second 50; after that, `records` waits
  until 10 s into the next minute. The lock wait is now measured in elapsed time,
  since it can span those pauses. Tests:
  `test_the_records_command_waits_to_start_late_in_a_minute` (before the fix the pass
  started at 12:30:55) and `test_the_records_command_never_takes_the_lock_after_second_50`
  (before the fix it started at 12:31:58, two seconds before the 12:32 tick);
  `test_the_records_command_gives_up_if_the_lock_stays_busy` now checks it never tries at
  second 50 or later and gives up 120 s after first finding the lock busy.

### R2. records stopped after one pass when any step failed

- **Where:** `collector/__main__.py`, the `records` loop
- **Problem:** any step error ended the loop after one budgeted pass, about 45 s of
  work, so a hash list step failing on every pass (an unreadable list, the F9 case)
  left lifecycle and gaps half done, and the message named only the failed step.
- **Fix:** `01010cf`. Passes go on while a step that worked is still behind; a step that
  fails on every pass is given up on once the others are done. It then exits with 1,
  naming the failed steps and any that aren't caught up. Tests:
  `test_a_failing_step_does_not_stop_the_others_catching_up` (before the fix, one pass)
  and `test_records_says_which_steps_are_not_caught_up` (before the fix, no such line).
