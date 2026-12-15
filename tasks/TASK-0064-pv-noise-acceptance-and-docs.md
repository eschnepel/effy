# Task: CAP-16 acceptance and documentation

- **Status:** todo — Gate 2 approved
- **Capability:** CAP-16
- **Related ADRs:** \[ADR-030 (all; Consequences), ADR-018 decision 7, ADR-019
  decision 2, ADR-023 decisions 4 and 12\]
- **Dependencies:** \[TASK-0056-past-noise-deducted-series,
  TASK-0058-switch-on-purity-and-standby-activity,
  TASK-0059-recalculate-history-with-switch-on,
  TASK-0063-walk-forward-offset-scoring\]. Shares `README.md` and the ADR texts.
- **Gate:** ADR-030 accepted by the human on 2026-12-14. Gate 1 and Gate 2
  approved by the human on 2026-12-15 after review. Not started.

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
