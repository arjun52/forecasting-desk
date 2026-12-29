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

**Did:**

**Decided:**

**Surprised / learned:**
