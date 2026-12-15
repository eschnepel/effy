# Task: Walk-forward scoring of the offset percentile candidates

- **Status:** todo — Gate 2 approved
- **Capability:** CAP-16
- **Related ADRs:** [ADR-030 (decision 6)]
- **Dependencies:** [TASK-0062-loss-fit-diagnostic-sensor]. Shares
  `calculation.py`, `coordinator.py` and `sensor.py`.
- **Gate:** ADR-030 accepted by the human on 2026-12-14. Gate 1 and Gate 2
  approved by the human on 2026-12-15 after review. Not started.

## Goal

Effy tells the human which offset percentile fits their site, without changing
it. Each day it scores a grid of candidates for `d` walk-forward and **reports**
the best; the `d` in use stays the setting.

## Acceptance Criteria

- Given a day and a candidate `d`, then the levels and the balance fit of
  TASK-0060 come from the days before, and the residual is measured on that day,
  in all slots with a PV reading or a BMS input, noise-only slots included, so
  that a level that is too low pays for the noise it lets through.
- Given the unconstrained fit of each PV string (`a` near 1, `c` near 0), then
  it is evaluated for the score and not published.
- Given the daily run, then the scores of the candidates and the best one are on
  the diagnostic sensor of TASK-0062.
- Given the best candidate differs from the setting, then nothing changes: no
  level, series or recalculation.
- Given the curated fixture (days 8 to 28), then the scores reproduce the ADR's
  finding that offset percentiles p10 to p30 score lowest and p95 highest (a
  tolerance, not exact figures).
- Given the candidate grid, then the worker states it in Stage 1 (the ADR names
  the default 20 and the evaluated range p10 to p95).

## Definition of Done

- Tests green · `ruff format` clean · `mypy` and `ruff check` show no new
  finding
- README documents what the score means and that it is advice only
- No new external dependencies beyond TASK-0060's
