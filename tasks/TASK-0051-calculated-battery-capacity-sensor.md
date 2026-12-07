# Task: Calculated battery capacity sensor

- **Status:** open — the design is decided (2026-12-06); Draft ADR-023 decision
  15 (amended the same day for the installed-capacity sensor and the purity
  rule) awaits the human's confirmation. Not released for code.
- **Capability:** CAP-9 (battery efficiency; extends it)
- **Related ADRs:** \[ADR-023 (decision 15, Draft), ADR-020, ADR-021, ADR-025,
  ADR-029 (the typed contract)\]
- **Dependencies:** none open. It extends the band machine of ADR-023 decision 6
  (`BatteryState`, TASK-0025 and the band rework, done) and shares
  `calculation.py`, `history.py`, `sensor.py`, `coordinator.py`, `catalog.py`,
  `effy_exports.py` and the translations with it.
- **Gate:** requested by the human on 2026-12-04; reworked to the band machine
  on 2026-12-06; the human's decisions of 2026-12-06 below.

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

Formalizations by the Lead ◇ (in the Draft ADR, for the human's review): the
weight of a band is its counted kWh moved; the bounds are weighted the same way;
a band has a capacity only with 2 rises and 2 falls; the published values
`capacity` (series, quantity, function), direction `output`, role `bms`; the
resolution comes from the efficiency machine's learned counter resolution, and
an unknown one makes a crossing invalid; the installed level is the last number
at or before a slot's start; any change of it is a stack change (no threshold),
cancels the open crossings and rescales the sums; a new sensor entity or a first
level only records; the option is `installed_capacity_sensor` and needs the SoC
sensor.

## Open item — the fixture

The export of 2026-12-04 is not in the repository (only `charge_smear_tick`).
The human supplies it (made with `utils/import_debug_export.py`); until then the
fixture test that pins the numbers of the evidence stays open, and everything
else is built and tested with pure scenarios and simulated batteries.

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
  efficiency machine, handed to the battery feed; unknown means invalid). One
  step is valid, two are not; the (at most one step) energy of the other counter
  is still counted.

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

- Given a replay of a debug export of 2026-12-04 (when supplied), then the
  capacity, its bounds and the loss reproduce the evidence table within a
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
`tests/test_effy_exports.py`, `tests/test_published_sensors.py`, the debug
export fixture).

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

<!-- Filled by the Worker AFTER implementation. Be exact — downstream tasks
     depend on this information. -->

## Review

<!-- Filled after the reviewer pass. -->
