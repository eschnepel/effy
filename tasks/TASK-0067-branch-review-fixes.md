# Task: Branch review fixes: the kW noise gate, missing noise levels, the growing loss state

- **Status:** done (2026-12-23, Lead Agent)
- **Capability:** CAP-16
- **Related ADRs:** [ADR-030 (decisions 2, 3, 5, 6, Amendment 2026-12-23)]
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

The other findings of the review, fixed on 2026-12-23 ("fix the remaining
points"):

- a slot with flow at the EPS port is left out of the loss fit and the offset
  scoring;
- the offset scoring learns the levels from every silent reading, like the live
  learning (best percentile of the 2026-12-21 fixture p22, was p32);
- the loss fit is fed in an executor and loaded before the sensors are added;
- an anonymised export shifts the noise discovery date;
- README (percentile change), ADR-029 (loss fit contract values), stale comments
  and the TASK-0063 entries of the Refinement Log;
- small code smells: constants defined once, `loss_fit(bounded=False)` removed,
  duplicated helpers merged, `LossState` as two `LossStage`s and the
  coordinator's offset scoring state in one class.

Left as it is, by the maintainer's choice: `calculation.py` is not split, and
the ADR-000 comment and test docstring rules are not applied. Also left: the
parameter names `reference` / `standby_estimate` and `noise` / `levels`.

## Comments

- 2026-12-23, maintainer: `calculation.py` was left unsplit on purpose; the
  split happens in TASK-0069-calculation-package.
