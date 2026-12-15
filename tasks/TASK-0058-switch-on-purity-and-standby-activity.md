# Task: With the switch on, the pure-slot test and the standby activity test use the noise-deducted values

- **Status:** todo — Gate 2 approved
- **Capability:** CAP-16
- **Related ADRs:** \[ADR-030 (decisions 8, 10; amends ADR-023 decision 4),
  ADR-018 (standby activity), ADR-023 (pure slots)\]
- **Dependencies:** [TASK-0057-switch-on-waterfall-reads-noise-deducted]. Shares
  `calculation.py`, `history.py` and `coordinator.py`.
- **Gate:** ADR-030 accepted by the human on 2026-12-14. Gate 1 and Gate 2
  approved by the human on 2026-12-15 after review. Not started.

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
