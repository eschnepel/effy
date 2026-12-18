# Task: Re-calculate History with the switch on

- **Status:** done (2026-12-18)
- **Capability:** CAP-16
- **Related ADRs:** \[ADR-030 (decisions 3, 8, 9), ADR-024 (write only changed
  rows), ADR-027 (PV delta of a run, derivation, hand-over)\]
- **Dependencies:** [TASK-0057-switch-on-waterfall-reads-noise-deducted]. Shares
  `history.py`, `coordinator.py` and `button.py`.
- **Gate:** ADR-030 accepted by the human on 2026-12-14. Gate 1 and Gate 2
  approved by the human on 2026-12-15 after review. Done 2026-12-18.

## Goal

The Re-calculate History button is the one moment the noise levels change once
the switch is on, and the one moment the stored slots follow the switch. The run
books the difference once, as a negative step in the PV delta integrals. Not
pressing the button leaves the history as it is.

## Acceptance Criteria

- Given the button pressed, then the levels of every PV input are recalculated
  from the window available, with the switch on or off, and the new levels are
  stored per config entry.
- Given the switch on and the button pressed, then stored slots are rewritten
  noise-deducted; each PV delta is computed from the old stored values (ADR-027
  decision 1) and the difference is booked once, a negative step in the PV delta
  integrals.
- Given the switch on and the button not pressed, then the stored history does
  not change.
- Given the switch saved in the options, then no recalculation starts (ADR-027).
- Given the switch off and the button pressed, then the run is today's run,
  except that the levels are recalculated; no stored effective row differs.
- Given a recalculation with the switch on, then rows that are unchanged are not
  written again (ADR-024) and `recalculated_from` is the earliest change.

## Definition of Done

- Tests green (replay with a stored history of the switch off, then the button
  with it on) · `ruff format` clean · `mypy` and `ruff check` show no new
  finding
- README updated where the button is described
- No new external dependencies

## Consumed Interfaces

- `coordinator.EffyCoordinator.async_learn_noise_levels(now, today=None)` and
  `self._noise` (→ TASK-0054, which named this task as its second caller)
- `history.async_recalculate_history(..., noise=...)` with the noise-deducted
  waterfall, the stored-value read and `_series_deltas` (→ TASK-0057,
  TASK-0045b)

## Delivered Artifacts

- `custom_components/effy/coordinator.py` →
  `EffyCoordinator._async_relearn_noise_levels()`;
  `_async_recalculate_history_locked(*, relearn_noise: bool = False)`. The
  button's `async_recalculate_history_and_report` calls it with
  `relearn_noise=True`: after the one clear of the storage and before the
  history run, whatever the switch says, the levels are relearned and kept for
  the entry; the run then gets them. The implicit recalculation after a change
  of the formula leaves the levels alone. The rewrite of the stored slots, the
  negative PV delta step from the old stored values, the writing of changed rows
  only and `recalculated_from` are the existing mechanism (ADR-024, ADR-027),
  already noise-aware since TASK-0057: this task pins them.
- `README.md` → "The button and the PV noise (ADR-030)" under "History
  recalculation".
- Tests: `TestTheButtonRelearnsTheLevels` in
  `tests/test_coordinator_noise_levels.py`, `tests/test_pv_noise_rewrite.py`
  (new, 7 tests); the earlier test "the slot job and the button pass the kept
  levels" now sets the levels the button relearns.
- External dependencies added: none.
