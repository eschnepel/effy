# Task: With the switch on, the waterfall and its consumers read the noise-deducted values

- **Status:** done (2026-12-16)
- **Capability:** CAP-16
- **Related ADRs:** \[ADR-030 (decisions 8, 9), ADR-001 (loss distribution),
  ADR-027 (PV delta integrals), ADR-024, ADR-014\]
- **Dependencies:** [TASK-0054-learn-and-keep-noise-levels]. Shares
  `history.py`, `coordinator.py` and `calculation.py` with TASK-0058 and
  TASK-0059.
- **Gate:** ADR-030 accepted by the human on 2026-12-14. Gate 1 and Gate 2
  approved by the human on 2026-12-15 after review. Implemented 2026-12-16.

## Goal

With the switch on, the waterfall, the Loss, the PV share, the effective PV
series and sum and the PV delta integrals apply the rule of ADR-030 decision 4
**internally**, with the noise levels, to the smoothed value of every slot they
compute. They do not read the stored noise-deducted series, so there is no
fallback and no step at the deployment date. With the switch off, nothing
changes.

## Acceptance Criteria

- Given the switch off, then every series, entity and published value is exactly
  what it is today (the regression test the ADR keeps for the default).
- Given the switch on, then the slot loop gates and deducts each PV input's
  smoothed value with its own levels before `distribute_loss`; an input without
  levels is used as it is.
- Given the replayed curated fixture (28 days, verbatim waterfall), then with
  the switch off effective PV is 5.96 kWh, Loss 17.95 kWh and the mean PV share
  23.2 %, and with it on the numbers fall into the range of the ADR's variants
  (Loss about half, PV share 9 to 10 %); the worker pins the exact figures at
  Stage 1.
- Given the slot job and a full recalculation over the same readings, then they
  give the same rows (the equivalence test of
  `test_history_recent_equivalence`), with the switch on and off.
- Given slots computed from the moment the switch is on, then they are written
  noise-deducted and no PV delta is booked for them, because they have no old
  stored value.
- Given the PV delta integrals and the PV share, then they follow the effective
  values and keep their own mechanisms (ADR-027).

## Definition of Done

- Tests green (replay, equivalence) · `ruff format` clean · `mypy` and
  `ruff check` show no new finding
- README updated where the formula is described
- No new external dependencies
