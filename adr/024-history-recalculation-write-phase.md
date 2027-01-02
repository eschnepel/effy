# ADR-024 – The Write Phase of the History Recalculation

**Date:** 2026-10-25 **Status:** Accepted 2026-10-25 (human). The human chose
option C and widened it (Decisions 1 to 5), and confirmed the details with Q1 =
A (exact equality) and Q2 = A (live states for every computed entity). Terms
follow `GLOSSARY.md`. **Last updated:** 2027-01-02

---

## Context

ADR-022's measurement on the Raspberry Pi 5 (28 history days, 2026-10-25): of
106.63 s, the write phase took 104.34 s (97.9 %), fetch 1.82 s, compute 0.41 s.
A run with about 60 days took 228 s for 236,112 rows. Both give about 0.96 ms
per short-term row, so the time is linear in the rows written, and a fixed cost
per recalculation is negligible. The hourly rows add to that figure; they are
not counted separately.

**Why a row costs a millisecond.** Effy hands the recorder its rows through
`async_import_statistics` (ADR-003/004), a public call that queues an
`ImportStatisticsTask`. For every row that task runs one `SELECT` for an
existing row at the same start time and then one `UPDATE` or `INSERT` as its own
statement, whether or not the value changed (Home Assistant core, `dev` branch,
`_import_statistics_with_session`; not checked against the Pi's release). Effy
calls it twice per series (short-term and hourly), 14 series, so 28 tasks,
queued at once; `_write_recorder_statistics` then awaits
`async_block_till_done`.

**Not known:** whether the other work the recorder has to do meanwhile (the
states of the whole instance, queued behind the 28 tasks) is noticeably delayed.

**Measured on the Pi, 2026-10-26** (Home Assistant 2026.10.4, Python 3.14,
SQLite, 28 days, two runs): the write phase took 106.10 s and 106.43 s for
109,242 rows, and the process used **106.14 s and 106.47 s of CPU in it**. The
recorder is therefore CPU-bound (one `SELECT` and one `UPDATE` per row through
the ORM), not waiting for storage: faster storage, bigger or smaller batches
would not shorten it, and only writing fewer rows does. Preparing and scheduling
the imports on the event loop took 0.1 to 0.46 s per series group; the longest
stretch the event loop was held was 0.46 s. Reading one series of about 8,000
stored rows took 0.09 to 0.13 s (about 1.6 s for 14 series), so the read the
decision relies on is cheap. That makes option D pointless for speed and leaves
C as the one lever.

## Options considered

| Option | Effect | Cost / risk |
| -- | -- | -- |
| A. Leave it | none; about 1 ms per short-term row, once per button press | a minute and a half to four minutes of recorder time per run |
| B. Say what is happening | an INFO line per finished series during the write, and the README says the button takes about 1 ms per row | no speed-up; the wait stops being mysterious |
| C. Write only rows that differ | one bulk read of the stored rows replaces one `SELECT` per row, and unchanged rows are skipped; near zero for a repeated run with unchanged settings | no gain when the settings changed (every value is new, which is the usual reason to press the button); an exact-equality rule for floats; a read of what is stored |
| D. Smaller batches | the recorder's other work is interleaved with the import instead of waiting behind it | no speed-up; more tasks; only worth it if the delay is shown to matter |
| E. Fewer rows | skip a series or a range | changes what Effy publishes (ADR-003/012/021): out of scope here |

## Decision

1. **Write only rows that differ, in both recalculations.** The history
   recalculation and the slot job (and the hour's long-term rewrite) read the
   stored rows first and hand the recorder only the rows that are new or
   different (a history run reads no hourly rows, see *Hourly rows*). The
   human's reason: the read is not the cost, the comparison is cheap, and the
   same rule serves the 5-minute path (about 230 rows a cycle that mostly equal
   what is stored).
1. **What "unchanged" means.** A stored row is unchanged if its `mean` equals
   the new value exactly and its `min`, `max` and `last_reset` are empty (the
   writer clears them, ADR-011; a native row that still carries them is
   rewritten). `state` and `sum` are not compared: Home Assistant 2026.10.4
   silently discards those types in `statistics_during_period` when the series'
   metadata has `has_sum` false (verified at tag `2026.10.4`; the first Pi
   record showed `state stored None` in every row and `rows unchanged 0`), and
   `state` is the row's own value by the writer's rule (5-minute: the mean;
   hourly: the last slot, which is in the mean). *(Option A, chosen by the
   human.)* A series whose stored unit differs from the new one is written in
   full (the import is what updates the metadata). *Known limit (inferred, not
   verified):* a native recorder row with the right `mean`, a null `state` and
   no `min`/`max` would count as unchanged; native rows of a `has_mean` series
   carry `min` and `max`, which the check catches.
1. **Fail safe.** If the stored rows cannot be read, everything is written, as
   before, and a warning says so. A read never makes a recalculation fail.
1. **`recalculated_from` is the earliest change.** The sensor reports the
   earliest slot whose stored value actually changed, not the start of the range
   that was recomputed (ADR-012). A written hourly row counts from the first
   slot of its hour, so one changed slot reports the start of its hour at the
   earliest (never later than the slot). A run that changes nothing reports
   `None`, which leaves the sensor alone. A slot or hour left to the slot job
   (ADR-020, the settled rule) is neither written nor counted as a change:
   `recalculated_from` and `rows unchanged` ignore it, and the timing record's
   first line says `hourly rows left for the slot job N`. *(What is said here of
   a slot or hour left to the slot job was decided by the Lead Agent and is not
   yet confirmed by the human.)*
1. **What does not change.** `touched_entity_ids` and `last_values` stay "every
   entity computed this run", so the live states of ADR-016 are still pushed for
   all of them; ADR-004's end state is the same for the rows a run is due to
   write (unsettled ones are left to the slot job, ADR-020); the values, the
   range and the recompute are untouched.
1. **Not planned:** progress lines per series (option B), smaller batches
   (option D), numpy and an executor job (ADR-022's outcome).

**What to expect, to be measured and not promised.** A repeated recalculation
with unchanged settings writes (almost) nothing; the cost becomes one read of
the stored rows (the detail block's jobs labelled `stored rows` show it). After
a change of settings every value is new, and the run costs what it did, about 1
ms per row.

**The race that is not one.** The read may miss a row the recorder has not
committed yet (the slot's native row, TASK-0006): a missing row counts as
"changed" and is written, as today. The read cannot make a row differ from what
is stored, so the failure direction is an extra write, never a missed one.

## Hourly rows

A history run does not read them. An hour is rewritten only if a change was
written in it, i.e. at least one of its 5-minute rows is written; the hourly row
itself is not compared (the human: "rewrite every hour affected by a change, no
compare for the hour itself"). An hour in which no 5-minute row was written is
not touched. Exception *(the Lead Agent's, awaiting the human)*: a slot older
than the short-term cutoff has no stored 5-minute row, so no change can be
detected there and its hour is rewritten. The slot job's hour rewrite
(`async_rewrite_hourly`) has no 5-minute comparison to go by, so it compares the
stored hourly rows, by the rule of Decision 2.

### A weighted hour

The PV share's hourly row is energy-weighted (ADR-027), so it depends on more
than its 12 five-minute rows. For a series with `weights` (only the PV share), a
history run also counts a change in the 5-minute rows of the effective series it
is computed from (`sources`) as a change in the hour, unless every slot of the
hour has the same value. The slot job compares the stored hourly row as for
every series, with the share's expected row energy-weighted, and recomputes the
share's hour over the whole hour, since the stored 5-minute rows cannot give the
weights back. Details: ADR-027. *(Decided by the Lead Agent, to be confirmed by
the human.)*

## The PV deltas and the running totals

The PV delta (ADR-027 decision 2) needs the stored *values* of the PV inputs'
effective series, and the rest of the calculation runs on the event loop. So for
those series, and only those, the stored 5-minute values come back with the
unchanged starts, converted to the new unit by the unit in the series' metadata,
and the delta is computed there. Every other series returns only its unchanged
starts. No additional recorder read, and the event loop is still held at most 1
s. *(The human, 2026-11-09.)*

**A second write mode.** The delta derivation (ADR-027) writes `has_sum=True`,
`has_mean=False` rows `{start, state, sum, last_reset}` to both tables, hourly
rows only for closed hours and 5-minute rows only up to the last completed slot.
It is not subject to the stored-rows check (it skips a series that already has
statistics) and runs only after a full history recalculation. The write of
`mean`/`state` rows is the one above. *(The human, 2026-11-07.)*

## Answered points

**Q1 — Exact float equality, or a tolerance?** *Decided A:* exact. A noise
difference of the last bit counts as a change and is written, costing a write
and moving `recalculated_from` earlier than it needs to. *B:* equal within a
relative 1e-9: no spurious change, but a stored value may stay a hair off the
computed one.

**Q2 — Live states stay pushed for every computed entity (Decision 5).**
*Decided A:* yes, so an entity does not stay `unknown` after a restart because
its rows happened to equal the stored ones. *B:* push only entities with a
changed row.
