# Task: Walk-forward scoring of the offset percentile candidates

- **Status:** done (reviewed PASS 2026-12-19; reopened once for the scoring
  slots option, the first review 2026-12-18; review follow-up 2026-12-20, see
  the end)
- **Capability:** CAP-16
- **Related ADRs:** [ADR-030 (decision 6 and its Amendment 2026-12-18)]
- **Dependencies:** [TASK-0062-loss-fit-diagnostic-sensor]. Shares
  `calculation.py`, `history.py`, `coordinator.py`, `sensor.py`,
  `config_flow.py`, `inputs.py`, `const.py` and the translations.
- **Gate:** ADR-030 accepted by the human on 2026-12-14. Gate 1 and Gate 2
  approved by the human on 2026-12-15 after review. Scope changed by the human
  on 2026-12-18 (the score, a searched instead of a gridded candidate set, two
  search algorithms behind an option, every candidate on the sensor); recorded
  as an amendment of ADR-030 decision 6. Kept as one task at the human's
  instruction.

## Goal

Effy tells the human which offset percentile fits their site, without changing
it. Each day it scores candidates for `d` walk-forward, found by a search, and
**reports** the best and every scored candidate; the `d` in use stays the
setting.

## Acceptance Criteria

- Given a day and a candidate `d`, then the levels (gate: modal bin of the
  maxima, offset: percentile `d` of the means) and the bounded fit of TASK-0060
  come from the days before, from slots with no BMS input flow, and the residual
  is measured on that day, in the slots with a PV reading and no BMS input flow,
  noise-only slots included, so that a level that is too low pays for the noise
  it lets through. The score is the sum of squares (W²) over the scored days.
- Given fewer than seven days before the first day, then that day is not scored;
  without a scored day there is no score.
- Given the unconstrained fit of TASK-0060, then it is no part of the score
  (Amendment 2026-12-18 drops that sentence of decision 6).
- Given the search, then it scores `d` of 0, 50 and 100 first and whole
  percentiles after, by the algorithm of the option `noise_offset_search`:
  *wider gap* (default: halve the wider gap beside the best candidate, the upper
  gap on a tie, the middle rounded down; stop when both gaps are 1 wide) or *two
  best* (halve between the two best, stop when the middle is already scored).
  The `d` in use is scored as well when the search has not scored it and never
  changes the search.
- Given the option `noise_offset_score` (Amendment 2026-12-19), then the score
  is fitted and measured on `pv_slots` (default, variant B: the slots above) or
  on `all_slots` (variant A: the grid import and the discharge are inputs of the
  fit as well, every slot with a PV reading or a BMS input is fitted and
  scored). On the curated fixture A reproduces the ordering (p10 to p30 lowest,
  p95 highest) with a spread of about 1.7 %, B with about 22 %.
- Given the option flow, then the algorithm is a choice of the options form
  (`wider_gap` default, `two_best`) and the scoring slots a choice of the same
  form (`pv_slots` default, `all_slots`), in English and German, validated.
- Given the daily run (first job of a local day, after the levels were learned
  again, and at once after the search, the scoring slots or the percentile in
  use is changed), then the scored candidates as pairs of percentile and score
  in the order of the percentile (for an x/y diagram), the best candidate and
  the `d` in use are attributes of `sensor.effy_loss_fit` (TASK-0062).
- Given the best candidate differs from the setting, then nothing changes: no
  level, series or recalculation.
- Given the curated fixture (days 8 to 28), then the scores reproduce the ADR's
  finding that offset percentiles p10 to p30 score lowest and p95 highest, and
  *wider gap* ends in the low teens and *two best* at p25 (a tolerance, not
  exact figures).

## Definition of Done

- Tests green · `ruff format` clean · `mypy` and `ruff check` show no new
  finding
- README documents what the score means, the two algorithms and the option, and
  that it is advice only
- `Delivered Artifacts` block completed and accurate
- No new external dependencies beyond TASK-0060's

## Consumed Interfaces

- `calculation.noise_levels`, `noise_deducted`, `loss_bounded_solve`,
  `_loss_bounds` (same module), `loss_published` / `LossPublished` from
  `custom_components/effy/calculation.py` (→ tasks: TASK-0052, TASK-0060,
  TASK-0062)
- `history.async_read_drain_activity`, `async_update_standby`,
  `async_read_efficiency_energy`, `efficiency_rebuild_window`,
  `async_learn_noise_levels` from `custom_components/effy/history.py` (→ tasks:
  TASK-0054, TASK-0061)
- `EffyCoordinator._async_publish_loss`, `loss_published` property,
  `EffyLossFitSensor` from `coordinator.py` / `sensor.py` (→ task: TASK-0062)
- `inputs.noise_offset_percentile`, `CONF_NOISE_OFFSET_PERCENTILE` (→ task:
  TASK-0053)

## Delivered Artifacts

- `custom_components/effy/calculation.py` → constants `OFFSET_SCORE_MIN_DAYS`
  (7), `OFFSET_SEARCH_SEEDS` (0, 50, 100), `OFFSET_SEARCH_WIDER_GAP`,
  `OFFSET_SEARCH_TWO_BEST`, `OFFSET_SEARCH_ALGORITHMS`, `OFFSET_SEARCH_DEFAULT`,
  `OFFSET_SCORE_PV_SLOTS`, `OFFSET_SCORE_ALL_SLOTS`, `OFFSET_SCORE_VARIANTS`,
  `OFFSET_SCORE_DEFAULT`, `OFFSET_SCORE_MAX_DAYS` (60); dataclasses
  `OffsetScoreSlot(start, silent, bms_inputs, pv_means, pv_maxima, outputs, standby, pv_scale)`
  (`bms_flow` is a property: whether any BMS input flows; `pv_means` and
  `pv_maxima` are in the unit of the sensor, `pv_scale` takes it to W),
  `OffsetScore(d, score, slots, days)`, `OffsetDayScore(day, score, slots)`,
  `OffsetSearch(algorithm, candidates, best)`; class
  `OffsetScorer(slots, min_days, variant, max_days)` (call it with `d` for the
  `OffsetScore | None`; `day_scores(d)` is the score of every scored day,
  `levels(d, day)` the noise levels learned from the days before a day);
  functions `offset_scorer(slots, min_days, variant, max_days) -> OffsetScorer`,
  `offset_search(score, algorithm, also) -> OffsetSearch`,
  `noise_offset_published(slots, algorithm, in_use, date, variant) -> dict` (the
  attribute payload); `percentile_of_sorted`; private `_wider_gap_next`,
  `_two_best_next`
- `custom_components/effy/history.py` →
  `async_read_offset_scoring_slots(hass, entry_options, now, storage, reference) -> list[OffsetScoreSlot]`;
  private `_read_noise_silent_slots` (extracted from `async_learn_noise_levels`,
  which behaves as before)
- `custom_components/effy/const.py` → `CONF_NOISE_OFFSET_SEARCH`,
  `NOISE_OFFSET_SEARCH_WIDER_GAP`, `NOISE_OFFSET_SEARCH_TWO_BEST`,
  `NOISE_OFFSET_SEARCH_CHOICES`, `DEFAULT_NOISE_OFFSET_SEARCH`,
  `CONF_NOISE_OFFSET_SCORE`, `NOISE_OFFSET_SCORE_PV_SLOTS`,
  `NOISE_OFFSET_SCORE_ALL_SLOTS`, `NOISE_OFFSET_SCORE_CHOICES`,
  `DEFAULT_NOISE_OFFSET_SCORE`
- `custom_components/effy/inputs.py` → `noise_offset_search(options) -> str`,
  `noise_offset_score(options) -> str`
- `custom_components/effy/config_flow.py` → option fields `noise_offset_search`
  (select dropdown, translated, default `wider_gap`) and `noise_offset_score`
  (default `pv_slots`), validated in `_validate_noise_option` (errors
  `noise_offset_search_unknown`, `noise_offset_score_unknown`)
- `custom_components/effy/translations/en.json`, `de.json` → label, error and
  `selector.noise_offset_search.options` and
  `selector.noise_offset_score.options`
- `custom_components/effy/coordinator.py` →
  `EffyCoordinator._async_update_offset_scores` (called after
  `_async_update_loss` in the slot job, with the lock held: it only reads the
  slots), `_async_score_offset_candidates` (the search in an executor, after the
  lock was released; a result that a later search overtook is dropped),
  `_with_offset_search`; attributes `_offset_search`, `_offset_scored_on`,
  `_offset_scored_for` (algorithm, percentile, variant), `_offset_scores_due`,
  `_offset_pending`, `_offset_score_seq`; `async_learn_noise_levels` sets the
  scoring due
- `sensor.effy_loss_fit` attribute `noise_offset_search` =
  `{algorithm, score_slots, scored_on, in_use, best, days, slots, candidates: [[percentile, score], ...]}`;
  the sensor class itself is unchanged
- Tests: `tests/test_offset_scoring.py`, `tests/test_offset_scoring_feed.py`,
  `tests/test_coordinator_offset_scores.py`, additions to
  `tests/test_config_flow.py`, `tests/test_inputs.py`,
  `tests/test_coordinator_slot.py` (fake reader)
- External dependencies added: none (see `tasks/DEPENDENCIES.md`; `numpy` is
  TASK-0060's)

## Stage 1 findings and decisions

- On the curated fixture (maxima synthesised as the live ceilings 17 / 16 / 10 /
  10 W, scored days 8 to 28 with a PV reading and no BMS flow: 14 days, 469
  slots): p0 53.8 k, p10 46.2 k, p20 46.3 k, p30 47.6 k, p50 49.4 k, p90 51.2 k,
  p95 56.3 k, p100 233.2 k (W²). *Wider gap* ends at p15 (45.9 k) after 13
  candidates, *two best* at p25 (47.2 k) after 8.
- Slots with BMS input flow are left out of the fit as well as of the score
  (Amendment 2026-12-18); an energy-family PV input is not scored; a day without
  a scorable slot counts for nothing.
- The `d` in use is scored as well and takes part in `best` (a setting that
  beats the search's own result is reported as best).
- Not retried the same day after a failure; a changed option or percentile makes
  the scoring due at once because the options flow has no update listener.
- Variant A on the fixture (22 days, 5,018 slots): p10 5,233.5 k, p20 5,258.8 k,
  p50 5,296.3 k, p95 5,324.0 k; *wider gap* ends at p7, *two best* at p12.
  Variant B stays the default: its spread is 22 % against 1.7 %.
- Reopened by the human on 2026-12-19 before the task was handed over (the zip
  of the closing gate was not delivered yet): "both algorithms" meant the two
  scoring variants, A and B, as a second option next to the search option. No
  patch task.

## Review follow-up 2026-12-20

A code review of this task found four points; the first three were fixed on
branch `task-0063-review`, the fourth is these docs.

- **Cost.** The score rebuilt the design matrix and the fit from every earlier
  slot for each scored day, so a candidate cost grew with the square of the
  days, and the search ran while the recalculation lock was held. The levels
  change from day to day and so does the design of every earlier slot (the
  deducted reading, the "an input is active" mask of the training rows), so the
  fit cannot be accumulated across days with the same figures. Instead: (a) the
  slots are read under the lock and the search runs after it was released
  (`_async_score_offset_candidates`); (b) the levels are accumulated across days
  (a cumulative histogram for the gate, a sorted array for the percentile) and
  the design is built once from the slots instead of from scratch; the scores
  are identical to the former implementation to the last digit (pinned by
  `TestTheFitOfEveryDay`); (c) at most the 60 most recent days are scored
  (`OFFSET_SCORE_MAX_DAYS`), the levels and the fit of each of them still learn
  from every day before it, so the cost of a candidate is linear in the history.
  A window of up to 67 days (the 28-day curated fixture, the default) is scored
  as before; a longer one scores its last 60 days. Measured on a synthetic site
  (288 slots a day, 4 strings), one candidate: 28 days 0.16 s before and 0.1 s
  after, 120 days 2.5 s before and 0.5 s after, 365 days 25 s before and 1.3 s
  after; a whole search of 9 candidates at 365 days about 225 s before, 10.6 s
  after.
- **Units.** The slot reader multiplied a kW sensor's readings by 1000 before
  the levels were learned, but the live path learns and deducts in the unit of
  the sensor (1-unit bins). The levels and the deduction are now in the unit of
  the sensor (`OffsetScoreSlot.pv_means`, `pv_maxima`) and `pv_scale` takes the
  deducted reading to W for the fit, so the candidate in use is scored with the
  levels `async_learn_noise_levels` learns (tested for kW and W sensors).
- **Tests.** The two no-look-ahead tests altered the last day and compared
  scorers cut at that day, so the cut removed every altered slot. They now alter
  the 10th of 12 days and compare the per-day scores of the scorer
  (`OffsetScorer.day_scores`): the days before keep their score, the day itself
  equals its score as the last day of the window, the days after change; a PV
  input that reads on one day only shows that a day is not fitted on itself, and
  `levels` shows that the levels of a day come from the days before. Checked by
  mutation: training on the day itself, on the next day, and levels that include
  the day each fail the tests.
- **Docs.** This file named `bms_flow` as a field and left out `score_slots`
  from the attribute; TASK-0064 said "done 2026-12-18". Corrected, with ADR-030,
  the README, `tasks/INDEX.md` and `tasks/adr-summary.md`.
