# Task: CAP-16 acceptance and documentation

- **Status:** done (reviewed PASS 2026-12-19)
- **Capability:** CAP-16
- **Related ADRs:** \[ADR-030 (all; Consequences), ADR-018 decision 7, ADR-019
  decision 2, ADR-023 decisions 4 and 12\]
- **Dependencies:** \[TASK-0056-past-noise-deducted-series,
  TASK-0058-switch-on-purity-and-standby-activity,
  TASK-0059-recalculate-history-with-switch-on,
  TASK-0063-walk-forward-offset-scoring\]. Shares `README.md` and the ADR texts.
- **Gate:** ADR-030 accepted by the human on 2026-12-14. Gate 1 and Gate 2
  approved by the human on 2026-12-15 after review. Started and delivered
  2026-12-19.

## Goal

CAP-16 is demonstrated end to end and documented, and the ADRs whose "nothing
changes" statements now hold only for the default say so.

## Acceptance Criteria

- Given a fresh install with a PV input, then the discovery runs once, the
  levels exist, the noise-deducted series has a history, `sensor.effy_loss_fit`
  shows the fit, and with the switch off no existing value differs from the
  version before CAP-16.
- Given the switch turned on and Re-calculate History pressed, then the
  effective PV, Loss and PV share follow the noise-deducted values, the PV delta
  integrals take one negative step, and the standby, efficiency and battery
  machines use the same rule.
- Given ADR-018 decision 7, ADR-019 decision 2 and ADR-023 decision 12, then
  each says "with the switch off" where it states that the loss model and the
  existing series stay unchanged; ADR-023 decision 4 carries the switch-on rule.
- Given the README, then the formula, the options, the sensors and the button
  are described as they now behave; the glossary terms of ADR-030 are used as
  defined; the ADR index and `tasks/adr-summary.md` list ADR-030.
- Given the whole suite, then it passes; the open question about ADR-001's equal
  absolute allocation is not part of this task and stays raised separately.

## Definition of Done

- Tests green (acceptance test) · `ruff format` clean · `mypy` and `ruff check`
  show no new finding
- README, translations, ADR texts and `tasks/INDEX.md` updated; the capability
  marked delivered
- `tasks/DEPENDENCIES.md` lists numpy once, with the task that added it

## Consumed Interfaces

<!-- Filled by the Lead Agent from the Delivered Artifacts of the dependency tasks. -->

From TASK-0063-walk-forward-offset-scoring (done 2026-12-19; ADR-030 decision 6
as amended 2026-12-18 and 2026-12-19; review follow-up 2026-12-20):

- `sensor.effy_loss_fit` attribute `noise_offset_search` =
  `{algorithm, score_slots, scored_on, in_use, best, days, slots, candidates: [[percentile, score], ...]}`
  (→ `calculation.noise_offset_published`,
  `coordinator._async_update_offset_scores` and
  `coordinator._async_score_offset_candidates`)
- Option `noise_offset_search` (`wider_gap` default, `two_best`) →
  `const.CONF_NOISE_OFFSET_SEARCH`, `inputs.noise_offset_search`, translations
  `en.json` / `de.json`
- Option `noise_offset_score` (`pv_slots` default, `all_slots`) →
  `const.CONF_NOISE_OFFSET_SCORE`, `inputs.noise_offset_score`, translations;
  the attribute `noise_offset_search` also holds `score_slots`
- Pure scoring and search: `calculation.offset_scorer`,
  `calculation.offset_search`, `OffsetScoreSlot` (`bms_inputs`, `pv_scale`;
  `bms_flow` is a property); reader `history.async_read_offset_scoring_slots`
- The README section "Which offset percentile fits your site?" and the option
  row "Offset percentile search" already exist; the acceptance test and the ADR
  index of this task must list them and must not duplicate them

## Delivered Artifacts

- `tests/test_pv_noise_capability.py` → the CAP-16 acceptance:
  `TestTheSwitchOff` (with the switch absent and no levels, versus off with
  levels, every stored row of the curated fixture's 28 days is identical:
  191,224 rows), `TestTheSwitchOn` (exactly the PV strings, the PV sum, the PV
  share and the two BMS inputs' effective energies move; every smoothed and
  derived power, the outputs, EPS and the household do not; the loss halves and
  the PV share falls to about a tenth), `TestTheAdrs`, `TestTheDocuments`
  (README, glossary, ADR table, summary, DEPENDENCIES, translations); its
  docstring maps every acceptance criterion to the module that shows it
- `adr/018-standby-power-sensor.md` decision 7,
  `adr/019-input-sensors-split-by-role.md` decision 2,
  `adr/023-battery-system-efficiency-sensors.md` decision 12 → "with the PV
  noise switch of ADR-030 off (the default)"; ADR-023 decision 4 carries the
  switch-on rule; each has a dated amendment naming ADR-030
- `README.md` → the ADR table lists ADR-030; the options, sensors and button of
  CAP-16 were documented by the tasks that delivered them (checked by the tests)
- `GLOSSARY.md` → loss factor, constant loss, virtual output, noise-deducted
  value, source reading (the other ADR-030 terms were there)
- `tasks/adr-summary.md` → the full ADR-030 entry; `tasks/adr-capability.md` →
  CAP-16 delivered
- Tests found by the branch coverage check below:
  `tests/test_coordinator_cap16_branches.py` and additions to
  `tests/test_noise_deducted_sensor.py`, `tests/test_efficiency_sensor.py`,
  `tests/test_loss_feed.py`, `tests/test_loss_fit.py`,
  `tests/test_pv_noise_deducted_series.py`, `tests/test_offset_scoring*.py`
- External dependencies added: none (`numpy` is TASK-0060's, listed once)

## Branch coverage of everything the branch changes against `helper_sensors`

Measured with the project's branch coverage over the whole suite (merge-base
`5db4514`, 2,729 changed production lines in 12 files, working tree included).
Before this task's check: 27 uncovered lines and 25 partially covered branches,
in code of TASK-0052 to TASK-0064. Found and covered: the
`asyncio.CancelledError` re-raise in seven coordinator handlers; a forced
history push that stays pending after an ordinary one; publishing before the
first fit; unsubscribing twice; the live noise-deducted value that is not
written again when it did not change; a PV input in kW and rows without a mean
in the PV series of the loss feed; an empty history window of the push; an
unconfirmed interval that holds back every slot; every rejection of a malformed
saved loss state; the solver's singular case and both iteration caps; the
`EffyLossFitSensor` entity id and device info. Two pieces of dead code were
removed rather than tested (the iteration cap of the search, which cannot be
reached, and a window guard of the scoring reader that could not change a
result). After: **0 uncovered lines, 1 partial branch**: `calculation.py` in
`loss_intervals`, the `None` check of `percentile()` on a list that is non-empty
by construction.
