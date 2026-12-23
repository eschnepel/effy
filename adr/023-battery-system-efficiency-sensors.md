# ADR-023 – Efficiency Sensors for the Battery System

**Date:** 2026-10-23 **Status:** Accepted 2026-10-27 — by the human's
instruction in chat to implement TASK-0017 to TASK-0027 (the ADR's Gate 2).
Decisions 1 to 14 were taken by the human in a grill session on 2026-10-23.
**Last revised:** 2026-12-06 (decision 15, the calculated battery capacity,
accepted 2026-12-07, amended 2026-12-08: the resolution of the crossings' purity
rule; decisions 2, 11, 12 and 14 carry its consequences). Later amendments are
merged into the decisions below; this text describes what is in force, and the
history is in git. Terms follow `GLOSSARY.md`; ◇ marks my formalization of a
decision.

---

## Context

Effy shows the battery system's losses as one number (ADR-001) and its standby
power as one estimate (ADR-018). It does not say how efficiently the system
moves energy: from the grid into the battery, in the battery, and from the
battery back out to the grid. The BMS counters that make standby visible also
make those three efficiencies measurable.

**What Effy knows.**

- The BMS reports four counters: the **grid import counter** and the **discharge
  counter** (BMS inputs), the **charge counter** and the **grid export counter**
  (BMS outputs). The charge and the discharge counter are measured on the
  battery side (human).
- The effective series satisfy Σ inputs = Σ outputs by construction (ADR-001).
  An efficiency computed from them would be 100 %. The charge and discharge
  efficiency therefore read the **derived power series** (`effy_*_power`,
  ADR-012), as ADR-018's activity reading does.
- The BMS's own consumption (standby power, ADR-018) sits between the grid side
  and the battery side. In a pure charge the grid feeds it and the grid import
  counter shows it; in a pure discharge the battery feeds it and the discharge
  counter shows it (ADR-018 A1).
- The battery efficiency needs the state of charge (SoC) and reads the raw
  states of the SoC sensor and of the charge and discharge counters.

**Assumptions:**

- **A1** ADR-018 A1 holds: the BMS input that feeds the standby draw shows that
  energy.
- **A2** The BMS's state of charge is accurate enough to tell where the battery
  is within its range; its error is not corrected.
- **A3** An efficiency depends on power, temperature and age. Each sensor is a
  running average over what was observed.

## Options considered

- **Average per-event ratios, or decay a numerator and a denominator.** Ratios
  give a 3 kWh event and a 0.1 kWh event the same weight unless a weight is
  added by hand. Decayed sums give "5 % per kWh" exactly. Chosen: decayed sums.
- **Detect which counter is which from the state of charge, or configure it.**
  Detection fails with PV charging and with swapped meters, and a wrong guess
  gives a plausible wrong efficiency. Chosen: configure (human).
- **Standby in the battery efficiency**
  (`discharge / (charge − Δstored − standby)`). Rejected by the human: both
  counters are on the battery side, so standby is not part of the battery's own
  efficiency.
- **Battery efficiency over spans between two SoC valleys, with the stored
  energy from a declared capacity, or over episodes within bands of the SoC.**
  The span method needed the battery capacity (declared 6.33 kWh on the real
  battery, measured about 4.3 kWh), a hysteresis setting, and dropped its
  running measurement at every `unavailable` state of the SoC sensor (about 80 a
  month, nine in ten for less than 5 minutes). It could not say where in the
  range the losses lie. Chosen: episodes per band (human); the span method is
  removed.
- **Roundtrip measured directly, or as the product.** Chosen: the product
  (human).

## Decision

### 1. Configuration: the counters by function (amends ADR-019)

The BMS-input list and the output list are **replaced** by four optional single
sensor pickers (human): grid import counter and discharge counter (BMS inputs),
charge counter and grid export counter (BMS outputs). The PV input list stays.
Keys ◇: `grid_import_sensor`, `discharge_sensor`, `charge_sensor`,
`grid_export_sensor`. The waterfall still sees one mixed pool of inputs and the
outputs (ADR-019 decision 2 is unchanged).

Three more options, all optional: `soc_sensor` (the state of charge, in
percent), and `min_soc_sensor` and `max_soc_sensor` (the BMS's lower and upper
limit of the SoC, in percent; a sensor, number or input_number entity; they
limit which bands the global battery efficiency counts, decision 6). A fourth,
`installed_capacity_sensor` ◇ (the BMS's installed capacity, a sensor, number or
input_number entity in any unit), is read for its **changes** only, never for
its value (decision 15).

- **Validation:** at least one input in total (PV list or a BMS picker) and at
  least one output (charge or grid export); no entity in two roles; the SoC
  sensor needs state class `measurement`; the minimum and maximum SoC sensors
  and the installed capacity sensor need the SoC sensor; the standby sensor
  needs grid import or discharge, as in ADR-018. One sensor per role: one
  battery system per entry. The EPS sensor (ADR-026) is a role of its own: a
  sensor cannot have it and another role, and it satisfies neither "at least one
  input" nor "at least one output".
- **No migration (human).** The old `bms_input_sensors` and `output_sensors`
  keys, and the options of the removed span method (`capacity_entity`,
  `valley_hysteresis`), are ignored and disappear at the next options save;
  nothing rewrites them at setup and there is no `VERSION` bump. ADR-019's
  migration of the still older `input_sensors` key stays as it is. An entry
  without a charge or a grid export counter **refuses to set up** with a
  translated message ("assign the BMS sensors in the options"): no recalculation
  runs and no statistics are written, because a recalculation with no output
  would write the whole input as loss. No repair issue.
- **The options flow stays reachable on such an entry** (from the source of Home
  Assistant 2026.10.4 and 2026.3.0): the flow is created without a check of the
  entry's state and `supports_options` depends only on the handler. Saving
  reloads a failed entry through `OptionsFlowWithReload`. An update listener of
  Effy's own cannot do it (Home Assistant runs the entry's unload callbacks when
  its setup fails, so the listener is gone, and raises `ValueError` if an entry
  has a listener next to `OptionsFlowWithReload`). Effy therefore has no update
  listener.

### 2. Four sensors (and the capacity sensor of decision 15)

`sensor.effy_charge_efficiency`, `sensor.effy_battery_efficiency`,
`sensor.effy_discharge_efficiency`, `sensor.effy_roundtrip_efficiency`. A fifth
sensor, `sensor.effy_battery_capacity_calculated`, is decision 15; it is not an
efficiency and takes part in none of the rules of this decision.

- Unit %, shown on a 0 to 100 scale, rounded to 0.1, state class measurement, no
  device class (Home Assistant has none for efficiency). Recorded like the
  standby sensor (ADR-020) with the recorder's own `mean`, `min`, `max`
  statistics; Effy writes no statistics for them. Every one restores its state
  after a reboot (ADR-021 decision 6).
- **Existence.** Each sensor exists only if its inputs are configured: charge
  efficiency needs the grid import and charge counters; discharge efficiency the
  discharge and grid export counters; battery efficiency the charge and
  discharge counters and the SoC sensor; roundtrip efficiency all three.
- **Availability.** **Unavailable** (not unknown) until the sensor has its first
  measurement. Charge, discharge and roundtrip efficiency are also unavailable
  until `sensor.effy_standby_power` has its first value: no invented default
  (ADR-018). Battery efficiency does not wait for standby (human): it is
  unavailable until a band inside the BMS's range has a measurement. Roundtrip
  is unavailable whenever any of the three is.
- **Attributes.** Charge and discharge efficiency: `last_counted_value`,
  `last_counted_end`, `counted_kwh` (total since the estimate began),
  `counted_runs` (pure runs), `first_processed_slot`, `last_processed_slot`.
  Battery efficiency: `first_processed_slot`, `last_processed_slot` and the
  per-band attributes of decision 6. Roundtrip: `last_counted_value`,
  `last_processed_slot`, and `first_processed_slot`, the later of the first
  slots of the run and battery machines. `first_processed_slot` is the first
  slot a machine took since its state began; it is kept across restarts (human).

### 3. What is measured

Per 5-minute slot, the energy of a counter is its derived power series value × 5
min ◇. The standby energy of a slot is the **recorded `effy_standby_power`
statistic of that slot × 5 min** (human): a slot without a standby statistic
does not count, which also makes replay identical to live operation. A slot
counts only when it is at least **125 min** old (ADR-018 D3), so that late jumps
have been redistributed. "Active" is the glossary's (value not zero) and the
reading of the activity is the one ADR-018's machine already uses, PV inputs
included; there is no new tolerance for tiny PV readings at night. This holds
for charge and discharge efficiency; the battery efficiency reads raw states
(decision 6) but takes a slot under the same 125 min rule.

### 4. Pure slots and pure runs

A **pure charge slot** has only the grid import and charge counters active; a
**pure discharge slot** only the discharge and grid export counters. An active
PV input or EPS sensor (a value that is not zero, in either direction) makes a
slot impure **with the PV noise switch of ADR-030 off (the default); with it on,
a PV input is active only when its noise-deducted value is above 0 W (ADR-030
decision 10)**; they are not one of the four counters, so the 5 % rule below
does not apply to them, and EPS energy is never subtracted from the BMS side
(ADR-026). A **pure run** is a series of consecutive pure slots of one kind
**without its first and its last slot**, which may be incomplete (human). So a
run needs at least 3 slots to count anything. Any impure slot, any slot without
statistics and any offline gap ends the run. A slot is counted as soon as it is
old enough and both its neighbours are pure ◇: Effy does not wait for the run to
end, so a long grid charge updates the estimate while it runs. Standby's own
rule (ADR-018, quiet neighbours) is unchanged.

Three rules keep counter ticks and trickles from deciding the estimate:

- **Significance (human).** A counter whose energy in a slot is below 5 % of the
  slot's largest counter does not count as flowing in it
  (`EFF_SIGNIFICANT_SHARE`). A counter that ticks 10 Wh after a long idle time
  is redistributed backwards over up to two hours (ADR-012); without this rule
  those slivers made every slot impure, and the only pure slots left were the
  redistributed tick of the import and charge counters themselves (in equal to
  out), which gave a charge efficiency of 156 %.
- **Resolution (human).** A slot whose input is not larger than the resolution
  of its input counter does not count. The resolution is the smallest jump of
  each of the four counters in kWh, learned from the raw states the feed reads
  anyway (`async_read_counter_resolution`), kept in the run state
  (`RunState.resolution`) and persisted. Unknown (power-family counter, no jump
  seen, older data) means no minimum.
- **Bridge (human).** A slot in which a counter changes counts as part of the
  run even if a burst ends or starts in it, as long as the whole bridge holds at
  most **one resolution step** of each counter. A run bridges up to 3 such slots
  in a row (`EFF_BRIDGE_MAX_SLOTS`) in which some counter moved and no other
  sensor (PV, EPS) flows: they take the kind of the run, so it goes on and
  counts once, and they count nothing themselves. The first slot that would take
  the bridge over one step of any counter, a slot in which nothing moves (idle),
  or a counter with an unknown resolution ends the run. The last slot before a
  bridged pause counts, as the run may go on. The bridge (`bridged`,
  `bridge_kwh`) is part of the restored state; older data without it means no
  bridge. (A charger that works in bursts of under 15 minutes never produced a
  pure run of 3 slots otherwise: the slots between bursts are not idle, every
  counter ticks a little.)

### 5. Charge and discharge efficiency

Over the counted slots of pure runs:

- **Charge efficiency** = Σ charge ÷ Σ (grid import − standby energy).
- **Discharge efficiency** = Σ grid export ÷ Σ (discharge − standby energy).

A slot whose import (or discharge) energy is not larger than its standby energy
does not count. They need no SoC.

### 6. Battery efficiency: episodes per band of the state of charge

The battery efficiency is measured in **bands** of the SoC: 20 bands of 5 points
(`EFFICIENCY_BAND_COUNT`, `EFFICIENCY_BAND_WIDTH`), keyed `"0-5"` to `"95-100"`
(100 is in the last band). Standby plays no part in it. Each band measures
**episodes**, from the **raw states** of the SoC sensor and of the charge and
discharge counters, not from the derived series or the 5-minute means (the
slot's mean SoC only tells whether the slot has an SoC at all). The kWh in and
out are the rises of the two cumulative counters (in kWh; a counter that is not
in kWh is read as Wh, as for the other energy counters), counted while the SoC
is inside the band (`lo ≤ SoC < hi`, the last band has no upper limit) and the
band's episode is open. No capacity and no stored energy enters: an episode
starts and ends at the same bar, so the stored energy has changed by one point
at most, whatever the battery holds (human).

- **Closing.** A band from 50 points on (`EFFICIENCY_BAND_HIGH_FROM`, a high
  band) closes its episode, and recalculates its value, when the SoC falls below
  its low bar (it was at or above, it is below); a band below 50 (a low band)
  when the SoC rises to or above its upper bar.
- **Opening.** An episode opens when the SoC comes back to the band's side of
  the bar (a high band: from below the low bar to at or above it; a low band:
  from at or above the upper bar to below it), but only if the band is
  **armed**: the SoC has been on the far side of the bar once (a high band:
  below the low bar; a low band: at or above the upper bar), since the data
  began or since the last reset. So the first, partial episode of a band is
  never measured. An excursion beyond the other bar keeps the episode open and
  counts nothing.
- **Steps.** A step of the SoC applies the transition to every band (it can pass
  several bars at once; the real sensor goes 41 → 2 → 5 → 42 within a second).
  The energy before the step is first added to the open bands that count the
  previous level.
- **A measurement.** An open episode with energy in above zero that is not
  tainted is one measurement of the band: the decayed ratio of decision 7
  (`decay_add` with the kWh in as the weight and as the denominator's addend,
  the kWh out as the numerator's); `counted_kwh` grows by the kWh in and
  `episodes` by one. An episode without energy in, and a tainted one, is
  discarded. Either way the accumulators are reset and the band is armed. An
  episode still open at the end of the data is not counted; it stays in the
  saved state and goes on.
- **Tainted** is an episode with a piece of energy that cannot be told: a
  counter without a numeric state at the piece's start or end (or without any
  data in the slot), not numeric anywhere inside it (an outage), or lower at the
  end than at the start (a counter reset). The energy of a piece is the counter
  at its end less the counter at its start, the counter being its last numeric
  state at or before that time.
- **Reset.** A SoC that is not a number, a gap, a slot without a SoC mean, and a
  level at the start of a slot that is not the one last seen end every episode
  and arm each band anew from the new level; never the estimates.
- **Bridging.** A run of states that are not numbers (`unavailable`, `unknown`,
  anything not a finite number) of the SoC sensor or of a counter that lasts at
  most 5 minutes (`OUTAGE_BRIDGE`; from its first state to the next number) is
  dropped, as if it had not happened: the value before it holds. A longer run,
  one that is still open at the end of the data and one with no number before it
  stays a state that is not a number. The feed reads the raw states from 5
  minutes before the first slot it takes (when it continues a state: a read
  stamps its first state with its own start, however long it has held) to 5
  minutes after the last one, so that an outage at either edge is judged by its
  real length.
- A charge or discharge sensor that is not an energy counter (a power sensor)
  has no states to read: its bands have no episodes.

**The sensor.** The battery efficiency sensor shows `efficiency_per_band` (%,
`null` before a band's first measurement), `counted_kwh_per_band` (Σ kWh in of
the counted episodes) and `episodes_per_band`, keyed as above.

**The global value** is the sum of the decayed sums of the bands that lie wholly
inside the BMS's current minimum and maximum SoC (`band_efficiency`); a limit
sensor that is unset, or has never had a number, is no limit, so with no limit
sensors every band counts. A limit sensor that stops being a number
(`unavailable` when the BMS connection drops, about three times a day, or
missing at startup) **holds its last number**, which is kept in the battery
sensors' restore data: reading it as no limit made the bands outside the BMS's
range count for the duration and the efficiency, and the roundtrip with it,
spike. The sensor and the roundtrip efficiency follow a change of the limit
sensors at once. It is unavailable while no band in range has a measurement.

### 7. Adaptation: 5 % per kWh

Each estimate (the charge and the discharge efficiency, and each band) keeps a
numerator N and a denominator D. Every measurement (a counted slot, or a closed
episode) with gross input energy x kWh does `f = 0.95^x`, `N ← f·N + out`,
`D ← f·D + in`, and the estimate is N ÷ D. In a steady state a measurement of x
kWh weighs `1 − 0.95^x`: 5 % for 1 kWh, 14.3 % for 3 kWh, as for standby's 5 %
per interval. The first measurement seeds the estimate. There is no cap on a
large measurement. Gross input energy is the slot's grid import (charge
efficiency) or discharge (discharge efficiency) ◇, and the episode's kWh in for
a band.

**An estimate above 100 % is published as it is** (human): never capped and
never discarded, and the measurement counts with its measured value. An input is
wrong in that case; hiding it would hide that. This holds for all three
estimates.

### 8. Roundtrip efficiency

The product of the three published values (human). **Known limit (human
accepted):** the battery efficiency counts battery-fed standby as discharge (A1)
while discharge efficiency removes standby only inside pure discharge runs, so
standby drawn from the battery in idle or mixed slots counts as delivered and
the product runs slightly high.

### 9. Restart and history

- **Restart.** Every machine's whole state is persisted as `ExtraStoredData` of
  its sensors, like the standby sensor does: for the run machine the decayed
  sums, the classification of the last two slots, the bridge and the counter
  resolutions; for the battery machine the bands' sums, counts and kWh, the open
  episodes and the last SoC level. There is no store of its own. With two
  sensors restoring one machine the coordinator keeps the dump with the later
  `last_slot`. The slots after the last processed slot are then processed, at
  most 3 days back (`EFFICIENCY_CATCHUP_MAX`), which gives the same result as
  uninterrupted operation. A longer downtime loses what lies beyond the 3 days
  (the episodes open at the time begin again; what was measured stays). Unlike
  ADR-018, the state is made of slot aggregates, so nothing is rebuilt from
  earlier events. A state up to 15 minutes old after a crash (ADR-021) is safe:
  the catch-up processes those slots again. Starting must not block Home
  Assistant startup. Data that cannot be read starts the machine from nothing,
  which a replay of the last days fills again.
- **History recalculation (human: yes).** Every history recalculation (the
  history button; ADR-018 rebuilds the standby machine first) resets the
  efficiency and battery machines' state and replays them over the slots it has
  just rewritten, then the slot job continues. The window is
  `min(max_history_days, purge_keep_days)`, since only 5-minute statistics are
  readable (10 days unless changed). Slots without a standby statistic do not
  count for charge and discharge efficiency.
- **What stays through a rebuild (human).** The value held before the button
  stays until something new counts: a rebuild keeps the charge and the discharge
  estimate, and each band's estimate, that the replay did not measure itself. A
  charge or discharge estimate that is still missing (lost, or nothing was
  restored) is seeded with the last 5-minute `mean` the recorder holds of the
  sensor itself, worth the steady-state weight of an estimate (20 kWh), once per
  start and after each rebuild (ADR-018 does the same for standby). The bands
  have no seed: a band without a measurement has none until an episode closes in
  it. The calculated capacity (decision 15) is part of the battery machine and
  stays the same way: a band the replay gave no rated capacity keeps the one
  from before. So does the counters' **resolution** (human 2026-12-08): the
  replay's own where it learned one, otherwise the value from before the
  recalculation.

### 10. Structure (ADR-000 §3/§6)

The pure machines (slot classification, the pure-run step, the band step, the
decayed sums) are in `calculation.py`, zero-mock tested. Reading the statistics
(derived power of the six series, SoC, the standby statistic) and the raw states
of the SoC sensor and the counters, feeding slots in time order, persistence and
replay are glue in `history.py` / the coordinator. The slot job runs them
**after the standby update and before the closing step** (ADR-021 decision 4),
under the lock. The battery machine's state is `BatteryState`; its functions are
`battery_step`, `battery_feed`, `battery_restore_data`,
`battery_state_from_restore` and `battery_keep_estimate`.

### 11. Published to other integrations (amends ADR-021)

Four new `series` values (`charge_efficiency`, `battery_efficiency`,
`discharge_efficiency`, `roundtrip_efficiency`), direction `output`, role `bms`,
`source_entity_id` null, aggregations `[mean, min, max]`; and a new key
`function` on every source series (`grid_import`, `discharge`, `charge`,
`grid_export`; null for PV). Both are additive: no `schema_version` bump. The
symbols are in `effy_exports.py` (prefix `EFFY_`; ADR-021 Amendment 2026-10-23).
The calculated capacity (decision 15) is published as well, with three new
values (`series`, `quantity` and `function` `capacity`); new values are additive
too.

### 12. The loss model is not changed

With the PV noise switch of ADR-030 off (the default), the waterfall, the
effective series and every `effy_*` series stay as they are (ADR-001, ADR-005,
ADR-018 decision 7). A regression test asserts they are identical with and
without the new sensors, the capacity sensor of decision 15 included.

### 13. Tests

All machines are pure and zero-mock. A simulator drives the run machine with
counters from a battery of known efficiencies and a known standby, and the
estimates must converge to those values; replay and live operation give
identical results; and every case of decisions 4 to 6 has its own scenario (a
run of 2 slots, a burst bridge, an import below the standby energy, an episode
that opens, closes or is tainted, an outage inside and beyond 5 minutes). The
curated debug-export fixture holds the SoC's 5-minute means and no raw SoC
states, so its replay estimates the raw states from the means
(`tests/replay.py::with_estimated_soc_states`: the SoC straight between slot
middles, shown to a whole point); it does hold the raw states of the counters.
An export made by a version that reads the raw states holds them all and needs
no estimate. Exports of the span method hold the old battery summary, so their
replay compares only the slots.

### 14. Out of scope

More than one battery system per entry; efficiency of mixed flows (PV with
charge, charge with export); any reset of the battery *efficiency* on a stack
upgrade (decision 15 adjusts the capacity estimate only); correcting the BMS's
state of charge; any change in Shady or Chargy; separating efficiency by power
level or temperature beyond the SoC bands.

### 15. Calculated battery capacity per band

**Status: Accepted 2026-12-07** (confirmed by the human after the review of the
Draft of 2026-12-06). Decided by the human on 2026-12-06: a rated capacity per
band, the overall capacity weighted by kWh over the bands between the BMS's
minimum and maximum SoC; the estimate is adjusted on a stack change, which Effy
reads from the BMS's installed-capacity sensor; a sensor published like the
battery efficiency; a crossing counts only when it is pure (below).

There is no declared capacity (decision 1): the sensor is the one capacity
figure Effy has (the installed-capacity sensor of the BMS is read for its
changes, not its value). It is the energy that 100 SoC points hold, as the
measurements imply. It does not change the battery efficiency, the episodes, or
any other sensor.

**Crossings.** The band machine counts energy while the SoC is inside a band
(decision 6). A **crossing** is the same measurement for another question: how
much energy moves while the SoC goes **once through the whole band**, bar to
bar, in one direction. It needs no capacity, no boundary-slot convention and no
valley. Every band has two crossings, a **rise** and a **fall**, kept like its
episode (`BandRun`) but separate from it. `CROSSING_TOLERANCE` = 1 point ◇.

- A *rise* opens when the SoC steps into the band from below its low bar, to a
  level `s0` at most the tolerance above the low bar; it closes when a step
  reaches the upper bar or above, at a level `s1` at most the tolerance above
  the bar (the last band's upper bar is 100); it is cancelled if the SoC falls
  below the low bar first. A *fall* is the mirror image (it opens from at or
  above the upper bar at a level at most the tolerance below it, closes below
  the low bar at most the tolerance below it, and is cancelled if the SoC
  reaches the upper bar first). Band 0 has no crossing: there is nothing below
  0\.
- A step that lands further from the bar than the tolerance (41 → 2 → 5 → 42), a
  gap, a SoC that is not a number, and a slot without a SoC mean cancel every
  open crossing, as they end every episode (decision 6, Reset). A crossing is
  **tainted** by the rules of decision 6 and then not counted. Outages are
  bridged as in decision 6.
- **Pure (human).** A rise is **invalid** if the discharge counter rose by more
  than a single resolution step over it; a fall is invalid if the charge counter
  rose by more than a single resolution step over it. The resolution of a
  counter is the one the efficiency machine has learned (decision 5,
  `RunState.resolution`, `async_read_counter_resolution`); the battery feed
  hands it to the machine. A resolution that is not known yet is **0** (human
  2026-12-08, a fresh install): any reading of the other counter then
  invalidates the crossing. Once it is learned, that value is used, and a
  history recalculation keeps the value from before it for each counter whose
  resolution the replay learned none for (`run_keep_estimates`); the replay's
  own value wins where it has one. Without an efficiency machine (no pair of
  counters) nothing learns it and it stays 0. What a pure crossing's other
  counter did, up to one step, is counted, not dropped.
- A closed crossing that is not tainted and is valid is one **measurement** of
  its band: ΔSoC = `s1 − s0` (negative for a fall), Σ charge and Σ discharge are
  the rises of the two counters over it, the net energy their difference, and
  the kWh moved their sum. A charge or discharge sensor that is not an energy
  counter has no crossings, as it has no episodes.

**The estimate of a band.** Each band keeps the decayed normal equations of

```
Σ charge − Σ discharge = C · ΔSoC / 100 + k · (Σ charge + Σ discharge)
```

(the sums of x₁², x₁x₂, x₂², x₁y, x₂y with x₁ = ΔSoC / 100, x₂ = the kWh moved,
y = the net energy), the decayed sums of the two bounds below, and the counts of
its rises, its falls and its kWh moved. `C` is the band's **rated capacity**
(kWh per 100 points) and `k` the loss per kWh moved, the two unknowns of a 2×2
solve; there is no dependency. Bounds: `C_discharge` = Σ discharge ÷ Σ
|ΔSoC|/100 over the falls (a lower bound: the battery holds at least what it
gave out) and `C_charge` = Σ charge ÷ Σ ΔSoC/100 over the rises (an upper
bound).

- **Decay ◇.** Before a measurement is added the sums decay at 5 % per kWh
  **moved** by it, `0.95^x` (decision 7's rule, with the kWh moved as the gross
  energy: a fall has almost no energy in, so "kWh in" would not decay it).
- **Available.** A band has a capacity only with at least
  `CAPACITY_MIN_CROSSINGS` = 2 ◇ rises **and** 2 falls and a fit that is well
  conditioned (both unknowns need rises and falls). A `C` that is not positive
  is never shown. A bound needs only its own direction.

**The sensor.** `sensor.effy_battery_capacity_calculated` (unique ID
`<entry_id>_battery_capacity_calculated`): kWh, device class energy storage,
state class `measurement`, rounded to 0.01, recorded like the efficiency sensors
(the recorder's `mean`, `min`, `max`; decision 2). It exists when the battery
efficiency does (charge and discharge counters and the SoC sensor) and is
removed from the entity registry otherwise; recorded states stay. Its value is
the **mean of the rated capacities of the bands that lie wholly inside the BMS's
current minimum and maximum SoC (the rule of `band_efficiency`), weighted by
each band's counted kWh moved ◇**: `Σ wᵦ·Cᵦ ÷ Σ wᵦ` over the bands that have a
capacity. It follows a change of a limit sensor at once. It is **unavailable**
(not unknown) while no band in range has a capacity.

- **Attributes.** `capacity_per_band` (kWh, `null` before a band's capacity),
  `loss_per_kwh_per_band` (%), `crossings_per_band` (rises and falls) and
  `counted_kwh_per_band` (kWh moved), all keyed `"0-5"` to `"95-100"` like the
  attributes of decision 6; `loss_per_kwh` (%, weighted like the value),
  `capacity_from_discharge` and `capacity_from_charge` (the bounds, weighted the
  same way over the bands in range that have one ◇), `counted_crossings`,
  `counted_kwh`, `first_processed_slot` and `last_processed_slot`.
- **Published (amends ADR-021).** Like the battery efficiency: scope `system`,
  span `slot`, role `bms`, direction `output`, aggregations `[mean, min, max]`,
  and three new values ◇: `series` `capacity`, `quantity` `capacity`, `function`
  `capacity` (symbols `EFFY_SERIES_CAPACITY`, `EFFY_QUANTITY_CAPACITY`,
  `EFFY_FUNCTION_CAPACITY`, `EFFY_BATTERY_CAPACITY_ENTITY_ID`). New values are
  additive: no `schema_version` bump. The per-band attributes are not part of
  the contract (as for the efficiency).
- **No influence.** The capacity takes part in no loss, effective, share,
  standby, efficiency or roundtrip calculation. The rows and the other sensors
  of an entry are identical with and without it.

**State, restart, rebuild.** The open crossings, each band's sums, `installed`
and `installed_entity` are part of `BatteryState`, saved and restored with it
(older data without them starts empty); a restart in the middle of a crossing
equals uninterrupted operation. The history recalculation replays them with the
battery rebuild (decision 9), on both its entry points (the button and the
recalculation after a change of the formula), and tells every sensor of the
machine; a band that the replay gave no rated capacity (fewer than two rises and
falls, or an unusable fit) keeps its previous sums, as `battery_keep_estimate`
does for an efficiency that has no value; the kept sums are rewritten to the
installed capacity the replay ends with, and the replay's `installed` is the
previous one when it saw none. The rebuild summary gains `capacity_kwh`,
`capacity_crossings` and `capacity_loss_per_kwh`; stored fixtures without them
keep comparing only what they hold.

**Ageing and a stack change.** The 5 % per kWh decay lets the estimate follow a
slow change. A **stack change** (battery modules added or removed, which changes
the capacity at once) is adjusted, not reset (human); the efficiency
measurements are not touched. Effy reads it from the BMS's installed-capacity
sensor (`installed_capacity_sensor`, human 2026-12-06: the BMS has it, its
history is available). Only ratios are used, so its unit does not matter.

- A slot carries `installed_level`, the last number the sensor had at or before
  the slot's start ◇ (`None` when it has none; unavailable states are skipped as
  the outage bridge of decision 6 does). `BatteryState` keeps `installed` and
  `installed_entity`.
- A level that differs from `installed`, for the same entity, is a stack change
  with r = new ÷ old (no threshold ◇: the adjustment is its own inverse, so a
  flicker and back changes nothing). It happens before the slot's steps: every
  open crossing is cancelled (the SoC's meaning has changed under it; the
  episodes are untouched), and every band's sums are rewritten into those the
  new battery would have measured: the energy x₂ and y scale by r and x₁ does
  not, so Σx₁x₂ and Σx₁y scale by r, Σx₂² and Σx₂y by r², the bound sums and the
  kWh moved by r; `C` becomes r·C and `k` is unchanged. `installed` takes the
  new level.
- A first level, a level for a different entity (another sensor was picked), and
  a slot without a level only record or change nothing: no adjustment without a
  known earlier level; no sensor configured, no adjustment (decay only).
- Because the feed reads the sensor's history like the SoC's, a **history
  recalculation passes through a stack change at its slot** and ends in the
  terms of the current installed capacity; no slot of the change is stored.
  Without history for part of the window nothing is adjusted there.

**Tests.** The pure parts are zero-mock: every case of the crossing (a rise, a
fall, a cancelled one, one beyond the tolerance, a tainted one, the last band,
band 0), the fit against a simulated battery of known capacity and loss per kWh,
the purity rule (a rise with more than one discharge step is invalid, one with
exactly one step is valid; the mirror for a fall; an unknown resolution counts
as 0, a set one is used, the one from before a recalculation is the fallback),
the weighting, the stack rescale (`C` scales, `k` does not; a flicker and back
changes nothing; open crossings are cancelled; a first level and another entity
only record), a replay through a change equal to live operation through it, and
restart equal to uninterrupted operation. The fixture `history_20261204.json.gz`
(28 days, made with `utils/import_debug_export.py`; it holds the real stack
change from 2.11 to 6.33 kWh, its `unavailable` flickers and a 56-second dip
back to 2.11) pins the capacity, the bounds, the loss and the crossings per band
within a tolerance the Lead fixes after the first replay; a prototype of these
rules on it gives about 4.37 kWh and 6.9 % loss per kWh moved, from 416 pure of
425 closed crossings.

## Consequences

- A configuration change **without** migration: an existing entry stops setting
  up until the human assigns the four counters in the options flow; the old keys
  are ignored. Entry ID, unique IDs and entity IDs stay; recorder statistics
  continue. The README, translations (en, de) and the tests that name the old
  lists change.
- The standby sensor is unaffected, but it now reads its BMS inputs from the two
  named pickers.
- Charge and discharge efficiency become available after the first pure run; the
  battery efficiency after the first closed episode of a band in range (the
  first, partial episode of a band is never counted). The history recalculation
  fills them from up to 10 days at once. After an upgrade from the span method
  the battery efficiency is unavailable until then, as the span value is no
  longer read.
- The estimates trail real time by at least 125 min.
- Efficiency depends on power level (A3): a sensor is an average over the powers
  that occurred in its measurements; it is not a figure for any given power. The
  bands show it along the SoC.
- Roundtrip runs slightly high (decision 8).
- The calculated capacity (decision 15) is slow in the first days: a band needs
  2 rises and 2 falls to have a capacity, and a crossing is 4 to 6 points of a
  1-point sensor, so one measurement is noisy; the kWh weights and the history
  recalculation (10 days) carry it.
- Counter resolution (10 Wh) and SoC resolution (1 point) leave noise in a
  single measurement; the kWh weight averages it out, and an episode's stored
  energy changes by one point at most.
- The history recalculation gets one more pass over a few thousand slots; its
  cost is small next to ADR-022's measured phases, and independent of them.

## Points that were assumptions, not questions to the human

Because nothing in the grill rejected or confirmed them explicitly: the derived
power series (not the effective series) as the measurement basis; the gross
energy as the decay weight (decision 7); for decision 15, the weight of a band
(its counted kWh moved), the decay by kWh moved, the weighting of the bounds,
the published values, the installed level at the slot's start, the absence of a
threshold, and the constants (`CROSSING_TOLERANCE`, `CAPACITY_MIN_CROSSINGS`).

## Amendment — 2026-12-19 (ADR-030, the PV noise switch)

**Reason:** ADR-030 decision 10 amends decision 4, and the statement of decision
12 that nothing changes holds only for the switch (off by default) that ADR-030
adds.

**Decision:** Decision 4: with the switch off, any non-zero PV or EPS reading
makes a slot impure, no tolerance, as before; with it on, a PV input counts as
active only when its noise-deducted value is above 0 W, so a slot whose only PV
reading is a string toggling at or below its noise level gate is pure, and a
string above the gate keeps it impure. The EPS rule is unchanged. Decision 12
holds "with the switch off". The history of the efficiency machines follows the
switch when the human presses Re-calculate History (ADR-030 decision 9;
TASK-0058, TASK-0059). **Decided by:** human (ADR-030, accepted 2026-12-14)
