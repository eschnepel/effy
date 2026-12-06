# Task: Calculated battery capacity sensor

- **Status:** open (not released: the open decisions below need the human)
- **Capability:** CAP-9 (battery efficiency; extends it)
- **Related ADRs:** [ADR-023, ADR-020, ADR-021, ADR-025]. ADR-023 needs a new
  decision (or a new ADR) before implementation; the Lead drafts it from the
  decisions below.
- **Dependencies:** none open. It extends the band machine of ADR-023 decision 6
  (`BatteryState`, TASK-0025 and the band rework, done) and shares
  `calculation.py`, `history.py`, `sensor.py`, `coordinator.py` and the
  translations with it.
- **Gate:** requested by the human on 2026-12-04 ("create a task file to create
  a sensor for the calculated capacity"); reworked on 2026-12-06 to the band
  machine, after the span method and the capacity entity were removed. Not
  released for work.

## Goal

Effy shows the battery capacity that the measurements imply, as
`sensor.effy_battery_capacity_calculated`, in kWh. There is no declared capacity
to compare it with any more (the capacity entity is gone, ADR-023 decision 1):
the sensor is the one capacity figure Effy has. This task **shows** it; it does
**not** change the battery efficiency, the bands' episodes or any existing
sensor (see the open decisions).

The band machine already reads the raw states of the SoC sensor and of the
charge and discharge counters and counts the energy while the SoC is inside a
band. A **crossing** is the same measurement for a different question: how much
energy moves while the SoC goes **once through a whole band**, from one bar to
the other, in one direction. A crossing of a 5-point band has a known ΔSoC (5
points, to the sensor's resolution) and exactly counted energy, so it needs no
boundary-slot convention and no valley.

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

## Acceptance Criteria

- Given a battery with the charge and discharge counters and the SoC sensor (the
  condition of the battery efficiency, `battery_enabled`), then
  `sensor.effy_battery_capacity_calculated` exists (unique ID
  `<entry_id>_battery_capacity_calculated`): unit kWh, device class energy
  storage, state class `measurement`, rounded to 0.01. It is removed from the
  entity registry otherwise; its recorded states stay.

- Given a band, then it has two crossings, a **rise** and a **fall**, kept like
  its episode (`BandRun`) but separate from it, so the efficiency per band is
  unchanged:

  - A **rise** opens when the SoC steps into the band from below its low bar, at
    a level `s0` no more than `CROSSING_TOLERANCE` points (a constant, 1) above
    the low bar; it closes when a step reaches the upper bar or above, at a
    level `s1` no more than `CROSSING_TOLERANCE` above it. It is cancelled if
    the SoC falls below the low bar first.
  - A **fall** is the mirror image: it opens when the SoC steps into the band
    from at or above its upper bar, at a level no more than the tolerance below
    it, and closes when a step goes below the low bar (no more than the
    tolerance below it); it is cancelled if the SoC rises to the upper bar
    first.
  - The bars 0 and 100 are the ends of the range: band 0 has no crossing (there
    is nothing below 0), the last band's upper bar is 100.
  - A step that lands further from the bar than the tolerance (the real sensor
    goes 41 → 2 → 5 → 42 within a second), a gap, a SoC without a number, and a
    slot without a SoC mean cancel every open crossing, as they end every
    episode (decision 6, Reset). A crossing is **tainted** by the rules of
    decision 6 (a counter piece that cannot be told) and then not counted. Short
    outages are bridged as in decision 6.

- Given a closed crossing that is not tainted, then it is one measurement of the
  band: ΔSoC = `s1 − s0` (negative for a fall), Σ charge and Σ discharge are the
  rises of the two counters over it (decision 6), and the net energy is Σ charge
  − Σ discharge.

- Given the measurements of a band, then it keeps the decayed normal equations
  of the fit

  ```
  Σ charge − Σ discharge = C · ΔSoC / 100 + k · (Σ charge + Σ discharge)
  ```

  (the sums of x₁², x₁x₂, x₂², x₁y and x₂y, with x₁ = ΔSoC / 100, x₂ = the kWh
  moved and y the net energy), decayed at 5 % per kWh of the crossing's kWh in
  (decision 7, `decay_add`'s rule) before each measurement is added, and the
  counts of its rises, its falls and its kWh moved. `C` is the capacity and `k`
  the loss per kWh moved.

- Given the sensor's value, then it is the solution `C` of the normal equations
  **summed over the bands that lie wholly inside the BMS's current minimum and
  maximum SoC** (the rule of `band_efficiency`, so a limit sensor that is unset
  or has no number is no limit), and `k` the other unknown. The normal equations
  are additive, so the bands are combined by adding their sums. The sensor
  follows a change of a limit sensor at once, like the battery efficiency.

- Given fewer than `CAPACITY_MIN_CROSSINGS` crossings of each direction in those
  bands (a constant, 2) or a fit that is not well conditioned (both unknowns
  need rises and falls), then the sensor is **unavailable** (not unknown); a `C`
  that is not positive is never shown.

- Given the attributes, then `loss_per_kwh` (%, `k`), `counted_crossings` (rises
  and falls in range), `counted_kwh` (kWh moved in them), `crossings_per_band`
  (keyed like the other per-band attributes, `"0-5"` to `"95-100"`) and
  `first_processed_slot` / `last_processed_slot` as the other efficiency sensors
  have them.

- Given the slot job, the restart and the history button, then the open
  crossings and the bands' sums are part of the battery state (`BatteryState`),
  saved with it and restored with it (older data without them starts empty), a
  restart in the middle of a crossing equals uninterrupted operation, and the
  history recalculation replays them over the window with the battery rebuild
  (TASK-0027). A band that the replay measured no crossing in keeps its previous
  sums (as `battery_keep_estimate` does for the efficiency per band, ADR-023
  decision 9).

- Given the replay of a debug export (ADR-025), then the rebuild summary of the
  battery holds `capacity_kwh`, `capacity_crossings` and `capacity_loss_per_kwh`
  and the fixture test compares them (a fixture of the 2026-12-04 export, made
  with `utils/import_debug_export.py`, pins the numbers of the evidence within a
  tolerance that the Lead fixes after the first replay; the stored fixtures that
  hold the old battery summary keep comparing only the slots).

- Given the entity, then it is **not** published to other integrations in this
  task and it takes part in no loss, effective, share, standby or roundtrip
  calculation, and the efficiency per band is identical with and without it: the
  rows and the other sensors of an entry are identical with and without it (a
  test pins this).

- Given the translations en and de, then the sensor name and the attributes are
  there.

- Given the README, then the battery section names the sensor, the formula, the
  constants, that it does not change the battery efficiency and why the
  crossings, not the episodes, carry the information.

## Open decisions (the human)

1. **Estimator.** Option A (above): the two-unknown fit, which separates the
   capacity from the loss per kWh moved. Option B: the capacity from the falls
   only (Σ discharge ÷ ΔSoC, a lower bound that does not need `k`) or from the
   rises only (an upper bound). Recommended: A; B's two bounds could be added as
   attributes (`capacity_from_discharge`, `capacity_from_charge`, which need two
   more sums per band) so that the fit can be judged.
1. **Ageing and a stack upgrade.** There is no declared capacity to notice a
   change by. The 5 % per kWh decay (decision 7) lets the estimate follow a
   changed capacity as the energy moves; a fast reset would need a rule of its
   own. Recommended: the decay only, no reset (ADR-023 decision 14 already
   leaves a reset on a stack upgrade out of scope).
1. **Use of the result.** Whether anything should one day use the calculated
   capacity (the stored energy, a state of health, a share of the declared
   figure the human may still have in a template). Out of scope here; the
   battery efficiency needs no capacity.
1. **Which bands count.** The bands inside the BMS's minimum and maximum SoC (as
   above, recommended: it is the range the battery really cycles in and the
   floor and ceiling carry the BMS's own balancing), or every band.
1. **Tolerance and minimum.** `CROSSING_TOLERANCE` = 1 point and
   `CAPACITY_MIN_CROSSINGS` = 2 per direction are the Lead's first values ◇; the
   replay of the 2026-12-04 export may change them (the sensor's SoC steps by
   one point at the real battery).

## Estimated File / Module Footprint (hint, not a commitment)

`calculation.py` (the crossing runs and the band sums beside `BandRun` and
`BandEstimate`, the pure fit, the restore functions, `battery_keep_estimate`,
`rebuild_summary`), `history.py` (nothing new is read: the slots of
`async_update_battery` already carry the raw steps), `sensor.py` (the entity,
like `EffyBatteryEfficiencySensor`), `coordinator.py` (the combined fit beside
`battery_efficiency`, the limit subscription), `const.py`,
`translations/en.json`, `translations/de.json`, `README.md`,
`adr/023-battery-system-efficiency-sensors.md` (a new decision), `GLOSSARY.md`
(Crossing), and tests for each (`tests/test_battery_bands.py` for the crossings
and the fit, `tests/test_battery_feed.py` for the chain,
`tests/test_efficiency_sensor.py` for the entity, the debug export fixture).

## Definition of Done

- Tests green (`pytest`, zero-mock for pure code, the in-memory recorder world
  for recorder behaviour) · `uv run pre-commit run --all-files` passes (ruff,
  ruff-format, mdformat, mypy)
- Docs updated where this task changes text (README battery section;
  translations en and de; the ADR decision; the glossary) · no open ADR
  conflicts
- `Delivered Artifacts` block completed and accurate
- No new external dependencies (standard library only; the fit is a 2×2 solve);
  `tasks/DEPENDENCIES.md` unchanged

## Consumed Interfaces

<!-- Filled by the Lead Agent BEFORE implementation. Checked 2026-12-06. -->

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

## Delivered Artifacts

<!-- Filled by the Worker AFTER implementation. Be exact — downstream tasks
     depend on this information. -->

## Review

<!-- Filled after the reviewer pass. -->
