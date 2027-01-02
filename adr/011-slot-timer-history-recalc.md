# ADR-011 – Slot-Timer-Driven Single-Slot History Recalculation

**Date:** 2026-07-10 **Status:** Accepted — extends ADR-010 (slot timer),
ADR-006 (`EffyCoordinator` lifecycle), and the history path (ADR-003/004/008).
**Last updated:** 2027-01-02

**See also:** ADR-012 owns the range of the recent recalculation and the
"recalculated from" value, ADR-016 the live push and which slots are written,
ADR-020 when a slot is settled.

---

## Context

The live path was disabled 2026-07-09 (see `disabled/README.md`) until the
history path works correctly on its own. `EffyCoordinator` was kept as a reduced
shell specifically because its slot-aligned timer (ADR-010) was always intended
to be repurposed: instead of driving live event accumulation, it should compute
each slot, once, from the same underlying statistics the history path already
uses — "History nur für einen Slot" (history, but for exactly one slot).

Three concrete design questions came up while wiring this up.

---

## Decision 1 — one computation for the full and the recent recalculation

The core computation (unit resolution from the statistics metadata (ADR-003),
reading the data, per-slot `distribute_loss`) is identical whatever the range,
so it is one helper, `_compute_effective_slots`, shared by both:

- `async_recalculate_history` — the multi-day range `now − max_history_days`.
- `async_recalculate_recent` — a short recent range, which ADR-012 sizes
  dynamically, because a redistributed energy jump can touch more than one slot.

## Decision 2 — the recent write skips the long-term (hourly) statistic

`_write_recorder_statistics` computes the hourly `mean` as the average of
*every* slot value that hour contains. A write that holds only some slots of an
hour would put a wrong hourly `mean` over the correct one (ADR-004 overwrite
semantics), every 5 minutes.

`_write_recorder_statistics` therefore has `include_long_term: bool = True`, and
the recent recalculation passes `False`. Long-term (hourly) aggregation belongs
to `async_recalculate_history` (button/service), which sees every slot in each
hour at once. `short_term_cutoff` is optional (`None` = no filtering), since a
recent write is never old enough for the retention cutoff to exclude it.

**Exception, the closing hour.** The recorder rolls an hour up in the same
compile call that inserts the hour's last slot (the one starting at minute 55),
before the 5-minute event fires. That slot therefore enters the roll-up with the
recorder's own value, and the roll-up's `min`/`max` come from that one native
row, because HA's update of an existing row replaces every column and Effy's
rows carry no `min`/`max`. So when the last completed slot is the last of its
hour, the slot job rewrites that hour's long-term row after its recent
recalculation, under the same lock, from the 12 short-term rows read back
(`history.async_rewrite_hourly`; `mean` and `state` as the full history
recalculation writes them, no `min`/`max`). It is written once per hour; a
failure is logged and not retried. No second event subscription is needed: the
recorder's hourly event fires in the same compile call, before the commit,
together with the 5-minute event.

The history recalculation leaves every hour the recorder has not surely rolled
up to this rewrite, so it corrects a failed rewrite only for the hours it writes
itself. The slot job's rewrite is the writer of the open hour's row after a
history recalculation. A job started by the watchdog (no event proves the
compile) works as of 30 s earlier, so the slot it writes was compiled before its
imports are queued. A job started by the event that waited for the lock serves
only the slot of that event. *(Decided by the Lead Agent, not yet confirmed by
the human.)*

## Decision 3 — the recorder's event starts the slot job

A *slot job* runs the recent recalculation, triggered by the recorder's
`EVENT_RECORDER_5MIN_STATISTICS_GENERATED`.

The recorder compiles each slot about 10 s after its boundary and fires the
event from inside the compile, before its session commits. Two wall-clock
triggers of the recalculation are rejected: 5 s *after* the boundary cannot read
the last completed slot's power-family `mean`, and 5 s *before* the boundary,
two slots back (ADR-010's original timing), trades freshness for almost a whole
slot of margin.

- The job probes (`history.async_probe_last_slot_ready`: the slot before the
  last completed one has a `mean` and the last completed one has none, for any
  power-family sensor) every `PROBE_INTERVAL` = 1 s, at most `MAX_PROBES` = 5
  times, with an `await` on the event loop, and then runs once. A sensor with no
  data never delays it, a failing probe does not stop it.
- Two triggers for the same last completed slot run the job once; a newer event
  ends a still-probing job without its recalculation.
- A wall-clock **watchdog** starts a job only if none was started for `WATCHDOG`
  = 6 min. It is ADR-010's timer, which fires `SLOT_TIMER_LAG_SECONDS` = 5 s
  after each 5-minute boundary and checks this condition there.
- The first job after a restart is held until the first recorder event, because
  HA queues its catch-up compile of the slots missed during downtime at recorder
  start and may re-queue it in chunks: a job at the next boundary could insert a
  slot's row before the compile reaches it. The watchdog counts from setup
  before any job.
- One `asyncio.Lock` serialises the recent recalculation and the history
  recalculation (button); the second waits, it is not skipped.
- The Home Assistant minimum is 2026.3 (`hacs.json`).

`EffyCoordinator` keeps the end time of the last completed job in memory
(`_last_recent_run`, volatile, never persisted) and passes the derived
`trigger_since` to `async_recalculate_recent`, so that a jump which arrived
while no job ran is still applied (ADR-014). The parameter is optional. *(The
signature was decided by the Lead Agent and is not yet confirmed by the human.)*

## Decision 4 (open question, resolved) — could a live push replace the history write?

Raised while reviewing this design: if the live path is eventually restored (or
partially re-enabled) to *push* a computed value to `EffySensor`, would that
push, picked up by HA's own automatic statistics compiler, make the explicit
recent recalculation's write redundant?

**No.** `async_write_ha_state()` (and `hass.states.async_set`) always timestamp
the state change at the moment they're called — there is no public API to
backdate a live entity state into an already-closed slot. A push happening
shortly after a slot closes would be attributed by HA's own compiler to whatever
slot is *currently in progress at push time*, not the slot that was just
computed. Only the statistics import API (`async_import_statistics`, what
`_write_recorder_statistics` already uses) can write an arbitrary historical
timestamp directly into the statistics tables, bypassing the `states` table
entirely — which is exactly why the history code is built the way it is (see the
WARNING docstring of the `history` package on internal-API usage).

Conclusion: a live push is **additive** — it updates the currently displayed
value for whatever slot is in progress at push time — not a substitute for the
backdated 5-minute history write. ADR-016 implements that push.

---

## Consequences

- Historical graphs (5-minute resolution) for `effy_*` sensors stay current on
  their own, roughly once per slot, without any state-change activity on the
  input/output sensors — solving ADR-010's Problem C via the history path
  instead of live event accumulation.
- Long-term (hourly) statistics are kept current only for the hour that closes
  (Decision 2); older hours need a full `async_recalculate_history` run.
- A slot whose data the recorder has not compiled when the job runs is not
  written by that job (debug-logged); there is no partial or wrong write. A
  later recent recalculation whose range holds it (ADR-012), or a full history
  recalculation, picks it up.
