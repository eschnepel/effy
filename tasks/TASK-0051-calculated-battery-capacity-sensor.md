# Task: Calculated battery capacity sensor

- **Status:** open (not released: the open decisions below need the human)
- **Capability:** CAP-9 (battery efficiency; extends it)
- **Related ADRs:** [ADR-023, ADR-020, ADR-021, ADR-025]. ADR-023 needs an
  amendment (or a new ADR) before implementation; the Lead drafts it from the
  decisions below.
- **Dependencies:** none open. It uses the valley machine of TASK-0024 and
  TASK-0025 (done) and shares `calculation.py`, `history.py`, `sensor.py`,
  `coordinator.py` and the translations with them.
- **Gate:** requested by the human on 2026-12-04 ("create a task file to create
  a sensor for the calculated capacity"), after the capacity check below. Not
  released for work.

## Goal

Effy shows the battery capacity that the measurements imply, next to the one the
capacity entity declares, as `sensor.effy_battery_capacity_calculated`, in kWh.
The battery efficiency (ADR-023 decision 6) multiplies the state of charge by
the declared capacity, so a declared capacity that does not fit the energy moved
biases every Δstored. This task **shows** the difference; it does **not** change
the battery efficiency, the bands or any existing sensor (see the open
decisions).

## Evidence (why)

Two exports of the human's installation, swings of at least 40 SoC points
without a missing slot, energy from the derived charge and discharge power
series (kW ÷ 12 per slot), SoC from its 5-minute mean:

| Export | Declared | kWh per 100 points, charge on rises | discharge on falls | fit of net energy to ΔSoC, with a loss per kWh moved |
| -- | -- | -- | -- | -- |
| curated fixture, 15 swings | 2.11 kWh | 2.04 | 1.80 | 1.84 kWh, 6.4 % per kWh |
| export of 2026-12-04 (after a stack upgrade), 32 swings | 6.33 kWh | 4.95 | 4.07 | 4.32 kWh, 9.9 % per kWh |

The measured capacity is 87 % (before) and 68 % (after the upgrade) of the
declared one. The discharge side is a lower and the charge side an upper bound
of the energy stored per 100 points. The span of a valley-to-valley measurement
(decision 6) starts and ends low, so its Δstored is near 0 and says nothing
about the capacity: the swings between a valley and the peak after it do.

## Acceptance Criteria

- Given a battery with the charge and discharge counters, the SoC sensor and the
  capacity entity (the condition of the battery efficiency,
  `history.battery_enabled`), then `sensor.effy_battery_capacity_calculated`
  exists (unique ID `<entry_id>_battery_capacity_calculated`): unit kWh, device
  class energy storage, state class `measurement`, rounded to 0.01. It is
  removed from the entity registry otherwise; its recorded states stay.

- Given a **half-swing**, the stretch of slots between a valley's end and the
  peak after it (a rise) or between a peak and the next valley's beginning (a
  fall), as the valley machine already finds them, then it counts when its SoC
  change is at least `CAPACITY_MIN_SWING` points (a constant, 40) and none of
  its slots is a problem of decision 6 (a missing statistic, a missing SoC, an
  unavailable capacity or one that changed by more than 1 %). Its sums are Σ
  charge, Σ discharge (half of each boundary slot, as in decision 6) and ΔSoC.

- Given the counted half-swings, then the estimate is the capacity `C` of the
  weighted least-squares fit

  ```
  Σ charge − Σ discharge = C · ΔSoC / 100 + k · (Σ charge + Σ discharge)
  ```

  with the 5 %-per-kWh decay of decision 7 on its normal equations (weight: the
  kWh moved), and `k` the loss per kWh moved. Example: the half-swings of the
  2026-12-04 export give `C` ≈ 4.3 kWh and `k` ≈ 0.10.

- Given fewer than `CAPACITY_MIN_SWINGS` counted half-swings (a constant, 4) or
  a fit that is not well conditioned (both unknowns need a rise and a fall),
  then the sensor is **unavailable** (not unknown); a `C` that is not positive
  is never shown.

- Given the attributes, then `declared_capacity` (kWh, the capacity entity's
  value now), `ratio` (calculated ÷ declared, %), `loss_per_kwh` (%, `k`),
  `counted_swings`, `counted_kwh` (kWh moved in the counted half-swings),
  `last_swing_end` and `first_processed_slot` / `last_processed_slot` as the
  other efficiency sensors have them.

- Given the declared capacity changes by more than 1 % (a stack upgrade, the
  rule of decision 6), then the estimate **starts again** (the old `C` was of
  another battery) and the sensor is unavailable until it has its minimum again.
  Open decision 2 settles whether a half-swing that contains the change is
  dropped or the estimate is kept.

- Given the slot job, the restart and the history button, then the sums are part
  of the valley state (`ValleyState`), saved with it and restored with it (older
  data without them starts empty), a restart in the middle of a half-swing
  equals uninterrupted operation, and the history recalculation replays them
  over the window with the battery rebuild (TASK-0027): an estimate the replay
  cannot reproduce keeps the previous one only where the rebuild keeps the
  battery efficiency's (Amendment 2026-11-29).

- Given the replay of a debug export (ADR-025), then the rebuild summary of the
  battery holds `capacity_kwh`, `capacity_swings` and `capacity_loss_per_kwh`
  and the fixture test compares them (a fixture of the 2026-12-04 export, made
  with `utils/import_debug_export.py`, pins the numbers of the evidence within a
  tolerance).

- Given the entity, then it is **not** published to other integrations in this
  task and it takes part in no loss, effective, share, standby or roundtrip
  calculation: the rows and the other sensors of an entry are identical with and
  without it (a test pins this).

- Given the translations en and de, then the sensor name and the attributes are
  there.

- Given the README, then the battery section names the sensor, the formula, the
  constants, that it does not change the battery efficiency and why the swings,
  not the valley spans, carry the information.

## Open decisions (the human)

1. **Estimator.** Option A (above): the two-unknown fit, which separates the
   capacity from the loss per kWh moved. Option B: the capacity from the falls
   only (Σ discharge ÷ ΔSoC, a lower bound that does not need `k`) or from the
   rises only (an upper bound). Recommended: A, shown with B's two bounds as
   attributes (`capacity_from_discharge`, `capacity_from_charge`) so that the
   fit can be judged.
1. **A half-swing that contains a capacity change.** Dropped (the estimate
   restarts at the next one) or the whole estimate reset at once. Recommended:
   reset the estimate when the declared capacity changes, and drop the
   half-swing.
1. **Use of the result.** Whether the battery efficiency and the bands should
   one day use the calculated capacity for Δstored. Out of scope here; it
   changes a measurement the human already relies on and needs its own ADR. The
   sensor shows the ratio so that the human can decide with data.
1. **SoC resolution and the band at the floor.** The energy at the lowest points
   (the bands 10-15 and 15-20 of the per-band attribute) is not a capacity
   measurement; the minimum swing of 40 points keeps it out, but the human may
   want the fit restricted to a SoC range (for example 20 to 90).

## Estimated File / Module Footprint (hint, not a commitment)

`calculation.py` (the half-swing sums beside `ValleyState`, the pure fit, the
restore functions), `history.py` (nothing new is read: the slots of
`async_update_battery` carry what is needed; the rebuild summary), `sensor.py`
(the entity, like `EffyBatteryEfficiencySensor`), `coordinator.py`, `const.py`,
`translations/en.json`, `translations/de.json`, `README.md`,
`adr/023-battery-system-efficiency-sensors.md` (amendment), and tests for each
(`tests/test_valley_spans.py` for the sums and the fit,
`tests/test_battery_feed.py` for the chain, `tests/test_efficiency_sensor.py`
for the entity, the debug export fixture).

## Definition of Done

- Tests green (`pytest`, zero-mock for pure code, the in-memory recorder world
  for recorder behaviour) · `uv run pre-commit run --all-files` passes (ruff,
  ruff-format, mdformat, mypy)
- Docs updated where this task changes text (README battery section;
  translations en and de; the ADR amendment) · no open ADR conflicts
- `Delivered Artifacts` block completed and accurate
- No new external dependencies (standard library only; the fit is a 2×2 solve);
  `tasks/DEPENDENCIES.md` unchanged

## Consumed Interfaces

<!-- Filled by the Lead Agent BEFORE implementation. Checked 2026-12-04. -->

- `calculation.ValleyState`, `SpanSums`, `SpanPoint`, `ValleyEstimate`,
  `valley_step`, `_span_step`, `_measure_span`, `valley_feed`,
  `valley_restore_data`, `valley_state_from_restore`, `valley_keep_estimate`,
  `_slot_problem`, `_valid_capacity`, `CAPACITY_TOLERANCE`, `decay_add`,
  `DecayedRatio`, `EFF_DECAY_PER_KWH`, `BatSlot` (with `soc_level` and
  `soc_events`).
- `history.battery_enabled`, `async_update_battery`, `async_rebuild_battery`,
  `capacity_by_slot`; `calculation.rebuild_summary`.
- `sensor.EffyBatteryEfficiencySensor`, `EffyRoundtripEfficiencySensor` (the
  restore and the entity lifecycle), `coordinator.battery_state`,
  `restore_battery`, `subscribe_battery`.
- `tests/replay.py` (`replay_rebuilds`, `with_estimated_soc_states`),
  `tests/test_debug_export_fixtures.py`, `tests/test_valley_spans.py`
  (`_Battery`, `bat`, `stepped`), `utils/import_debug_export.py`.

## Delivered Artifacts

<!-- Filled by the Worker AFTER implementation. Be exact — downstream tasks
     depend on this information. -->

## Review

<!-- Filled after the reviewer pass. -->
