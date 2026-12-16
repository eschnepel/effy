# Task: The live noise-deducted series per PV input

- **Status:** done (2026-12-16)
- **Capability:** CAP-16
- **Related ADRs:** \[ADR-030 (decisions 4, 7), ADR-029 (typed contract),
  ADR-021, ADR-016 (last slot value as live state)\]
- **Dependencies:** \[TASK-0052-pv-noise-levels-pure,
  TASK-0054-learn-and-keep-noise-levels\]. Shares `sensor.py`, `catalog.py`,
  `effy_exports.py`, `coordinator.py` and the translations with the other CAP-16
  sensors.
- **Gate:** ADR-030 accepted by the human on 2026-12-14. Gate 1 and Gate 2
  approved by the human on 2026-12-15 after review. Implemented 2026-12-16.

## Goal

Per PV input Effy shows `sensor.effy_<slug>_noise_deducted` (W): the live
reading gated by the noise level gate and deducted by the offset, aggregated per
slot by Effy itself, whatever the switch says. It serves the surplus calculation
and is published in the typed contract.

## Acceptance Criteria

- Given a live PV reading at or below its input's gate, then the sensor's value
  is 0; above it, `reading − offset`. The value follows every change of the PV
  sensor, not only the 5-minute slot job (corrected 2026-12-16 after a test on
  the live system: the first version showed the last slot's mean).
- Given the 5-minute slot means, then Effy calculates them from its own
  short-term cache with the same code as the past, so the recorder's late (or
  absent) compilation does not matter.
- Given an input with no levels, then its noise-deducted value equals its source
  reading.
- Given the switch on or off, then the sensor exists and updates; with the
  switch off no other Effy entity changes.
- Given the published contract, then each series is listed with the attributes
  of ADR-029 (series, quantity, scope, span, role pv, direction, function) and
  appears in `effy_exports.py`.
- Given the entity, then it is recorded (no recorder exclusion, ADR-020) so its
  statistics exist.

## Definition of Done

- Tests green · `ruff format` clean · `mypy` and `ruff check` show no new
  finding
- README and translations (en, de) updated · glossary term
  `noise-deducted series` used as defined
- No new external dependencies
