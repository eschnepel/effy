# Task: The loss fit diagnostic sensor

- **Status:** todo — Gate 2 approved
- **Capability:** CAP-16
- **Related ADRs:** \[ADR-030 (decisions 3, 5), ADR-021, ADR-029 (typed
  contract)\]
- **Dependencies:** [TASK-0061-loss-fit-feed-restore-and-rebuild]. Shares
  `sensor.py`, `catalog.py`, `effy_exports.py` and the translations.
- **Gate:** ADR-030 accepted by the human on 2026-12-14. Gate 1 and Gate 2
  approved by the human on 2026-12-15 after review. Not started.

## Goal

One diagnostic sensor, `sensor.effy_loss_fit` (the name is proposed), carries
every fit parameter, every noise level and the histogram of each PV string, so
the human can judge the numbers on the live system.

## Acceptance Criteria

- Given the sensor, then its state is the number of elements (inputs and
  outputs) with a fit.
- Given its attributes, then per input they hold `a`, `c`, the number of slots
  it rests on, the interval of each, and whether `a` or `c` sits at its bound;
  per output the same for `a`.
- Given a PV string, then its attributes also hold its noise level gate, its
  noise level offset and the histogram of the per-slot maxima of its awake
  silent slots (1 W bins from 0 to 60 W and one overflow bin).
- Given the refresh, then the fit, the levels and the histogram follow the
  schedule of ADR-030 decision 3.
- Given an unconstrained fit, then none of it appears.
- Given the published contract, then the sensor is listed with the attributes of
  ADR-029 and in `effy_exports.py`, and recorded like the other Effy sensors.

## Definition of Done

- Tests green · `ruff format` clean · `mypy` and `ruff check` show no new
  finding
- README and translations (en, de) updated
- No new external dependencies
