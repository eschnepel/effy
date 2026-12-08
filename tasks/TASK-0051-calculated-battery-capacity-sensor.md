# Task: Calculated battery capacity sensor

- **Status:** done — released by the human 2026-12-07 ("confirmed. carry on.");
  ADR-023 decision 15 accepted the same day. Worked inline (no sub-agent tool):
  worker, then reviewer (PASS). Re-opened by the human 2026-12-08 ("isn't done
  yet": the history recalculation must cover the sensor; the unknown resolution
  is 0, the fallback through a recalculation); done again, see Review.
- **Capability:** CAP-9 (battery efficiency; extends it)
- **Related ADRs:** \[ADR-023 (decision 15), ADR-020, ADR-021, ADR-025, ADR-029
  (the typed contract)\]
- **Dependencies:** none open. It extends the band machine of ADR-023 decision 6
  (`BatteryState`, TASK-0025 and the band rework, done) and shares
  `calculation.py`, `history.py`, `sensor.py`, `coordinator.py`, `catalog.py`,
  `effy_exports.py` and the translations with it.
- **Gate:** requested by the human on 2026-12-04; reworked to the band machine
  on 2026-12-06; the human's decisions of 2026-12-06 below; the fixture arrived
  2026-12-07.

## Goal

Effy shows the battery capacity that the measurements imply, as
`sensor.effy_battery_capacity_calculated`, in kWh, **published like the battery
efficiency** (it is the one capacity figure Effy has, ADR-023 decision 1). Each
band of the SoC has a **rated capacity** from its own crossings; the sensor is
the mean of the rated capacities of the bands inside the BMS's minimum and
maximum SoC, **weighted by each band's counted kWh moved**. On a **stack
change** the estimate is adjusted, not reset. The task does **not** change the
battery efficiency, the episodes, or any loss, effective, share, standby or
roundtrip calculation.

The band machine already reads the raw states of the SoC sensor and of the
charge and discharge counters. A **crossing** is the same measurement for a
different question: how much energy moves while the SoC goes **once through a
whole band**, bar to bar, in one direction. A crossing of a 5-point band has a
known ΔSoC (4 to 6 points with the tolerance) and exactly counted energy, so it
needs no boundary-slot convention and no valley.

## Evidence (why)

Two exports of the human's installation, swings of at least 40 SoC points
without a missing slot, energy from the derived charge and discharge power
series (kW ÷ 12 per slot), SoC from its 5-minute mean. The numbers come from the
span method's half-swings; the crossings read the raw states and must
**reproduce** them within a tolerance (the first acceptance test below):

| Export | Declared | kWh per 100 points, charge on rises | discharge on falls | fit of net energy to ΔSoC, with a loss per kWh moved |
| -- | -- | -- | -- | -- |
| curated fixture, 15 swings | 2.11 kWh | 2.04 | 1.80 | 1.84 kWh, 6.4 % per kWh |
| export of 2026-12-04 (after a stack upgrade), 32 swings | 6.33 kWh | 4.95 | 4.07 | 4.32 kWh, 9.9 % per kWh |

The measured capacity is 87 % (before) and 68 % (after the upgrade) of the
declared one. The discharge side is a lower and the charge side an upper bound
of the energy stored per 100 points. An episode of a band (ADR-023 decision 6)
starts and ends at the same bar, so its stored energy has changed by one point
at most and it says nothing about the capacity: the crossings between two bars
do.

## Decisions of the human (2026-12-06)

1. **Estimator:** the two-unknown fit (capacity and loss per kWh moved), **per
   band**: a rated capacity per band; the overall value is weighted by kWh over
   the bands between the BMS's minimum and maximum SoC. The two bounds
   (`capacity_from_discharge`, `capacity_from_charge`) are attributes.
1. **Ageing:** the 5 % per kWh decay, and on a **stack change** the estimate is
   adjusted based on the change. The change is read from the **BMS's
   installed-capacity sensor** (its history is available): a new option, ratios
   only.
1. **Use of the result:** a sensor **created and published like the battery
   efficiency** (contract, recorder statistics, restore); it feeds no other
   calculation.
1. **Bands:** those wholly inside the BMS's minimum and maximum SoC.
1. **Constants:** `CROSSING_TOLERANCE` = 1 and `CAPACITY_MIN_CROSSINGS` = 2 (per
   direction, now **per band**) as first values; the replay may change them.
1. **Decay by kWh moved** (not kWh in; a fall has almost none).
1. **Pure crossings only:** a rising crossing is invalid if the discharge
   counter rose by more than a single resolution step over it; a falling
   crossing is invalid if the charge counter rose by more than a single
   resolution step.

Formalizations by the Lead ◇ (in ADR-023 decision 15, accepted): the weight of a
band is its counted kWh moved; the bounds are weighted the same way; a band has
a capacity only with 2 rises and 2 falls; the published values `capacity`
(series, quantity, function), direction `output`, role `bms`; the resolution
comes from the efficiency machine's learned counter resolution (human
2026-12-08: not known yet it is 0, so any reading of the other counter
invalidates; once set that value is used; a history recalculation falls back to
the value from before it); the installed level is the last number at or before a
slot's start; any change of it is a stack change (no threshold), cancels the
open crossings and rescales the sums; a new sensor entity or a first level only
records; the option is `installed_capacity_sensor` and needs the SoC sensor.

## The fixture (delivered 2026-12-07) and what the Lead's prototype found

`tests/fixtures/debug_export/curated/history_20261204.json.gz` (28 days, real
raw states of the SoC and of the charge and discharge counters; its battery
efficiency per band is already pinned in `test_debug_export_fixtures.py`). Facts
the worker needs:

- **The installed-capacity history is in the file, under the legacy key
  `cache["capacity"]`** (entity `sensor.battery_capacity`, in the `raw` event
  shape), and `Cache.from_snapshot` ignores that key. Its config still says
  `capacity_entity`. A replay helper in `tests/replay.py` (beside
  `with_bridged_raw_reads`) moves it into `cache["raw"]` and sets
  `installed_capacity_sensor` from `capacity_entity`; nothing else reads it. The
  feed reads the installed sensor from **raw states** (the export has no
  statistics for it).
- **A real stack change is in it:** 2.11 → 6.33 kWh (r = 3) 9 hours into the
  window, with many `unavailable` flickers around it (skipped by the level
  rule). It also holds a real flicker of **6.33 → 2.11 → 6.33 within 56
  seconds** (2026-03-12 00:06:05 to 00:07:01 in the shifted dates): with the
  level taken at the slot's start no slot sees it. A test pins that.
- `with_estimated_soc_states` leaves this export alone (it holds real raw SoC).
- **Reference numbers** (the Lead's throwaway prototype of this task's rules on
  this file, all 18 bands, no limit sensors, decayed sums, rescaled at the
  change): 425 closed crossings, **416 pure**; a capacity in 16 bands (the last
  two bands have too few crossings); per-band `C` between 3.9 and 4.8 kWh,
  rising towards the high bands; overall **C ≈ 4.37 kWh, k ≈ 6.9 %**, the bounds
  below and above it in every band (`C_discharge` 3.8 to 4.6, `C_charge` 4.0 to
  5.2), which fits the 4.32 kWh of the evidence. **Without the purity rule** the
  high bands go wrong (bands 80–90: `k` 25–28 %, `C` 4.9–5.4 kWh), which is what
  the rule is for. The worker's replay should land near these; the tolerances of
  the pinned numbers are fixed after it.

## Acceptance Criteria

- Given a battery with the charge and discharge counters and the SoC sensor (the
  condition of `battery_enabled`), then
  `sensor.effy_battery_capacity_calculated` exists (unique ID
  `<entry_id>_battery_capacity_calculated`): unit kWh, device class energy
  storage, state class `measurement`, rounded to 0.01. It is removed from the
  entity registry otherwise; its recorded states stay.

- Given a band, then it has a **rise** and a **fall** crossing, kept like its
  episode (`BandRun`) but separate from it, so the efficiency per band is
  unchanged. A rise opens when the SoC steps into the band from below its low
  bar, to a level `s0` at most `CROSSING_TOLERANCE` above the low bar; it closes
  when a step reaches the upper bar or above, at a level at most the tolerance
  above it (the last band's upper bar is 100); it is cancelled if the SoC falls
  below the low bar first. A fall is the mirror image. Band 0 has no crossing. A
  step beyond the tolerance (41 → 2 → 5 → 42), a gap, a SoC without a number and
  a slot without a SoC mean cancel every open crossing; a tainted crossing
  (decision 6) is not counted; short outages are bridged as in decision 6.

- Given a crossing, then it is **valid** only if it is pure: a rise whose
  discharge counter rose by at most one resolution step, a fall whose charge
  counter rose by at most one resolution step (the resolution learned by the
  efficiency machine, handed to the battery feed; not known yet it is 0, so any
  reading of the other counter invalidates; the learned value once set; after a
  history recalculation the replay's own value, else the one from before it).
  One step is valid, two are not; the (at most one step) energy of the other
  counter is still counted.

- Given a closed crossing that is valid and not tainted, then it is one
  measurement of its band: ΔSoC = `s1 − s0` (negative for a fall), Σ charge and
  Σ discharge the rises of the two counters over it, the kWh moved their sum.

- Given the measurements of a band, then it keeps the decayed normal equations
  of `Σ charge − Σ discharge = C · ΔSoC / 100 + k · (Σ charge + Σ discharge)`
  (sums of x₁², x₁x₂, x₂², x₁y, x₂y), decayed at 5 % per kWh **moved** before
  each measurement is added, the decayed sums of the two bounds, and the counts
  of its rises, falls and kWh moved.

- Given a band with at least `CAPACITY_MIN_CROSSINGS` rises and falls and a well
  conditioned fit, then it has a rated capacity `C` and a loss `k`; a `C` that
  is not positive is never shown. A bound needs only its own direction.

- Given the sensor's value, then it is `Σ wᵦ·Cᵦ ÷ Σ wᵦ` over the bands that lie
  wholly inside the BMS's current minimum and maximum SoC (the rule of
  `band_efficiency`: an unset limit sensor, or one without a number, is no
  limit), `wᵦ` the band's counted kWh moved. It follows a change of a limit
  sensor at once. It is **unavailable** (not unknown) while no band in range has
  a capacity.

- Given the attributes, then `capacity_per_band` (kWh, `null` before a
  capacity), `loss_per_kwh_per_band` (%), `crossings_per_band` (rises and falls)
  and `counted_kwh_per_band` (keyed `"0-5"` to `"95-100"`), `loss_per_kwh` (%),
  `capacity_from_discharge`, `capacity_from_charge`, `counted_crossings`,
  `counted_kwh`, `first_processed_slot` and `last_processed_slot` are there.

- Given the contract, then the sensor is published like the battery efficiency
  (`catalog.describe_capacity`): series, quantity and function `capacity` (new
  values, symbols `EFFY_SERIES_CAPACITY`, `EFFY_QUANTITY_CAPACITY`,
  `EFFY_FUNCTION_CAPACITY` and `EFFY_BATTERY_CAPACITY_ENTITY_ID` in
  `effy_exports.py`), scope `system`, span `slot`, role `bms`, direction
  `output`, aggregations `[mean, min, max]`; `schema_version` stays 2; it is in
  `sensors` of `sensor.effy_recalculated_from` only while the sensor exists.

- Given the slot job, the restart and the history button, then the open
  crossings and the bands' sums are part of `BatteryState`, saved and restored
  with it (older data starts empty), a restart in the middle of a crossing
  equals uninterrupted operation, and the history recalculation replays them
  with the battery rebuild; a band the replay measured no crossing in keeps its
  previous sums (as `battery_keep_estimate`). The rebuild summary holds
  `capacity_kwh`, `capacity_crossings` and `capacity_loss_per_kwh`.

- Given the option `installed_capacity_sensor` (optional; needs the SoC sensor;
  in the options flow, translations en and de), then a level of it that differs
  from `BatteryState.installed` (same entity) is a stack change: before the
  slot's steps, the open crossings are cancelled and the band sums are rewritten
  so that `C` scales by the new over the old and `k` does not (x₂ and y by r, x₁
  not); the efficiency is untouched; a flicker and back changes nothing; a first
  level, another entity and a slot without a level only record or change
  nothing; no sensor means no adjustment. A restart keeps `installed` and the
  adjustment; a history recalculation passes through a change at its slot and
  ends in the terms of the current installed capacity (equal to live operation
  through the same change).

- Given the sensor, then it takes part in no loss, effective, share, standby or
  roundtrip calculation, and the efficiency per band, the rows and the other
  sensors of an entry are identical with and without it (a test pins this).

- Given the translations en and de, then the sensor name, the attributes (and
  the stack option, if any) are there. Given the README, then the battery
  section names the sensor, the formula, the weighting, the constants, the
  publication, the stack adjustment, that it does not change the battery
  efficiency, and why the crossings, not the episodes, carry the information.

- Given a replay of `history_20261204.json.gz` (installed-capacity history
  included, see above), then the capacity, its bounds, the loss, the crossings
  per band and the stack change reproduce the reference numbers within a
  tolerance the Lead fixes after the first replay; the stored fixtures that hold
  the old battery summary keep comparing only what they hold.

## Estimated File / Module Footprint (hint, not a commitment)

`calculation.py` (the crossing runs and the band sums beside `BandRun` and
`BandEstimate`, the pure fit and weighting, the stack rescale, the restore
functions, `battery_keep_estimate`, `rebuild_summary`), `history.py` (the
installed sensor's raw states per slot, the counters' resolution handed to the
feed), `sensor.py` (the entity, like `EffyBatteryEfficiencySensor`),
`coordinator.py` (the combined value beside `battery_efficiency`, the limit
subscription, the stack comparison at setup), `catalog.py`
(`describe_capacity`), `effy_exports.py`, `const.py`, `config_flow.py` (the
installed-capacity picker and its validation), `translations/en.json`,
`translations/de.json`, `README.md`, `GLOSSARY.md`, `adr/023-...` (decision 15
confirmed), and tests for each (`tests/test_battery_bands.py`,
`tests/test_battery_feed.py`, `tests/test_efficiency_sensor.py`,
`tests/test_effy_exports.py`, `tests/test_published_sensors.py`,
`tests/replay.py` and `tests/test_debug_export_fixtures.py` for the new
fixture).

## Definition of Done

- Tests green (`pytest`, zero-mock for pure code, the in-memory recorder world
  for recorder behaviour) · `uv run pre-commit run --all-files` passes (ruff,
  ruff-format, mdformat, mypy)
- Docs updated where this task changes text (README battery section;
  translations en and de; ADR-023 decision 15 set to Accepted by the human; the
  glossary) · no open ADR conflicts
- `Delivered Artifacts` block completed and accurate
- No new external dependencies (standard library only; the fit is a 2×2 solve);
  `tasks/DEPENDENCIES.md` unchanged

## Consumed Interfaces

<!-- Filled by the Lead Agent BEFORE implementation. Checked 2026-12-06; extended the same day for publishing and the stack option. -->

- `calculation.BatteryState`, `BandEstimate`, `BandRun`, `BatSlot` (with
  `soc_level`, `soc_events`, `charge_level`, `charge_events`, `discharge_level`,
  `discharge_events`), `battery_step`, `_band_step`, `_band_transition`,
  `_count_energy`, `_piece_energy`, `_counter_rise`, `_begin_runs`,
  `_band_low_bar`, `_band_high_bar`, `band_efficiency`, `band_label`,
  `battery_feed`, `battery_restore_data`, `battery_state_from_restore`,
  `battery_keep_estimate`, `rebuild_summary`, `decay_add`, `DecayedRatio`,
  `EFF_DECAY_PER_KWH`, `EFFICIENCY_BAND_COUNT`, `EFFICIENCY_BAND_WIDTH`,
  `OUTAGE_BRIDGE`.
- `history.async_update_battery`, `async_rebuild_battery`, `soc_steps_by_slot`,
  `counter_steps_by_slot`.
- `sensor.EffyBatteryEfficiencySensor`, `EffyRoundtripEfficiencySensor` (the
  restore and the entity lifecycle), `coordinator.battery_state`,
  `battery_enabled`, `battery_efficiency`, `restore_battery`,
  `subscribe_battery`, `subscribe_soc_limits`.
- `tests/replay.py` (`replay_rebuilds`, `with_estimated_soc_states`),
  `tests/test_debug_export_fixtures.py`, `tests/test_battery_bands.py`,
  `tests/test_battery_feed.py`, `utils/import_debug_export.py`.
- `catalog.describe_efficiency` and `_descriptor` (the model of the capacity's
  descriptor), `effy_exports.py` (`EFFY_SERIES_*`, `EFFY_QUANTITY_*`,
  `EFFY_FUNCTION_*`, `EFFY_EFFICIENCY_AGGREGATIONS`, `EffySeries`,
  `EffyQuantity`, `EffyFunction`), the published-sensors test pins
  (`tests/test_effy_exports.py`, `tests/test_published_sensors.py`), the options
  flow and its validation (`config_flow.py`, `const.py`, `translations/`) for
  the installed-capacity picker, beside `min_soc_sensor` / `max_soc_sensor`;
  `history.async_read_counter_resolution` and `RunState.resolution` for the
  resolution; `BatSlot`, `battery_feed`, `BatteryState` (extended by this task).

## Delivered Artifacts

- `custom_components/effy/calculation.py` → constants `CROSSING_TOLERANCE`
  (1.0), `CAPACITY_MIN_CROSSINGS` (2); classes `BatteryContext`
  (`charge_resolution`, `discharge_resolution`, `installed_entity`),
  `CrossingRun`, `CapacityBand`, `CapacityResult`; `BatSlot.installed_level`;
  `BatteryState.capacity`, `.rises`, `.falls`, `.installed`,
  `.installed_entity`; functions `battery_step(state, slot, context=…)`,
  `battery_feed(state, slots, now, delay=…, context=…)`, `band_fit(band)`,
  `capacity_result(bands, low=None, high=None)`; extended:
  `battery_keep_estimate`, `battery_restore_data`, `battery_state_from_restore`,
  `rebuild_summary` (adds `capacity_kwh`, `capacity_crossings`,
  `capacity_loss_per_kwh`). Private: `_crossing_transition`, `_commit_crossing`,
  `_add_crossing`, `_rescale_capacity`, `_apply_installed`,
  `_count_crossing_energy`, `_band_in_range`, `_capacity_from_data`,
  `_crossings_from_data`. Changed 2026-12-08: a `None` resolution in
  `BatteryContext` counts as 0 in `_commit_crossing`;
  `run_keep_estimates(rebuilt, previous)` also keeps, per counter, the
  `resolution` that the replay learned none for (the replay's own value wins).
- `custom_components/effy/history.py` →
  `async_update_battery(..., resolution=None)` and
  `async_rebuild_battery(..., resolution=None)` (the installed sensor's raw
  states per slot, the counters' resolution into a `BatteryContext`).
- `custom_components/effy/coordinator.py` →
  `EffyCoordinator.battery_capacity(state)` (→ `CapacityResult | None`),
  `_learned_resolution()`; the update and the rebuild pass the efficiency
  machine's resolution.
- `custom_components/effy/sensor.py` → `EffyBatteryCapacitySensor`
  (`sensor.effy_battery_capacity_calculated`, unique ID
  `<entry_id>_battery_capacity_calculated`), `_battery_capacity_unique_id`;
  created and removed with the battery efficiency in
  `_battery_efficiency_entities`.
- `custom_components/effy/catalog.py` → `describe_capacity(entity_id)`.
- `custom_components/effy/effy_exports.py` → `EFFY_BATTERY_CAPACITY_ENTITY_ID`,
  `EFFY_SERIES_CAPACITY`, `EFFY_QUANTITY_CAPACITY`, `EFFY_FUNCTION_CAPACITY`,
  `EFFY_CAPACITY_AGGREGATIONS`; the `Literal` types gain `"capacity"`;
  `schema_version` stays 2.
- `custom_components/effy/const.py` → `CONF_INSTALLED_CAPACITY_SENSOR`
  (`installed_capacity_sensor`), `BATTERY_CAPACITY_KEY`; `inputs.py` →
  `installed_capacity_id(options)` (also a role that no other sensor may have);
  `config_flow.py` → the picker (sensor, number, input_number), the error
  `installed_capacity_needs_soc`; `translations/en.json`, `de.json` → the
  option, the error, the entity name `battery_capacity_calculated`.
- `utils/import_debug_export.py` → `installed_capacity_sensor` in `_ROLES`
  (anonymized as `battery_installed_capacity`; `capacity_entity` stays for old
  exports).
- Docs: `README.md` (option, "Calculated battery capacity", contract rows),
  `GLOSSARY.md`, `adr/023-…` decision 15 (accepted), `tasks/adr-summary.md`.
- Tests: new `tests/test_battery_capacity.py` (pure, 34),
  `tests/test_battery_capacity_replay.py` (the real export, 5); extended
  `test_battery_feed.py`, `test_coordinator_slot.py`, `test_config_flow.py`,
  `test_efficiency_sensor.py`, `test_published_sensors.py`,
  `test_effy_exports.py`, `test_battery_bands.py`,
  `test_import_debug_export.py`, `test_catalog.py`,
  `test_rebuild_keeps_estimates.py`, `test_standby_sensor.py`; `tests/replay.py`
  → `with_installed_capacity`, `replay_battery`, and `replay_rebuilds` hands the
  battery rebuild the learned resolution. `tests/test_fixture_support.py`: the
  runner test now picks its fixture with `sorted(...)[0]` (it took the first one
  the directory listed, which the second fixture changed).
- External dependencies added: none (`tasks/DEPENDENCIES.md` unchanged).

## Review

Reviewer pass (inline, 2026-12-07) against the checklist:

1. **Acceptance criteria:** all pass. The pure machine, the fit (a simulated
   battery's 5 kWh and 5 % are recovered), the purity rule (one step valid, two
   not, unknown resolution 0, a set one used, the one from before a
   recalculation the fallback), the stack change (capacity ×r, loss unchanged,
   open crossings cancelled, a flicker and back changes nothing, another entity
   or a first level only records), restart at every cut point, the replay's
   bands kept and rescaled, the published values (schema stays 2), the entity
   and its registry removal, the options flow and translations, the README.
1. **The real export** (`history_20261204.json.gz`): **4.371 kWh**, **6.97 %**
   per kWh moved, bounds 4.16 and 4.67 kWh, 409 counted crossings, installed
   6.33 kWh at the end; the Lead's prototype said 4.37 / 6.9 % / 416 before
   taint and boundary effects. Without the installed sensor the 2.11 kWh hours
   pollute the fit (4.29 kWh, 8.4 %); the efficiency per band is identical with
   and without it.
1. **ADRs:** within ADR-023 decision 15. One deviation resolved by correcting
   the ADR text: a replay keeps the previous sums of a band that has no rated
   capacity (the efficiency's rule), not only of one with no crossing at all.
1. **Delivered Artifacts** match the code (names, signatures, paths).
1. **Existing tests:** the whole suite passes (2,790 tests); ruff, ruff-format,
   mypy and mdformat clean. Two pins changed on purpose (the contract's value
   lists, the entity lists), one test of the fixture runner was made
   order-independent.
1. **Dependencies:** none added.

Observations for the human (not changed):

- A step of the SoC sensor exactly at a slot boundary is read as the next slot's
  starting level, which the machine cannot tell from a missed one: every episode
  and crossing then begins again. Real states carry microseconds, so it is rare;
  the simulated tests avoid it (see `simulate` in
  `tests/test_battery_capacity.py`).
- `utils/import_debug_export.py` has no generic name for `min_soc_sensor` and
  `max_soc_sensor` either (an export of a setup with them keeps those entity
  IDs).
- The first days are noisy (a band needs 2 rises and 2 falls);
  `CROSSING_TOLERANCE` and `CAPACITY_MIN_CROSSINGS` are first values the replay
  does not contradict.

Second pass (inline, 2026-12-08), after the human's two points:

1. **The history recalculation covers the sensor.** Both entry points (the
   button and the recalculation after a change of the formula) go through
   `_async_recalculate_history_locked`, which rebuilds the battery machine, so
   the capacity is replayed with the efficiency and every sensor that subscribes
   to the machine is told. Pinned by tests that did not exist: the rebuilt state
   reaches the subscribers and gives the capacity; a band the replay gave no
   capacity keeps the earlier one, rewritten to the installed capacity the
   replay ends with; a failing rebuild leaves the capacity as it was; the sensor
   is in the `sensors` attribute of `sensor.effy_recalculated_from` in its own
   group. A change of the installed-capacity option does not start a
   recalculation by itself, like the SoC options and limits (the formula
   signature, ADR-027 decision 6, only holds the counters, the PV, the EPS, the
   additional and the household sensors).
1. **The resolution.** Not known yet it is 0 (a fresh install): any reading of
   the other counter invalidates a crossing. Once the efficiency machine has
   learned it, that value is used. A recalculation keeps the value from before
   for each counter the replay learned none for (`run_keep_estimates`, so the
   efficiency machine and the live feed keep it too), and the battery rebuild is
   handed that merged value. A replay's own value wins where it has one.
1. **The real export** still gives 4.37 kWh, 6.97 % and 409 crossings (its
   resolution is learned by the efficiency replay).
1. **Limit:** a setup without a pair of counters for the efficiency has no
   efficiency machine that learns a resolution, so it stays 0 there.
