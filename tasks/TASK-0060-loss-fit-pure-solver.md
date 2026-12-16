# Task: The pure loss fit: a bounded least squares with a date-seeded bootstrap

- **Status:** done (2026-12-16)
- **Capability:** CAP-16
- **Related ADRs:** \[ADR-030 (decision 5), ADR-023 (decayed sums, decision 7),
  ADR-018 (standby), ADR-001, ADR-022 (numpy, as the proposed array path)\]
- **Dependencies:** [TASK-0052-pv-noise-levels-pure]. Shares `calculation.py`
  with TASK-0052.
- **Gate:** ADR-030 accepted by the human on 2026-12-14. **Adds the dependency
  numpy** (the human chose it on 2026-12-14 over a standard-library solver).
  Gate 1 and Gate 2 approved by the human on 2026-12-15 after review. Done
  2026-12-16.

## Goal

A pure machine that fits, from slots, a loss factor `a` and a constant loss `c`
per input and per output of the balance
`Σᵢ (aᵢ·xᵢ − cᵢ) = Σ_o (y_o / a_o + c_o) + standby`, with decayed normal
equations, per-day sufficient statistics and a reproducible bootstrap interval.
The fits are measured, **never applied** to any value.

## Acceptance Criteria

- Given slot rows of the inputs (every PV string's noise-deducted value, the
  grid import, the battery discharge), the outputs (charge, export) and the
  virtual standby output, then it solves the bounded linear least squares
  `0 ≤ aᵢ ≤ 1`, `cᵢ ≥ 0`, `b_o = 1/a_o ≥ 1`, `c_o ≥ 0` on the accumulated normal
  equations; the constant of an element counts only in slots where that element
  is active.
- Given an input that was never active, then it has no fit.
- Given no minimum amount of evidence, then a fit exists as soon as the problem
  is solvable.
- Given slots fed in chunks, with decay like ADR-023 decision 7, then the result
  equals feeding them in one go; the state dumps to and restores from plain
  data.
- Given the per-day sufficient statistics `X'X` and `X'z`, kept next to the
  accumulated ones, then the interval of each parameter is a bootstrap over
  whole days; the random seed is derived from a hash of the date string of the
  run, so the same date gives the same interval.
- Given the curated fixture (6,340 slots, the screenshot's ceilings as noise
  levels, standby 1.7 to 1.8 W), then PV strings 1 and 2, the charge and the
  export come out `a = 1.000`, the grid import 0.932 (CI 0.925 to 0.939), the
  discharge 0.976 (CI 0.964 to 0.985), and every `c` is 0, at the bound in every
  resample; the PV, charge and export factors sit at the bound, the grid import
  and discharge factors do not.
- Given the unconstrained fit, then it is available for the scoring of TASK-0063
  but is never published.
- Given `calculation.py`, then it imports no Home Assistant module, and every
  existing test passes unchanged.

## Definition of Done

- Tests green (pure, fixture) · `ruff format` clean · `mypy` and `ruff check`
  show no new finding
- numpy added to the integration's requirements, the project's dependencies and
  the lock file, and recorded in `tasks/DEPENDENCIES.md`; no scipy. The bounded
  solver sits on numpy; Stage 1 settles which bounded method and writes it into
  the task.
- Home Assistant minimum version still holds (numpy ships with core; the worker
  confirms it)

## Decisions of the human

- **numpy** (2026-12-16, final): `numpy>=1.26.0` is confirmed compatible with
  the repo's minimum Home Assistant version; added as exactly that requirement,
  no further availability check.

## Evidence

- **Bounded method** (Stage 1): the bounded-variable active set of Stark and
  Parker (`loss_bounded_solve`) on the accumulated normal equations `X'X` and
  `X'z`, with numpy's `lstsq` for the free variables; no scipy. The factors
  `a` of the outputs enter as `b = 1/a ≥ 1`. The unconstrained fit
  (`loss_fit(state, bounded=False)`) frees `a` and `c` but keeps `b ≥ 1`: with
  `b` free every factor shrinks towards 0, as the standby (a few watts) is the
  only fixed term. It is for the scoring of TASK-0063 and never published.
- **Decay**: the fade is a field of the state (`LossState.decay`, default
  `0.95` per kWh of gross input, ADR-023 decision 7). The ADR's fixture figures
  are those of the accumulated slots **without** a fade, so the fixture test
  uses `decay=1`. With the default fade the same factors sit at their bounds,
  but grid import is 0.925 and discharge 0.946.
- **Fixture** (noise level gate and offset both at the screenshot's ceiling,
  `decay=1`, 200 resamples): 6,282 slots with a standby statistic (the ADR: 6,340;
  heating bursts are not replayed, the standby machine confirms no interval on
  the fixture); strings 1 and 2, charge and export `a = 1.000` at the bound in
  every resample; grid import 0.932 (0.925 to 0.939), discharge 0.975 (0.965 to
  0.985); the constants of strings 1 and 2, grid import, discharge, charge and
  export are 0 at the bound in every resample. Strings 3 and 4 are not
  identified (152 and 4 active slots).
