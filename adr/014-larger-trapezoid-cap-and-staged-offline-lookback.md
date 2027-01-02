# ADR-014 – Larger Trapezoidal Cap, and a Staged (Not Unbounded) Offline-Anchor Lookback

**Date:** 2026-07-13 **Status:** Accepted — amends ADR-012
(`TRAPEZOID_MAX_MINUTES`) and ADR-013 Decision 5 (`RECENT_RECALC_WINDOW`,
`_fetch_last_valid_state_before`). **Last updated:** 2027-01-02

**See also:** ADR-015 refines Decision 3: the lookback is skipped when the fetch
window has no recovery in it, and a coordinator-level cache answers most
lookbacks without a recorder query.

---

## Context

Two related issues surfaced after ADR-013 shipped:

1. **Visible oscillation in derived-power data.** Real low-resolution energy
   meters often only tick every 20–90 minutes (their display resolution is
   coarser than what changes in a few minutes). With
   `TRAPEZOID_MAX_MINUTES = 15`, every such tick's delta was compressed into
   just the last 15 minutes before it arrived — combined with ADR-013's
   zero-fill (the prefix before that 15-minute window is now explicitly written
   as 0, not left blank), the result is a stark, repeating "0 for ~30–75
   minutes, then a spike for 15 minutes" pattern — an oscillating line, not the
   smooth curve a roughly-constant real power draw should produce.

1. **A Home Assistant bootstrap timeout**, reported directly:

   ```
   WARNING (MainThread) [homeassistant.bootstrap] Setup timed out for
   bootstrap waiting on {<Task ... EffyCoordinator._async_recalculate_recent_and_report()
   ...>, <Task ... ButtonEntity._async_press_action() ...>, ...} - moving forward
   ```

   Root cause: ADR-013's `_fetch_last_valid_state_before`, once triggered (the
   small `RECENT_RECALC_WINDOW` fetch's first entry is invalid), ran a single
   unbounded, descending query across the *entire* configured `max_history_days`
   (28 by default). Right after a Home Assistant restart, many energy-family
   sensors can plausibly all have an invalid first entry in their small window
   at once — their owning integrations simply haven't reconnected yet —
   independently triggering this expensive lookback for every one of them, at
   the worst possible time (mid-bootstrap).

Fixing (1) by simply raising the cap made (2) more likely to matter more often
too: a larger cap means more "is this actually a long-but-normal gap, or an
offline one?" situations for the lookback to resolve.

---

## Decision 1 — `TRAPEZOID_MAX_MINUTES` raised from 15 to 120 minutes

The distribution window for a normal (non-offline) counter jump is now capped at
120 minutes instead of 15. This comfortably covers realistic low-resolution
reporting intervals (20–90 minutes) without compressing them into an
artificially short, artificially high-rate window — the direct fix for the
oscillation. It remains a firm cap, not "however long it takes": a gap longer
than 120 minutes (with no offline indication in between) still gets capped to
the last 120 minutes, with the prefix before that zero-filled (ADR-013 Decision
4's rule, unchanged in kind, just operating at a larger scale now). A genuinely
offline gap remains uncapped regardless of this value, exactly as before.

## Decision 2 — `RECENT_RECALC_WINDOW` decoupled from `TRAPEZOID_MAX_MINUTES`

Before this, both `RECENT_RECALC_WINDOW` (how many slots the slot-timer- driven
recalc rewrites each cycle) and `_RAW_HISTORY_BOUNDARY_MARGIN` (how much *extra
raw history* is read to correctly anchor that smaller write) were defined by the
same formula, `TRAPEZOID_MAX_MINUTES + 5`. That was fine at a 15-minute cap (~20
minutes either way) but would have meant both silently growing to ~125 minutes
with Decision 1's new cap — reintroducing almost exactly the write-volume cost
(and the "`recalculated_from` always shows the window size" symptom) ADR-013
shrank `RECENT_RECALC_WINDOW` away from in the first place, just at a different
size.

These two constants now serve genuinely different purposes and are sized
independently:

- **`_RAW_HISTORY_BOUNDARY_MARGIN`** stays tied to `TRAPEZOID_MAX_MINUTES` (now
  ~125 minutes) — this is a single, bounded, indexed range *read* of one
  entity's raw history, not a write, and not the kind of cost that caused the
  bootstrap timeout. It needs to scale with the cap so a normal transition's own
  start stays visible.
- **`RECENT_RECALC_WINDOW`** stays fixed at 20 minutes, regardless of the cap.
  It controls how many slots get *rewritten* every ~5-minute cycle — a real,
  recurring write-volume cost, unrelated to how wide a single transition's
  window is allowed to be.

**The rewrite range follows a newly arrived jump.** Rewriting only the last 20
minutes is not enough: a jump that takes longer to arrive leaves the older slots
of its distribution at 0 until a full recalculation. That is the *normal* case
for low-resolution meters, not an edge case: observed in production on
`BMS Batterie Ladung derived` (a BMS charge counter at 0.01 kWh resolution,
ticking every 19–35 minutes), every 10 Wh tick showed only as a short bump at
the right rate between flat zeros, and the area under the derived power was
about half of the raw energy (30.2 Wh vs. 60 Wh for 6 ticks in a reproduction).
The *rate* was right, the *energy* was not. A manual full recalculation produced
the correct series, so only the rewrite range was too narrow. So:

1. **Idle cycles** rewrite the last `RECENT_RECALC_WINDOW` only.
1. **A jump extends the range.** For every energy-family sensor, each *real
   jump* (a transition between two valid readings with `delta > 0`) **or offline
   recovery** (the first valid reading after an offline stretch, including
   `delta == 0` and a counter reset) whose end `t2` lies within the trigger
   window before `now` moves the rewrite start back to the slot containing that
   event's distribution-window start: `t1` (uncapped) for an offline recovery,
   `max(t1, t2 − TRAPEZOID_MAX_MINUTES)` for a normal jump. Zero-delta and reset
   transitions between two directly consecutive valid readings, and the
   synthetic "now" continuation (ADR-013), are not triggers. Offline recoveries
   count whatever their delta, because a full recalculation zero-fills the
   outage (ADR-013 Decision 4) and the recent path must give the same result.
1. **The extended start is global**: the minimum over all sensors, applied to
   all sensors and all three series (effective, derived power, smoothed) of that
   cycle. Never per entity: `distribute_loss` needs every sensor's reading for a
   slot, so a narrower range for one sensor would run the waterfall on a subset
   and overwrite correct older rows with wrong ones.
1. **Bounded**: never earlier than `now − RECENT_REWRITE_MAX_LOOKBACK` (1 day).
   A longer offline gap is corrected by the next full history recalculation.
1. **One source of truth for jump detection**: the transition detection of
   `calculation.trapezoidal_slot_contributions` is a shared private helper, and
   the pure `calculation.trapezoidal_jump_windows` exposes each event's
   `(t2, window_start)` from it (ADR-000 §3).
1. **Raw-history margin**: `_RAW_HISTORY_BOUNDARY_MARGIN` is applied before the
   *extended* start, so jumps overlapping the range see their own start.
1. **Testable invariant**: after every cycle at time `T`, each closed slot the
   cycle wrote equals what a full history recalculation at `T` would produce,
   and the area under the derived power over a jump equals the jump's delta.
1. **The trigger window follows the last completed cycle.** A jump that arrived
   while no cycle ran (restart, long blocking, suspended host, failed cycles)
   must still extend the range (reproduced: no cycles from 11:55 to 12:40 stored
   0.0418 kWh instead of 0.0600 kWh). An event triggers when
   `trigger_from <= t2 <= now`, with
   `trigger_from = min(now − window, max(trigger_since, now − RECENT_REWRITE_MAX_LOOKBACK))`
   (`calculation.recent_trigger_from`). `trigger_since` is the `now` of the last
   cycle that **completed without raising**, kept in memory by the coordinator
   (never persisted; advanced with `max()` because cycles may overlap). On the
   first cycle of a session a one-off catch-up of `RECENT_REWRITE_MAX_LOOKBACK`
   is used (`history.recent_trigger_since`). The first raw fetch of a cycle
   starts `_RAW_HISTORY_BOUNDARY_MARGIN` before `min(base start, trigger_from)`,
   or an older jump would not be visible at all. At the normal cadence this
   changes nothing.

*(Items 1–7 in their design details, the parameter shape of `trigger_since` and
the "last completed cycle" rule were decided by the Lead Agent and are not yet
confirmed by the human.)*

The recent recalculation writes only short-term statistics. Hourly values come
from a full recalculation and, for the hour that just closed, from the slot
job's rewrite (ADR-011 Decision 2). The base start is not aligned to a slot
boundary, so the effective base range is 15 minutes of closed slots.

---

## Decision 3 — `_fetch_last_valid_state_before` staged: 30 min → 1 day → full history

Replaces ADR-013's single jump straight to `max_history_days`. Tries
`_OFFLINE_ANCHOR_LOOKBACK_STAGES` (30 minutes, then 1 day) first, each a
bounded, `limit`-capped, descending query; only if *both* come up completely
empty does it fall back to searching the entire configured `max_history_days`
(still `limit`-capped). This is the fix for the reported bootstrap timeout:
instead of every simultaneously-affected sensor running one unbounded, days-long
scan at boot, most resolve at the 30-minute or 1-day stage — a small fraction of
the cost — with the full, expensive search reserved for the genuinely rare case
(a sensor offline for more than a day). This function is still only invoked for
a sensor that's actually invalid right at the point the regular fetch starts — a
merely slow-ticking, still-online sensor never reaches it at all, since
`include_start_time_state=True` already finds its true last reading for free in
the regular fetch, however old that reading is.

**Refinement — only search when the window also contains a recovery.** The
trigger above ("the window's first entry is invalid") isn't quite enough by
itself: a sensor that stays invalid for the *entire* window — e.g. a battery
empty all night, if its integration reports the discharge sensor as unavailable
rather than a valid 0 — would otherwise re-trigger this lookback on *every
single cycle* for as long as the outage lasts, even though the anchor it finds
is never actually used: with no valid reading following the invalid stretch
anywhere in that window, `trapezoidal_slot_contributions` never forms a
transition from it (no recovery to anchor), and the "currently invalid" sensor
also doesn't qualify for the synthetic now-continuation (that requires the
sensor to be currently *valid*, ADR-013). So the caller now also checks whether
the fetched window contains at least one valid reading anywhere (a genuine
recovery within this specific window) before searching at all. In practice: no
search runs while the outage is ongoing and nothing has changed; exactly one
search runs on the cycle the sensor's first post-outage reading actually
arrives.

---

## Consequences

- Derived-power data for low-resolution energy meters (20–90 minute tick
  intervals) is now a smooth curve reflecting the actual average rate over each
  real interval, not a repeating zero/spike oscillation.
- The regular per-cycle raw-history read grows from ~20 minutes to ~2 hours of
  one entity's history — a single bounded, indexed range query, not the kind of
  cost this ADR is otherwise reducing.
- `RECENT_RECALC_WINDOW` is unchanged at 20 minutes, so an idle cycle writes no
  more than before. The larger cap does raise the rows rewritten on a cycle
  where a jump arrived, because the rewrite reaches back over the jump's
  distribution window (Decision 2).
- The `_fetch_last_valid_state_before` lookback — previously capable of
  triggering a Home Assistant bootstrap timeout when many sensors hit it
  simultaneously — now resolves the overwhelming majority of real-world cases (a
  blip, an overnight outage, an HA restart) within a 30-minute or 1-day query,
  reserving the expensive full-history search for a sensor genuinely offline
  longer than a day.
- A sensor that's continuously invalid for an extended stretch (e.g. a battery
  reported as unavailable, not 0, all night while empty) no longer re-triggers
  this lookback on every single cycle for the whole duration — only once, on the
  cycle its first post-outage reading actually arrives (Decision 3's
  refinement).
- On a cycle where a normal jump arrived, up to ~28 slots per sensor per series
  are rewritten instead of 4 (a jump stays inside the 20-minute trigger window
  for ~4 consecutive cycles); an offline recovery can reach back up to a day
  (Decision 2). Idle cycles cost the same.
- The first cycle after every Home Assistant start reads up to one day (plus
  margin) of raw history per energy sensor and rewrites back to the earliest
  jump or outage of that day if any sensor had one — up to ~288 slots per sensor
  and series, once per start. This is accepted for closing the restart gap; it
  runs as a background task close to Home Assistant's bootstrap, so if bootstrap
  warnings (Context 2) reappear, this catch-up is the first suspect.
