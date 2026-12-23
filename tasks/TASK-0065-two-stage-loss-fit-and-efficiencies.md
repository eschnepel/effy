# Task: The two-stage loss fit, the PV noise offset, and the efficiencies from the pinned factors

- **Status:** done (2026-12-21)
- **Capability:** CAP-16
- **Related ADRs:** \[ADR-030 (decision 5, Amendment 2026-12-21), ADR-023
  (decision 2, charge and discharge efficiency), ADR-021, ADR-029\]
- **Dependencies:** [TASK-0062-loss-fit-diagnostic-sensor],
  [TASK-0063-walk-forward-offset-scoring]. Shares `calculation.py`,
  `history.py`, `coordinator.py` and `sensor.py` with them.
- **Gate:** requested by the maintainer on 2026-12-21 (two changes and one
  addition the same day); recorded as ADR-030 Amendment 2026-12-21.

## Goal

The loss fit estimates the non-PV ports on the slots without PV and the PV ports
on the others with the first result pinned; a PV port has a loss factor and an
optimised noise offset instead of a constant loss; and with the PV noise switch
on the charge and discharge efficiency are the efficiency of the energy path
without PV, read from the pinned loss factors.

## Acceptance Criteria

- Given a slot in which every PV input is 0 after the noise cut-off, then it is
  a stage 1 slot; given one with a PV input above 0, then it is a stage 2 slot;
  the same rule with the switch off.
- Given stage 1, then it fits `a` and `c` of the grid import, discharge, charge
  and export with the standby as virtual output, on stage 1 slots only (the PV
  slots do not change it), under the bounds of decision 5, and pins them.
- Given stage 2, then it fits `a` of each PV port on the stage 2 slots with the
  pinned values as known constants, and no `c` for a PV port.
- Given a PV port with levels, then stage 2 optimises its noise offset between 0
  and its gate and publishes it as `noise_offset_fitted` next to the learned
  offset; it never replaces the learned offset (the levels stay frozen with the
  switch on and change only on the button).
- Given an element stage 1 has no fit for, then it is fitted in stage 2 with the
  PV ports; given no stage 1 slot at all, then stage 2 is the joint fit and the
  sensor says `stage_1_slots: 0`.
- Given the intervals, then each stage is bootstrapped over its own days, and
  those of stage 2 are conditional on the pinned values.
- Given the sensor, then every element says its `stage`, and `stage_1_slots`,
  `stage_2_slots` and `stage_2_pinned` are published.
- Given a stored state of the joint fit (version 1), then it is not restored and
  the first job replays the history window; given a version 2 state, then it
  resumes.
- Given the switch off, then the charge and discharge efficiency are the
  pure-run measurement as before; given it on, then the charge efficiency is
  `a(grid import) × a(charge counter)` and the discharge efficiency
  `a(discharge counter) × a(grid export)` of stage 1, the roundtrip uses them,
  the battery efficiency stays measured, and each sensor says its `basis`.
- Given the switch on and no stage 1 fit for a path, then the measured value is
  shown and `basis` is `measured`.
- Given synthetic slots made from known factors, constants and a wrong learned
  offset (too low and too high), then both stages and the offset are recovered.

## Definition of Done

- Tests green · `ruff format` clean · `mypy` and `ruff check` show no new
  finding (through pre-commit)
- README, GLOSSARY and the ADR amendment updated
- No new external dependencies
