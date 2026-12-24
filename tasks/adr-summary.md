# ADR Summary — Effy (architectural ground truth for sub-agents)

Last updated: 2026-12-21 (ADR-030 Amendment 2026-12-21: the two-stage loss fit,
no constant loss for a PV port, its noise offset optimised and published as a
recommendation, charge and discharge efficiency from the pinned loss factors
with the switch on, TASK-0065); 2026-12-20 (ADR-030 decision 6 amended: the
search runs outside the recalculation lock, at most 60 days are scored, the
levels are learned in the unit of the sensor, TASK-0063 review); 2026-12-19
(ADR-030 decision 6 amended again: the scoring slots of the offset percentile
are an option, TASK-0063); 2026-12-18 (ADR-030 decision 6 amended: scoring and
search of the offset percentile, TASK-0063); 2026-12-06 (ADR-023 summary
corrected to the band machine; Draft decision 15, the calculated battery
capacity, TASK-0051); 2026-11-14 (TASK-0050, the household consumption energy
sensors, TASK-0049, the household consumption power sensor, and TASK-0048, the
household meter inputs, delivered; TASK-0046, the PV share, delivered; CAP-14
delivered: the additional sensors, ADR-028; CAP-12 delivered: the EPS/UPS port,
ADR-026; TASK-0025: the battery feed; TASK-0024: the valley and span machine;
TASK-0023: SoC, capacity and hysteresis options; ADR-023 accepted 2026-10-27;
the ADR-019 amendment is in force: four counter pickers, no update listener;
`effy_exports.py` added). Keep this concise; ADRs in `adr/` are authoritative.

## Tech stack

- Home Assistant custom integration (`custom_components/effy`, HACS), Python,
  async.
- Tooling gates (ADR-000): `ruff format`, `ruff check`, `mypy --strict`,
  `pytest` — all must pass.
- `from __future__ import annotations`, built-in generics, `X | None`, full
  signatures everywhere.

## Architecture

- Layering, dependencies point upward only (ADR-000 §3): `calculation.py` (pure,
  no HA imports, no I/O) → `sensor_utils.py` → `coordinator.py` →
  `sensor.py`/`button.py`/`history.py` → `__init__.py`.
- Loss model: absolute waterfall over active inputs, loss capped at 0 (ADR-001,
  005); W and Wh unified via `to_power_equivalent` (ADR-002, 008).
- History path writes `effy_*` statistics directly via recorder
  `async_import_statistics` (mean+state, no sum; overwrite semantics) (ADR-003,
  004).
- Energy-family sensors (TOTAL_INCREASING / TOTAL-as-Wh,kWh) are sourced from
  **raw state history** via `trapezoidal_slot_contributions` (ADR-012): jump
  spread evenly over the time it took, cap `TRAPEZOID_MAX_MINUTES`=120
  (ADR-014), offline gaps uncapped, explicit 0 for idle stretches (ADR-013),
  conservation of energy guaranteed.
- Per energy sensor: `effy_*` (effective, inputs only), `effy_*_power` (derived,
  all), power-family inputs: `effy_*_smoothed` (gap interpolation ≤2 slots)
  (ADR-012/013).
- Live accumulation path is **disabled** (`disabled/`); Input sensors are
  configured by role, PV and BMS inputs (ADR-019); the waterfall sees one mixed
  pool, and an old single-list entry is migrated silently into the PV list.
  `EffyCoordinator` runs a recorder-synchronized slot job (the recorder's
  5-minute statistics event, a probe until the last completed slot is readable,
  a 6-min wall-clock watchdog; HA minimum 2026.3) calling
  `async_recalculate_recent` (ADR-010/011/012). One lock serializes it with the
  history recalculation (ADR-011 Amendment 2026-10-16).
- Standby power (ADR-018): `sensor.effy_standby_power`, only with a BMS input,
  recorded (ADR-020). A pure machine in `calculation.py` reads *drain intervals*
  (two consecutive one-step peaks of one BMS input, everything else quiet from
  the slot before the first to the slot after the last peak, confirmed 125 min
  later) into a 5 % running average; the loss model is untouched. The slot job
  feeds it last, under the lock, from the statistics Effy wrote; restart =
  restore plus a replay of 24 h inside the first job.
- Slot-timer path writes **short-term only**; hourly long-term only from full
  recalc (ADR-011 D2). Full recalc = button/service (`max_history_days`, default
  28).
- **Slot-timer rewrite range (ADR-014 amended 2026-10-05):** last
  `RECENT_RECALC_WINDOW`=20 min, extended back (global across sensors/series,
  max 1 day) to the window start of any real jump **or offline recovery (any
  delta, ADR-014 Amendment 2026-10-06)** that arrived inside the trigger window
  (default that window; reaches back to the last *completed* cycle, one-off
  catch-up of 1 day on the first cycle after start-up — ADR-014 Amendment
  2026-10-06). No statistic is written for the still-open slot, in the slot job
  or the full recalc (ADR-016 Amendment 2026-10-16): the recorder inserts that
  row, Effy updates it after the recorder-synchronized trigger. The first job
  after a restart waits for the recorder, and the slot job rewrites an hour's
  long-term row when it completes the hour's last slot (ADR-011 Amendment
  2026-10-16). Invariant: after each cycle, written closed slots == full recalc
  at the same time.
- Offline-anchor lookback is staged 30 min → 1 day → full history, with
  in-memory last-valid cache (ADR-014/015).
- Effy publishes its configuration for sibling projects (Shady, Chargy) as
  attributes of `sensor.effy_recalculated_from` — `schema_version`,
  `max_history_days`, `sensors` (a list of dicts: entity, series, source,
  direction, role, aggregations) — **ADR-021, accepted 2026-10-18**. The
  sensor's update is the *last* step of every recalculation (ADR-012 Amendment
  2026-10-18), it sets `force_update`, and every Effy sensor restores its state
  after a reboot, and this sensor also its attributes, marked by
  `restored_as_of` (kept across a second reboot) / `restored_at` until the next
  recalculation. All attributes are recorded.
- The published contract (ADR-021) is also **one standalone file**,
  `custom_components/effy/effy_exports.py` (ADR-021 and ADR-000 Amendments
  2026-10-23): standard library only, no import from Effy, symbols only, every
  symbol prefixed `EFFY_` (types `Effy`). Downstream projects copy it verbatim;
  Effy imports the same file (`catalog.py`, `sensor.py`), and a test pins every
  value and fails if a contract literal is spelled out in another module. A
  breaking change raises `EFFY_PUBLISHED_SCHEMA_VERSION` in the same commit.
- Dashboard refresh: `notify_updated` pushes last-written slot value as live
  state (ADR-013 D3, ADR-016) — that is the last completed slot's value.

## Non-functional requirements

- Bounded recorder cost per 5-min cycle (no unbounded queries; HA bootstrap must
  not time out — ADR-014).
- Statistics must be correct for graph/energy-dashboard cards; live state is
  best-effort (ADR-011 D4, ADR-016).
- No recorder exclusion is required: `sensor.effy_*` is recorded, and Effy only
  updates rows the recorder inserted (ADR-020 Accepted, supersedes ADR-017; the
  README says an old exclusion may be removed). Effy writes no row of a slot
  that ended less than 30 s ago or of an hour whose last slot did not
  (`sensor_utils.settled_before`): a plain insert of the recorder's compile or
  roll-up that meets such a row fails and drops that 5-minute period for every
  entity. The history button leaves those rows, normally the open hour, to the
  slot job; a watchdog job works as of 30 s earlier (ADR-020 Amendment
  2026-10-30, draft).
- ADR-025 (Accepted 2026-10-31): a `Storage` protocol (`storage.py`) for what
  Effy reads from the recorder; `RecorderStorage` is the only HA-facing
  implementation, and a pure `Cache` implements the same protocol over an
  injected inner storage (raw states as events with a base state, 5-minute
  statistics rows, anchors; Effy's own stored rows observed, never reused).
  `history.py` takes a `Storage` and cannot go around the cache. Fetches exactly
  what is asked; `clear()`, `snapshot()`, `from_snapshot()` (a replay is a cache
  over a storage that raises); the history button reads fresh. Justified by
  replay (TASK-0037), not speed. Amendment 2026-11-03 (TASK-0037): the debug
  export, a plain JSON file (indented, its two bulk sections compact;
  `debug_export.py`, format version 1) written after the button's history run
  when the option `debug_export` is on; replayed by `tests/replay.py`.
- The history button rebuilds the standby, efficiency and battery machines
  (standby first), each from a fresh state over
  `min(max_history_days, keep_days)`; each machine keeps `first_slot` and its
  sensor shows `first_processed_slot` (ADR-018 and ADR-023 Amendments
  2026-11-01, human). None of the three has statistics that Effy writes: the
  rebuild does not rewrite their past.
- `calculation.py` tested with zero mocking, loaded through the test harness
  (ADR-000 §6).

## Explicit exclusions ("we deliberately do NOT …")

- No neighbour-percentage smoothing (`smooth_zero_noise`, ADR-009 superseded).
- No `sum` statistics / no `has_sum` (ADR-003).
- No per-entity rewrite ranges in the slot-timer path (would corrupt waterfall
  rows — ADR-014 amendment).
- No hourly long-term write from the slot-timer path (ADR-011 D2).
- No backdating of live states into closed slots (no public API; ADR-011 D4).
- No code in Shady or Chargy from this repo, and no `unit` key and no `sum`
  aggregation in the published `sensors` list (ADR-021).
- No setup check or repair issue about the recorder (ADR-017 retired, ADR-020).

## Recent ADRs

- **ADR-030 (Accepted 2026-12-14; amended 2026-12-17, 2026-12-18, 2026-12-19,
  2026-12-20 and 2026-12-21; CAP-16, TASK-0052 to TASK-0065), PV noise:**

  - *Noise levels* (PV inputs only): per input, learned over the history days
    from the silent slots in which the string is awake (heating bursts
    excluded), from the recorder's `max` and `mean`: the **noise level gate** is
    the modal 1 W bin of the per-slot maxima, the **noise level offset** the
    `d`-th percentile of the per-slot means (`d` an option, default 20). No
    minimum number of readings. Stored per config entry. Refitted daily while
    the switch is off and the window is not full, frozen once the switch is on,
    relearned by Re-calculate History.
  - *Rule:* a reading at or below the gate is 0, above it `reading − offset`,
    never below 0: the **noise-deducted value**. An input without levels has its
    **source reading** as noise-deducted value.
  - *Noise-deducted series:* `sensor.effy_<name>_noise_deducted`, live, whatever
    the switch says; it serves a surplus calculation and changes nothing else.
  - *Switch* "Deduct the PV noise", **off by default**: off, every existing
    value is as before CAP-16; on, the waterfall, the Loss, the PV share, the
    effective PV series and sum, the PV delta integrals, the pure-slot test
    (ADR-023 decision 4) and the standby activity test (ADR-018) apply the rule
    internally. Saving it starts no recalculation; stored slots follow only when
    Re-calculate History is pressed, which books one negative step in the PV
    delta integrals. ADR-018 decision 7, ADR-019 decision 2 and ADR-023 decision
    12 hold "with the switch off".
  - *Loss fit* (decision 5, diagnostic only, never applied): per input (every PV
    string, grid import, discharge) a loss factor `a ≤ 1` and a constant loss
    `c ≥ 0`, per output (charge, export) `a` and `c`, the standby as a virtual
    output: `Σ(aᵢxᵢ − cᵢ) = Σ(y_o/a_o + c_o) + standby`, a bounded least squares
    on accumulated normal equations (numpy), intervals from a bootstrap over
    days seeded from the date. Published on `sensor.effy_loss_fit` (state: the
    number of elements with a fit). **Amendment 2026-12-21 (TASK-0065):** two
    stages. Stage 1 fits the non-PV ports (grid import, discharge, charge,
    export) on the slots in which no PV input is above 0 W after the noise
    cut-off (same rule with the switch off) and pins them; stage 2 fits the PV
    ports on the slots with a PV contribution with the pins as known constants.
    A PV port has `a` and **no `c`**; its noise offset is optimised in stage 2
    (between 0 and its gate, on the accumulated sums) and published as
    `noise_offset_fitted`, a recommendation next to the learned offset, never
    applied (the levels stay frozen with the switch on). An element without a
    stage 1 fit is fitted in stage 2; no stage 1 slot gives the joint fit.
    Intervals per stage (stage 2 conditional on the pins), every element has a
    `stage`; the stored state is version 2 and the joint state is replayed. With
    the **switch on** the charge efficiency is `a(grid import) × a(charge)` and
    the discharge efficiency `a(discharge) × a(grid export)` of stage 1 (no `c`,
    no standby; measured value where stage 1 lacks a factor), roundtrip follows,
    battery efficiency stays measured; the sensors say their `basis`.
  - *Offset percentile scoring* (decision 6): the offset percentile `d` is a
    site parameter that Effy **reports** on, never applies. Each day it scores
    candidates walk-forward: the score is the sum of squares (W²) of the
    residual of the **bounded** loss fit on the day, levels and fit from the
    days before (first scored day has 7 days before it; no fade); the
    unconstrained fit is no part of the score. The slots are an option
    `noise_offset_score` (Amendment 2026-12-19): `pv_slots` (default: slots with
    a PV reading and no grid import or discharge) or `all_slots` (grid import
    and discharge are fit inputs too, every slot with a PV reading or a BMS
    input is fitted and scored); the attribute names it `score_slots`.
    Candidates are **searched**: `d` = 0, 50, 100, then whole percentiles by the
    option `noise_offset_search`, *wider gap* (default: halve the wider gap
    beside the best candidate, stop when both gaps are 1 wide) or *two best*
    (halve between the two best, stop when the middle is scored). The `d` in use
    is scored too. Every scored candidate is the attribute `noise_offset_search`
    of `sensor.effy_loss_fit` as (percentile, score) pairs for an x/y diagram,
    with the best and the `d` in use. Pure scoring and search live in
    `calculation.py`. Amendment 2026-12-20: the slots are read under the
    recalculation lock and the search runs after it is released; at most the 60
    most recent days are scored (levels and fit still use all days before a
    scored day; an incremental fit cannot give the same figures); the levels are
    learned and deducted in the unit of the sensor, like the live path, and
    taken to W for the fit only.
  - *Terms* (glossary): noise level gate, noise level offset, silent slot, loss
    factor, constant loss, virtual output, noise-deducted series, noise-deducted
    value, source reading.

- **ADR-029 (Accepted 2026-11-13, CAP-15, TASK-0048 to TASK-0050, TASK-0045f;
  the household meter inputs are delivered with TASK-0048, the consumption power
  sensor with TASK-0049 and the consumption energy sensors with TASK-0050, the
  contract and the publication of every sensor with TASK-0045f):** household
  consumption = household import − household export + the system's grid export +
  the EPS output − the system's grid import, in W per slot, from the series
  before the loss, clamped at 0, the EPS input not subtracted; two pickers (a
  signed power import sensor alone splits into export); power sensor and, by
  ADR-027's mechanism generalised, today and total energy sensors. The published
  contract is reworked before anyone reads it: the `sensors` attribute is a list
  of groups keyed by `series`, `quantity`, `scope`, `span`, `role`, `direction`,
  `function` and `aggregations`, each with a list of entity IDs (a separate
  attribute `sources`, keyed by source sensor, lists the dependent Effy
  sensors); `function` on every group, `pv` for the PV sum and PV energy
  sensors; series renamed, `schema_version` 2. **Delivered (TASK-0045f,
  amendment 2026-11-15):** the contract is built: `effy_exports.py` has the
  typed groups (`EffyPublishedGroup`), `quantity`, `scope`, `span`, `sources`,
  and the fixed entity IDs of every Effy sensor that has one as symbols (the PV
  sum, the PV share, the combined PV energy, the standby power, the efficiencies
  and the household consumption); `catalog.py` describes each sensor with an
  `EffyDescriptor`; every Effy sensor registers it. **Delivered (TASK-0048,
  amendment 2026-11-14):** the optional pickers `household_import_sensor` and
  `household_export_sensor` (any `sensor`; W, kW, Wh or kWh; an export needs an
  import; a sensor has one role, also against the additional list); each gets a
  derived power or smoothed series by the code of an input and is in no formula,
  slot union or effective row; unique ID marker `household-`; the entities are
  published with role `household` (TASK-0045f); both are in the formula
  signature; `inputs.household_import_is_signed` says when TASK-0049 splits the
  import series; `inputs.series_only_ids` is the additional plus the household
  sensors. **Delivered (TASK-0049, amendment 2026-11-14):**
  `sensor.effy_household_consumption_now` (W, `measurement`, exists while a
  household import is set): per slot where the household import has a value
  `max(0, hi − he + sys_export + eps_out − sys_import)` from the series before
  the loss (`calculation.household_consumption`; the terms are the grid export
  counter, the EPS output half and the grid import counter, nothing else); a
  missing household import is a gap, any other missing term is 0; written like
  the PV sum, in no loss, effective or share calculation; published
  (TASK-0045f). **Delivered (TASK-0050, amendment 2026-11-14):**
  `sensor.effy_household_consumption_today` and `..._total` (kWh, energy,
  `total`; exist while a household import is set): the delta mechanism of
  ADR-027 generalised (CAP-13 unchanged) to a series with no inputs under it;
  booked from the delta of the consumption power rows, history derived once from
  the stored rows, derived again (Q27 = A) when the household import or export,
  grid import or export counter or EPS sensor changed; midnight reset while a PV
  input or a household import exists; published (TASK-0045f).

- **PV share (ADR-027 amendments 2026-11-09 and 2026-11-13, ADR-024 amendment
  2026-11-13, TASK-0046):** the series `sensor.effy_pv_share_now`, per slot
  `100 x (effective PV + EPS input) / all effective inputs` in `%`, 0 when
  nothing fed an output, slot-local. Its hourly row is energy-weighted
  (`weights` travel with the series; one derivation in `_hourly_rows`). A
  history run reads no hourly row and rewrites the share's hour when its own
  rows or those of its source series changed (not for an all-equal hour); the
  slot job's hour rewrite recomputes the share over the whole hour
  (`entry_options`). Published (TASK-0045f).

- **ADR-028 (Accepted 2026-11-12, delivered with TASK-0047, CAP-14):** an
  optional list of **additional sensors** (any `sensor` entity in W, kW, Wh or
  kWh; one that has a role or is listed twice is refused). Each gets the series
  an input gets before the loss is distributed (`sensor.effy_<slug>_power` for
  an energy-family sensor, `sensor.effy_<slug>_smoothed` for a power-family one)
  by the same code, and no effective series; it is in no loss, share, PV sum,
  standby, efficiency or battery calculation. Its rows are not in the slot union
  of the waterfall, so the effective rows are identical with and without the
  list. The list is part of the formula signature (adding or removing one starts
  the full recalculation); the entity's unique ID carries `additional-` so that
  removing a sensor removes exactly its entity, never an input's. Published with
  `role` `other`, `direction` and `function` `unknown` (ADR-021 amendment).

- **ADR-027 (Accepted 2026-11-07, decision 9 decided 2026-11-09: Q27 = A;
  implemented, CAP-13, TASK-0045a to TASK-0045g and TASK-0046, Gate 2 approved
  2026-11-09):** the PV combined series (the effective values of all PV inputs
  added up per slot, written like any effective series, sensor "Effective PV Sum
  now") and the PV delta integrals (`total` energy sensors per PV input and
  combined, today and total; Home Assistant compiles their statistics from live
  states). Each run computes the PV delta from the stored values
  (`_unchanged_slots` returns them) and books it after the write succeeded, at
  write time; a period's delta is the `change` of the statistic, one slot late
  against the physical slot, and a correction of earlier days lands in today
  (which can go below 0). Effy writes `has_sum` rows once, the delta derivation,
  after a full history recalculation. A formula signature in the entry's data
  (nine keys: the PV inputs, the four counters, the EPS sensor, the additional
  sensors, the household import and export) triggers that recalculation at setup
  (every existing entry once after the upgrade); an option outside it starts
  nothing. Published in the typed contract of ADR-029 (TASK-0045f): the PV sum
  `effective`/`power`/`combined`/`slot`, the energy sensors `effective`/`energy`
  with scope `source` (today) and `combined` (today, total), role `pv`,
  direction `input`, function `pv`. Decision 9 (Q27 = A): when the PV inputs
  change, the combined integrals are derived again as the addition of the
  configured inputs. **Known limit (TASK-0045e, accepted for CAP-13 at
  TASK-0045g, open for the human):** that rewrite adds the per-input *changes*,
  so the first row of the history only fixes the start and the oldest slot's
  energy is missing from the combined statistics and the combined total
  afterwards. Acceptance: `tests/test_pv_delta_capability.py` (TASK-0045g) runs
  the real setup, coordinator, history and sensors on one hand-calculated
  scenario. Amendment 2026-11-10 (human): the combined integrals' entity IDs
  read `deltasum` (`sensor.effy_pv_deltasum_integral_today` / `_total`), the
  per-input ones stay `sensor.effy_<slug>_delta_integral_today`, so no slug can
  collide; the unique IDs follow (`<entry_id>_pv_deltasum_integral_…`, a Lead
  Agent consequence awaiting confirmation); names and published `series` values
  are unchanged.

- **ADR-026 (Accepted, 2026-11-06):** the EPS/UPS port as one optional signed
  power sensor (`eps_sensor`, domain sensor, device class power, state class
  `measurement`, W or kW). Per slot its `mean` is split: positive = EPS output
  (joins the outputs), negative = EPS input (joins the inputs and the waterfall
  pool, equal loss share, ADR-001 unchanged);
  `total_loss = max(0, Σ inputs + eps_in − Σ outputs − eps_out)`. Decided by the
  human 2026-11-06: one signed power sensor; an active EPS sensor makes a slot
  impure (efficiency formulas and the standby machine unchanged, no EPS energy
  subtracted); the EPS input takes a loss share. ◇ Mine, confirmed at Gate 2:
  the EPS sensor satisfies neither the input nor the output minimum; its
  effective series (input half) always exists; published with role `eps` and
  function `eps` (direction `both` for the signed smoothed series), additive,
  schema version stays 1. Smoothing, decided by the human at Gate 1 (option A):
  the signed series is interpolated (gaps ≤ 2 slots) before the split and
  published as `sensor.effy_<slug>_smoothed` (direction `both`, signed), next to
  the effective series of the input half; it is also the source of the EPS
  activity for standby and efficiency (`mean != 0`). Amendments on ADR-013,
  ADR-019, ADR-021, ADR-023 are in force. Implemented by CAP-12, TASK-0039 to
  TASK-0044 (acceptance test `tests/test_eps_capability.py`; README formula and
  ADR table updated).

- **ADR-023 (Accepted, 2026-10-27; revised 2026-12-06; decision 15 accepted
  2026-12-07):** four efficiency sensors (charge, battery, discharge, roundtrip)
  from the BMS counters configured by function (four single pickers:
  `grid_import_sensor`, `discharge_sensor`, `charge_sensor`,
  `grid_export_sensor`; the old lists are ignored, no migration; an entry
  without a charge or grid export counter refuses to set up; the entry is
  reloaded by `OptionsFlowWithReload`, Effy has no update listener). Optional
  `soc_sensor` (state class `measurement`) and `min_soc_sensor` /
  `max_soc_sensor` (the BMS's limits). There is **no capacity entity, no valley
  hysteresis and no span method** any more. Charge and discharge efficiency:
  pure runs of charge or discharge slots less standby energy. Battery
  efficiency: **episodes per band** of the SoC (20 bands of 5 points, keyed
  `"0-5"` to `"95-100"`), from the raw states of the SoC sensor and the charge
  and discharge counters (`BatteryState`, `battery_step`, `BandRun`,
  `BandEstimate`); the global value combines the bands that lie wholly inside
  the BMS's minimum and maximum SoC (`band_efficiency`). Decayed sums at 5 % per
  kWh; an estimate above 100 % is published as it is. The machines are fed from
  the recorder (`history.async_update_battery`), restored, caught up (3 days)
  and rebuilt after a history recalculation (`battery_keep_estimate`).
  **Decision 15 (accepted 2026-12-07):**
  `sensor.effy_battery_capacity_calculated`, the capacity the **crossings** of
  the bands imply (the SoC going once through a whole band, bar to bar): per
  band a two-unknown fit (rated capacity `C` per 100 points, loss `k` per kWh
  moved) on decayed normal equations (decay by kWh moved), a band needs 2 rises
  and 2 falls; the sensor is the mean of the bands' capacities in the BMS's
  range **weighted by each band's counted kWh moved**, unavailable without one;
  attributes per band and the two bounds `capacity_from_discharge` and
  `capacity_from_charge`; published like the battery efficiency with the new
  values `capacity` (series, quantity, function; no schema bump); it influences
  no other calculation; a crossing counts only if it is **pure** (a rise with at
  most one resolution step of discharge, a fall with at most one of charge; the
  resolution is the efficiency machine's, 0 until it is known, kept through a
  history recalculation where the replay learns none); a stack change adjusts
  the estimate: the optional `installed_capacity_sensor` (the BMS's installed
  capacity, ratios only) changes, the open crossings are cancelled and the band
  sums rescaled by the new over the old (`C` scales, `k` does not), also in a
  history replay.

- **ADR-024 (Accepted, 2026-10-25):** the write phase is 98 % of a history
  recalculation (104 s of 107 s at 28 days on the Pi, about 1 ms per short-term
  row: Home Assistant's import does one `SELECT` and one `UPDATE`/`INSERT` per
  row). Chosen by the human 2026-10-25: write only rows that differ, in the
  history recalculation and the slot job; `recalculated_from` is the earliest
  change (ADR-012 Amendment 2026-10-25); live states still for every computed
  entity. Amendment 2026-10-26: Home Assistant drops `state`/`sum` for a series
  without `has_sum`, so only `mean`, `min`, `max`, `last_reset` are compared; a
  history run does not read hourly rows, an hour is rewritten only if one of its
  5-minute rows is written; the slot job's hour rewrite is unchanged.

- **ADR-022 (Draft, 2026-10-19):** a history recalculation takes about 5 minutes
  on a Raspberry Pi 5 and the code has no phase timing. Proposed: log the wall
  time of the fetch, compute and write phases first (TASK-0010, done 2026-10-19,
  with a separate parse probe; TASK-0010 patch 1, 2026-10-25, adds a detail
  block with the sub-processes after the first Pi run took 228 s and carried no
  record; measured 2026-10-25: compute 0.4 %, so the numpy and executor tasks
  are not released); only if compute dominates (gate G-perf, thresholds Q1) add
  an array-native compute path with numpy in a new pure module
  `calculation_grid.py` next to `calculation.py` (TASK-0011 to TASK-0013),
  tested against the pure-Python functions as oracle with an explicit tolerance
  (`abs=1e-9`, slot keys exact); optionally run the compute phase in an executor
  job (TASK-0014). Today: no runtime dependency beyond Home Assistant, the
  compute phase runs on the event loop, and the TASK-0004 harness compares with
  `pytest.approx` defaults.
