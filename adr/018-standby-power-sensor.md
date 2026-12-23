# ADR-018 – Standby Power Estimate from Drain Intervals

**Date:** 2026-10-13 **Status:** Accepted 2026-10-17 (human) — every open
decision was taken by the human on 2026-10-13 and is wired into the text; the
human confirmed the ADR on 2026-10-17, Stage 2 of TASK-0005 starts. Terms follow
`GLOSSARY.md`.

---

## Context

Chargy (sibling project) needs the system's **standby power**: the power the
battery system itself draws to keep running. It currently estimates it from
state-of-charge idle runs. Effy sees every flow and the raw readings, so the
question is whether Effy can provide it as a sensor instead.

**What Effy does with standby power today.** Standby power leaves the system and
reaches no output, so it is never measured separately: it is part of the
**loss** (ADR-001, ADR-005). `tests/test_standby_scenario.py` pins this:

- In a slot with only 12 W of standby draw, the whole 12 W is loss and the
  discharge input's effective value is 0.
- With PV also active, the same 12 W is split 6 W / 6 W between PV and the
  discharge input (ADR-001): standby cannot be attributed to the battery.
- 12 W of pure standby and a 112 W discharge delivering 100 W give the same loss
  (12 W): per slot, standby and conversion loss are indistinguishable.

So standby power is **visible only where nothing else is going on**: when no
output and no other input is active, the loss equals the standby power exactly.
For a PV input this does not hold: PV active alone with no output is conversion
loss and drain mixed, with no evidence which is which (human). Only **BMS
inputs** can therefore be a drain source.

**What the human's BMS energy sensors show.** They are `total_increasing`
counters with a resolution of 0.01 kWh (10 Wh). Their first derivation gives
**peaks** of exactly one step (10 Wh) at standby times and a multiple of it at
load times. High standby is therefore just a shorter time between two peaks of
one step each.

**Assumptions:**

- **A1** *(confirmed by the human from the live system)* The BMS input that
  feeds the standby draw shows that energy: the raw discharge counter jumps with
  no consumption.
- **A2** *(corrected by the human)* At the lowest allowed charge the BMS stops
  feeding the grid but keeps drawing its own standby power from the battery. Now
  and then (for example 5 % below the lowest charge), when no PV is available, a
  small recharge from the grid brings the charge back up. So standby stays
  visible at the lowest charge; the recharge is flow in other sensors, and drain
  intervals that touch it are excluded.
- **A3** Between two peaks of one step the standby power is what the step energy
  divided by the time says it is; a jump time is the moment the counter crossed
  a step, within the source's polling delay.
- **A4** PV, grid import and both outputs together record every non-standby
  flow. A flow below a counter's resolution stays hidden in that counter until
  its next jump.
- **A5** Standby power is the same whichever BMS input feeds it (battery or
  grid), and the same in quiet periods as in operation (Chargy makes the same
  assumption).

## Options considered

| Option | Idea | Needs | Resolution | Main weakness |
| -- | -- | -- | -- | -- |
| **A** SoC-based | Quiet stretches where SoC falls: energy drop ÷ duration | SoC sensor, battery capacity | 1 SoC point of the capacity, e.g. 100 Wh for 2 points of a 5 kWh battery: 8+ h of quiet at 12 W | Capacity unknown to Effy; duplicates Chargy's estimator; coarse |
| **B1** Drain intervals (state machine) | Step energy ÷ time between two consecutive peaks of one BMS input while nothing else is active | BMS inputs configured apart from PV (ADR-019) | One counter step (e.g. 10 Wh): 50 min between peaks at 12 W | Needs quiet periods |
| B2 Fixed window | Counter energy in a fixed quiet window ÷ window | One selected input | ± one counter step per window: 17 % error for 3 h at 12 W | Quantization |
| B3 Regression | Fit loss against throughput; intercept = standby | None | Noisy | Needs many mixed slots; unstable |
| **C** Pass-through | Re-expose a standby sensor the BMS integration may already offer | That sensor | Whatever the BMS gives | No Effy value: Chargy can pick that sensor directly |

B1 is B2 with the window boundaries chosen at the peaks themselves, which
removes the quantization error: between two peaks of one step the energy is
exactly one step, so power = step ÷ time.

## Decision (proposed)

### 1. Peaks have a height and a power equivalent

A **peak** is a single reading whose power equivalent is above 0. Its **height**
is its first derivation (human): for an energy-family sensor the energy of the
jump, for a power-family sensor the reading.

|  | Peak | Height | Power equivalent |
| -- | -- | -- | -- |
| Energy-family | a **jump** | the energy of the jump: one resolution step at standby, a multiple at load | height ÷ time since the previous jump (exact; a polling delay of 30–60 s moves one value by 0.2 % to 2 %) |
| Power-family | a reading above 0 with no reading above 0 directly before or after it | the reading | the reading itself (not a slot mean) |

Two consecutive readings above 0 on a power-family sensor are no peak: that is
sustained power, and it breaks the chain. An offline gap or a counter reset
breaks it too.

**Resolution (human: learned, no starting value).** The resolution is not
configured and has no default: for an energy-family sensor it is the smallest
positive peak height seen for that sensor (10 Wh for the human's BMS), for a
power-family sensor the smallest step between two distinct non-zero readings
seen (all readings, not only peaks). Until a resolution has been learned,
nothing is validated. A leading double step does not matter: the resolution is
the minimum seen so far.

### 2. The drain source is detected, not configured

A **drain interval** is the span between two consecutive peaks of the *same* BMS
input that have the same height, during which no other sensor, input or output
(PV included), is active. That input is the drain source. There is no option for
it: whichever BMS input carries the standby is found by the state machine, so a
BMS fed from the grid is covered too. If two BMS inputs share the standby at the
same time, no drain interval forms and the sensor stays without estimate.

### 3. State machine (human's design; ◇ marks my formalization)

Events are processed in time order: peaks of the BMS inputs, and completed slots
with the short-term statistics of every sensor as known at that moment.

| Event | Effect |
| -- | -- |
| Peak of source S, and S is armed with its previous peak as t1 | The span (t1, t2) becomes a **pending drain interval**, remembering the heights of its start and end peak and the end peak's power equivalent; a new turn is armed at t2 |
| Any other peak (first one, other source, after a break) | Clear the armed turn; arm (S, t) only if the slot before the peak's slot is known and no sensor other than S was active in it ◇ |
| A slot completes | If any sensor other than the source is active in **any** slot from the slot before t1 up to this slot ◇ (re-read from the current statistics), clear the armed turn / drop that pending interval; otherwise confirm every pending interval older than the validation delay |
| Offline, counter reset, sustained power | Clear everything |
| A drain interval is confirmed | It **counts** only if its start and end peak have the same height (below) |
| An interval counts | `live = 0.95 · live + 0.05 · power equivalent`; the first value seeds it |

The 5-minute margin before the first and after the last peak falls out of the
slot grid: the slot before t1 and the slot after the one containing t2 must be
quiet. Re-reading the whole span at confirmation matters: a counter that jumps
late redistributes its energy into earlier slots (ADR-012/014).

**The same-height rule (human).** The start and the end peak of an interval must
have the same height: their heights differ by less than the sensor's resolution
(the maximum difference is the resolution itself, not a fixed number, human),
which for multiples of a step means equal. For an energy-family sensor both must
also be **exactly one step** (human: yes): the crossing time of a multi-step
jump is not known, so the time between peaks would not be exact. 10 Wh followed
by 20 Wh disqualifies the interval, and so do two equal 20 Wh peaks. The rule is
about heights, not about the time between peaks: a short time between two
one-step peaks is a high standby, not an outlier (amended 2026-12-08: once there
is an estimate, an interval far from it is discarded, see the Amendment below).

**Validation delay (human accepted my recommendation).** An interval is
confirmed only 125 min (redistribution cap plus margin) after its last peak, so
a lagging counter has had time to redistribute.

What the delay buys in prototype runs (12 W standby, estimate in W):

| Scenario | no delay | delay 125 min |
| -- | -- | -- |
| Load 60 W for 10 min, output counter jumps at the end | 12.00 | 12.00 |
| Load 20 W for 30 min, output counter jumps late | 12.90 | 12.00 |
| Load 5 W for 60 min, below every counter | 12.37 | 12.25 |
| BMS-internal burst 60 W for 10 min, no load | 14.06 | 14.40 |
| Load 4 W for 4 h, output counter jumps every 150 min | 12.74 | 12.33 |

A load that no counter shows leaks a sample whose effect is bounded by the 5 %
weight (the residuals above). The BMS-internal burst was by this design a high
standby, not an error; the 2026-12-08 amendment discards such a burst once an
estimate exists (the table's 14.06 and 14.40 become 12.00).

### 4. Cases

- **C1** *Given* a start peak of 10 Wh and an end peak of 20 Wh *then* the
  interval does not count.
- **C2** *Given* a lone 60 W interval (10 Wh in 10 min) between 12 W intervals
  with no consumption anywhere, because the BMS itself drew it, *then* it is
  discarded (amended 2026-12-08; it was counted as a high standby that moved the
  estimate by at most 5 % of its excess).
- **C3** *Given* every interval shows 60 W *then* the first seeds the estimate
  at 60 W and the following ones are within the band, so it stays at 60 W.
- **C4** *Given* a power sensor with two consecutive readings above 0 *then*
  there is no peak and the chain breaks.
- **C5** *Given* a 20 W load whose output counter jumps late *then* the delay
  lets the counter redistribute before the interval is confirmed.
- **C6** *Given* standby fed by the grid import with a static discharge counter
  *then* the estimate comes from the grid-import input.
- **C7** *Given* only PV moves *then* there is no estimate.
- **C8** *Given* two BMS inputs sharing the standby *then* there is no estimate.
- **C9** *Given* two peaks of 20 Wh each (two steps, resolution 10 Wh) *then*
  the interval does not count: a drain peak is exactly one step.
- **C10** *Given* the first jump is a double step and one-step peaks follow
  *then* the interval from the double step to the first one-step peak does not
  count, and the intervals between one-step peaks do.

### 5. The live standby sensor

- One Effy sensor, device class power, W, state class measurement, rounded to
  0.1 W; **unavailable** (not unknown) until the first interval counts. It
  adapts to seasonal changes at 5 % per counted interval (half of the gap to a
  new level after about 14 intervals). It exists only if at least one BMS input
  is configured (ADR-019).
- Attributes: last counted value, end of the last drain interval, drain source
  of the last value, count, last processed slot.
- **Restart.** The previous estimate comes back from Home Assistant's restored
  state; the machine is rebuilt by replaying the peaks and slots since the last
  processed slot, starting from the last peak of every BMS input within 24 h
  before it (read from the recorder's state history). Replay and live operation
  must give identical results.
- **Recorder.** The sensor is **not** excluded from the recorder (human): it has
  a state history and, with state class measurement, long-term statistics. Its
  entity ID is `sensor.effy_standby_power`. ADR-017's exclusion glob
  `sensor.effy_*` is retired by TASK-0007a and TASK-0007b (the human: no longer
  needed once the slot trigger is recorder-synchronized, TASK-0006). TASK-0005
  Stage 2 therefore depends on TASK-0007b and TASK-0008, so the sensor is born
  recorded with no interim workaround.

### 6. Structure (ADR-000 §3/§6)

The adapters (readings → peaks) and one pure transition function
(`state, event → state`) are in `calculation.py`, zero-mock tested. Reading the
state history, feeding events in time order after each recent recalculation, and
the restore/replay are glue in `history.py` / the coordinator. Starting must not
block Home Assistant startup (the concern behind ADR-014's staged lookback).

### 7. The loss model is not changed

Standby power stays inside the loss; ADR-001/005 and every existing `effy_*`
series are unchanged (human: yes), **with the PV noise switch of ADR-030 off
(the default)**. The waterfall treats PV and BMS inputs as one mixed pool
exactly as before the split of the input list (ADR-019). A regression test
asserts the existing series are identical with and without the new sensor. With
the switch on, ADR-030 decision 8 applies: the waterfall and the activity test
of the standby machine read each PV input's noise-deducted value.

### 8. Consequence for consumers

Standby power is already out of Effy's **effective series**, as part of the
loss. A consumer that takes energy from the effective series must not subtract
standby power again (double counting); one that takes the raw counters must.
(With PV active the waterfall also takes part of the standby loss out of the PV
series.)

### 9. Out of scope

Measuring standby power during operation; any Chargy-side change; separating BMS
inputs that share the standby.

## Consequences

- Standby power becomes available at one counter step of resolution with no
  capacity or SoC input, including at the lowest charge (A2). Recharge events
  and any other flow interrupt it and are excluded.
- Two consecutive one-step peaks of one BMS input are enough for one value, and
  the estimate trails real time by at least 125 min.
- A load that no sensor shows leaks a value bounded by the 5 % weight; a
  constant extra draw is indistinguishable from standby.
- A sensor whose resolution cannot be learned (for a power-family sensor: never
  two distinct non-zero readings) validates nothing and gives no estimate.
- The estimate is one value for all drain sources; the source of the last value
  is an attribute.
- It depends on ADR-019 (BMS inputs apart from PV), TASK-0007b (recorded sensor)
  and A1, which the human confirms.
- The sensor is the first Effy sensor with a real live state and a state machine
  that survives restarts; the replay cost must be bounded in Stage 2.

## Open decisions

None. Decided by the human on 2026-10-13: the resolution is learned (D1), a
drain peak is exactly one step (D2), the 125 min validation delay stays (D3),
the sensor exists only if at least one BMS input is configured (D4).

## Amendment — 2026-11-01

**Reason:** The human (2026-11-01), asked what the history button rebuilds:
*"Standby should be included in button recalc."* Until now the button replayed
the efficiency and battery machines (ADR-023 decision 9) and left the standby
machine alone; it was fed by the slot job and replayed only at a restart (24
hours back for a fresh state, at most 3 days for a restored one). The human also
reported that all three sensors show at most 3 counted runs or intervals, and
asked for an attribute that shows the first evaluated slot so that what a replay
covers can be validated.

**Decision (human):**

1. The history button also rebuilds the standby machine, **before** the
   efficiency rebuild, with the recalculation lock held: a fresh `DrainState`
   replays the same window as the efficiency rebuild,
   `min(max_history_days, recorder keep_days)` (`async_rebuild_standby`).
   Nothing is restored, so nothing is suppressed. It is not the restart replay,
   which is unchanged. A failure is logged and the old state stays.
1. `DrainState`, the efficiency `RunState` and the battery `ValleyState` carry
   `first_slot`, the first slot the machine took since its state began; it is
   set once, kept through gaps and replays, saved and restored (data saved
   before the field existed restores without it). The standby, charge and
   discharge efficiency and battery sensors show it as `first_processed_slot`;
   the roundtrip sensor shows the later of its two machines' first slots.
1. The rebuild does not rewrite the sensor's past: Effy writes no statistics for
   it, and the efficiency replay still reads the **recorded** standby statistic
   of each slot (ADR-023 decision 3).

**Consequence to confirm:** a rebuild starts from a fresh state, so an estimate
learned over months is replaced by the one the window gives, and if the window
holds no counted interval the sensor is unavailable until one counts, and the
efficiency sensors, which wait for a standby value, with it. The efficiency
rebuild already behaves like this.

**Decided by:** human (2026-11-01)

## Amendment — 2026-11-29

**Reason:** The human reported that the charge and discharge efficiency sensors
were filled until the history button was pressed. A debug export showed the
cause: the standby replay over the 28-day window confirmed no interval (the
system is rarely quiet), so the fresh machine had no estimate and the sensor,
and with it the efficiency sensors, became unavailable, although the efficiency
replay had counted 56 charge and 37 discharge runs.

**Decision:** a standby rebuild that counted nothing keeps the estimate the
machine held before (its count and last-value attributes too); the rest of the
state is the replay's. A rebuild that counted an interval replaces the estimate
as before. This settles the "consequence to confirm" of 2026-11-01 for the empty
window only.

**Addition (human, same day):** the human restarted and pressed the button again
and the value did not come back: it had already been lost by the first press,
and a restart restores nothing from an estimate that was empty. The sensors are
recorded, so a machine that has no estimate (after a restart or a rebuild) is
seeded with the last 5-minute `mean` of its own statistics, once per start and
after each rebuild (`async_read_last_recorded_means`); the standby seed counts
no interval and adapts at 5 % per interval counted from there. The same holds
for the efficiency sensors (ADR-023 decision 9).

## Amendment — 2026-12-08

**Reason:** A debug export showed the discharge efficiency rising above 100 %
(100.4 %). On 2026-12-06, 17:09–17:58 UTC, the discharge counter ticked 19 times
(about 190 Wh, the state of charge fell from 60 to 56 %) while the grid export,
PV and EPS stayed silent: 18 drain intervals of 200–600 W, most likely the
battery heating itself. Each was a valid drain interval (same height, one step,
quiet) and was counted, so the estimate went from 1.8 W to 233 W. Charge and
discharge efficiency subtract the standby energy of each slot (ADR-023 decision
5), which at 233 W is nearly the whole discharge of a low-power slot, and the
ratio of such slots (export ÷ a tiny remainder) pulled the estimate above 100 %.

**Decision (human):** once the machine holds an estimate, a confirmed interval
whose power equivalent differs from the estimate by more than 50 % of it, above
or below (`DRAIN_PLAUSIBLE_BAND`), is discarded: it does not count and the
estimate, its count and its last-value attributes stay as they are. The first
interval still seeds the estimate. Replayed over the export with the held
estimate of 1.8 W, all 18 intervals are discarded.

**Consequences:**

- A real change of the standby by more than 50 % is no longer learned; it needs
  the estimate to be reset.
- A fresh machine (a history rebuild, which starts without an estimate, decision
  1 of 2026-11-01) is seeded by its first interval, so a window whose first
  interval is a burst still takes it as the standby (see the addition below).
- A burst inside the band, or its edge intervals, still moves the estimate by at
  most 5 % of the difference, as before.

**Decided by:** human (2026-12-08)

**Addition (human, 2026-12-09):** the history button rebuilds with a fresh
machine that has no estimate, so a burst at the start of the window would still
seed it (the human recovered with 60 days of history). The rebuild is therefore
handed the estimate held before as a `reference` (`DrainState.reference`, set by
`async_rebuild_standby(..., reference=...)`, the coordinator passes
`standby_state.estimate`). Until the replay has an estimate of its own, the
reference judges each confirmed interval with the same 50 % band; an interval
that passes still seeds the replay's estimate (it is not blended with the
reference), one that fails is discarded. The reference is not saved or restored
and is cleared from the rebuilt state. A replay that counts nothing keeps the
held estimate as before (Amendment 2026-11-29). The rebuild is still a fresh
start in every other respect.

## Amendment — 2026-12-19 (ADR-030, the PV noise switch)

**Reason:** ADR-030 adds one switch, off by default, that decides whether Effy
works with the raw PV readings or with their noise-deducted values (decision 8).

**Decision:** Decision 7 holds "with the switch off". With the switch on, the
standby machine's activity test counts a PV input as active only when its
noise-deducted value is above 0 W (ADR-030 decision 8; TASK-0058), so a toggling
string no longer breaks a drain interval. The regression test of decision 7
still asserts the default. **Decided by:** human (ADR-030, accepted 2026-12-14)

## Amendment — 2026-12-21 (a recorded standby that the machine could not hold)

**Reason:** the discharge efficiency stood at 100.7 % with the PV noise switch
on (101.8 % off) on the export of 2026-12-21, and three of the four stage 1 loss
factors of ADR-030 sat at their bound 1.0, so the loss-fit basis of the
discharge was a flat 100.0 %. An analysis of that export and of a second one
with 60 days (TASK-0066) found one cause, not the slot selection, the decay
weighting, the lag between the counters or PV in the export: the standby
*statistic* in the recorder holds 233 W for 679 slots (and values between 25 and
184 W for 36 slots around them), from 2026-12-06 19:25 to 2026-12-09 06:55 UTC,
where the machine holds 1.8 W. It is the burst of Amendment 2026-12-08 (18
intervals of 200 to 600 W, the discharge counter ticking while nothing else
flows), which the Effy of those days counted and published; Effy has discarded
it since 2026-12-09, and a replay of today's machine over the same window holds
1.8 W. The recorder keeps what was published, and the history recalculation does
not rewrite it (README, standby power). The efficiency machine nets the standby
energy of a slot off its input (ADR-023 decision 5) and the loss fit takes it as
its virtual output (ADR-030 decision 5): 233 W is 19.4 Wh a slot, nearly the
whole discharge of a low-power slot and more than the loss of nearly any slot,
so the pure-run ratio of such slots (export divided by a small remainder)
exceeded 1 and the fit could only answer with every factor at its bound.
Everything else was ruled out by the numbers (TASK-0066, Evidence): the plain
ratio of export to discharge over the pure discharge slots is 96.9 to 97.7 %,
and a run's first and last slots, a lag of one slot between the counters and PV
in the export move it by 0.1 to 0.3 points; the decay weighting by about one
point, in the direction of the recent days.

**Decision (Lead Agent, for the maintainer's review; it changes no rule of
ADR-023 decision 7, which stays as decided: an estimate above 100 % is published
as it is, never capped and never discarded):** a recorded standby power that
lies more than `DRAIN_PLAUSIBLE_BAND` (50 %) away from the estimate the standby
machine holds, above or below, is **not a standby statistic of its slot**: the
slot is unknown for the standby, which is what a slot without the statistic
already is. The efficiency machine does not count such a slot (ADR-023 decision
5: no standby value, no measurement) and the loss fit leaves it out (ADR-030
decision 5: a slot that lacks the standby statistic is unknown). It is the band
the machine judges an interval by, so a recorded value outside it is one the
machine could not have held: it moves by at most 5 % of an interval's
difference, and an interval more than 50 % away is discarded. The rule does not
look at the counters of the slot, so it selects no slot by its ratio. Without an
estimate (before the first interval counts), or with one of 0 W, nothing judges
the statistic. `standby_plausible` (`calculation.py`) is the rule;
`async_read_efficiency_energy` takes the estimate as `standby_estimate`, and the
coordinator hands the efficiency update, the efficiency rebuild (the estimate
the standby rebuild keeps) and, through the standby state, the loss fit the
estimate it holds. The scoring of the offset percentile (ADR-030 decision 6)
reads its slots through the same function as the loss fit (`_read_fit_slots`,
`history.py`), judged against the same estimate.

**Consequences:**

- Slots of the 2.4 days drop out of the efficiency estimates and the loss fit:
  on the export of 2026-12-21 (28 days) the measured discharge efficiency with
  the switch on goes from 100.74 % to 95.85 % (41 to 35 counted runs), the
  loss-fit discharge from 100.0 % (at the bound) to 95.65 %, the charge from
  96.51 % to 92.96 % measured and from 94.93 % to 92.09 % by the loss fit. The
  charge was as wrong as the discharge; it had not been above 100 %.
- A standby that really moves by more than 50 % (a stack added, a firmware
  change) is not learned by the machine either (Amendment 2026-12-08, first
  consequence); until the estimate is reset the slots recorded at the old level
  do not count in the efficiency and the loss fit. After a reset the statistic
  follows the new estimate.
- The past of the standby statistic is not repaired. Only the current value of
  the standby sensor is used, so the maintainer accepts its past as it is.

**Decided by:** Lead Agent, approved by the maintainer (TASK-0066, Gate 2)

## Amendment — 2026-12-23 (the burst slots are kept)

The slots of the intervals discarded as a burst were held in memory only, so the
loss fit lost the older ones at a restart, and the learning of the noise levels
and the scoring of the offset percentile (ADR-030 decisions 3 and 6) replayed
the machine to find them again.

The machine keeps them as merged slot ranges (`DrainState.bursts`), saved and
restored with the standby sensor's extra data, and pruned to `max_history_days`.
`bursts_since` says from which slot the list is complete. Where it does not
cover the history window (a first start, the state of an earlier Effy, a longer
history setting, a replay after a restart that leaves a gap), one replay of the
window fills it (`async_fill_burst_cache`, `history.py`). The loss fit, the
noise levels and the scoring read this list; they replay only without a standby
machine.

The list is the live machine's, which reads activity on noise-deducted PV while
the noise switch is on (Amendment 2026-12-19). The learning and the scoring
therefore see those bursts with the switch on, where their own replay read the
raw PV. With the switch off there is no difference.

**Decided by:** the maintainer's request of 2026-12-23
