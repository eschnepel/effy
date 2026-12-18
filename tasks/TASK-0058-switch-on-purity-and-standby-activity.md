# Task: With the switch on, the pure-slot test and the standby activity test use the noise-deducted values

- **Status:** done (2026-12-18)
- **Capability:** CAP-16
- **Related ADRs:** \[ADR-030 (decisions 8, 10; amends ADR-023 decision 4),
  ADR-018 (standby activity), ADR-023 (pure slots)\]
- **Dependencies:** [TASK-0057-switch-on-waterfall-reads-noise-deducted]. Shares
  `calculation.py`, `history.py` and `coordinator.py`.
- **Gate:** ADR-030 accepted by the human on 2026-12-14. Gate 1 and Gate 2
  approved by the human on 2026-12-15 after review. Done 2026-12-18.

## Goal

With the switch on, a PV input counts as active in the efficiency machines'
pure-slot test (ADR-023) and in the standby machine's activity test (ADR-018)
only when its noise-deducted value is above 0. With it off, the rule stays "any
non-zero PV or EPS reading disqualifies a slot, no tolerance".

## Acceptance Criteria

- Given the switch off, then the purity test and the activity test are as today
  and every existing test passes unchanged.
- Given the switch on, then a slot whose only PV reading is toggling at or below
  the gate is pure; a PV input above the gate keeps it impure.
- Given the curated fixture and the switch on, then the pure-slot count rises
  from 1,344 to about 2,064 slots, mostly daytime discharge (ADR-030, Context);
  the worker pins the exact count.
- Given the standby machine with the switch on, then a drain interval is no
  longer broken by a toggling string.
- Given a history recalculation, then the standby, efficiency and battery
  rebuilds use the same rule as the live feed.

## Definition of Done

- Tests green · `ruff format` clean · `mypy` and `ruff check` show no new
  finding
- ADR-023 decision 4 carries the "with the switch on / off" wording (done in
  TASK-0064 for the text; this task changes the behaviour)
- No new external dependencies

## Consumed Interfaces

- `calculation.noise_deducted`, `calculation.NoiseLevels` and the coordinator's
  `self._noise.levels` (→ TASK-0053, TASK-0054, TASK-0057)
- `inputs.pv_noise_deduction_on`, `inputs.pv_input_ids`

## Delivered Artifacts

- `custom_components/effy/history.py` →
  `async_read_drain_activity(..., noise=None)`: with the switch on, a PV input
  is active only when `noise_deducted(value, levels)` is not 0;
  `async_update_standby(..., noise=None)`,
  `async_rebuild_standby(..., noise=None)`,
  `async_update_efficiency(..., noise=None)`,
  `async_rebuild_efficiency(..., noise=None)` pass it on.
  `async_learn_noise_levels` stays on raw activity. The battery machine reads no
  PV activity, so it has no rule to change.
- `custom_components/effy/coordinator.py` → the four calls above get
  `self._noise.levels`.
- Tests: `tests/test_pv_noise_activity.py` (new, 21 tests),
  `TestTheMachinesAreGivenTheLevels` in
  `tests/test_coordinator_noise_levels.py`; stub signatures of
  `test_coordinator_slot.py` and `test_efficiency_feed.py` accept `noise`.
- External dependencies added: none.
