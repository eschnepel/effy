# Task: Branch review fixes: the kW noise gate, missing noise levels, the growing loss state

- **Status:** done (2026-12-23, Lead Agent)
- **Capability:** CAP-16
- **Related ADRs:** \[ADR-030 (decisions 2, 3, 5, 6, Amendment 2026-12-23)\]
- **Dependencies:** [TASK-0065-two-stage-loss-fit-and-efficiencies]
- **Gate:** the maintainer's "proceed" on 2026-12-23 to the fixes recommended by
  the review of the branch against `helper_sensors`.

## Goal

The three defects the review found are fixed, with the two quick ones (UI texts,
an unreachable line).

## Acceptance Criteria

- Given a PV sensor in kW, then the noise gate is the modal 1 W bin, in kW, for
  the live levels and for the offset scoring alike.
- Given a PV input without noise levels, then the daily discovery runs for it
  with the switch on or the window full, and the frozen levels of the other
  inputs stay.
- Given a loss fit that runs for longer than the history days, then each stage
  keeps the sums per day of at most its newest history days plus one, and the
  accumulated sums keep every slot.
- Given the setup and options forms, then no text has a run of spaces.

## Evidence

- kW: 0.016 kW idle ceilings gave a gate of 1.0 kW.
- Missing levels: `noise_refit_due` was false with the switch on or the window
  full, whatever inputs had levels.
- Loss state: 835 kB at 60 days, 5.0 MB at 365 days (review measurement).

## Review

Findings of the review left open: EPS slots are not left out of the loss fit;
the loss fit replay runs on the event loop; an anonymised export keeps the noise
discovery date; after a restart with the switch on an efficiency can show the
measured value until the next job; ADR-029 lacks the loss fit's contract values;
further code smells.
