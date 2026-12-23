# Task: Split `calculation.py` into a pure sub-package

- **Status:** todo — pending Gate 1
- **Capability:** none (cross-cutting maintenance; human request 2026-12-23)
- **Related ADRs:** ADR-000 §3 and §6
- **Dependencies:** TASK-0068-shared-test-harness
- **Gate:** pending. TASK-0067 left `calculation.py` unsplit on purpose, because
  the split happens in this task (maintainer, 2026-12-23).

## Goal

`calculation/` is a package with one module per calculation topic. Its
`__init__.py` offers the same names as today, so no caller changes.

## Proposed modules (imports point to earlier rows only)

| Module | Content |
| -- | -- |
| `common` | slot length, slot alignment, state parsing, restore of times and numbers |
| `waterfall` | units, reading types, `distribute_loss`, EPS split, PV share, household consumption, integral rows |
| `smoothing` | trapezoidal redistribution, gap interpolation |
| `drain` | standby drain intervals |
| `noise` | noise levels, noise deduction, learning |
| `efficiency` | charge and discharge pure runs |
| `loss_fit` | loss fit, its restore data, the efficiency reading |
| `offset_scoring` | walk-forward scoring of the offset percentile |
| `battery` | capacity and efficiency bands, SoC and counter steps |

## Acceptance Criteria

- Given `from .calculation import X` for any X imported today, then it still
  works.
- Given the package, then it imports no Home Assistant and no Effy module
  outside itself, has no import cycle, and mypy needs no suppression for it.
- Given a test that patches a constant of the module (for example
  `EFFICIENCY_BAND_WIDTH`), then it patches where the value is read and still
  fails if the patch has no effect.
- Given stored restore data written before the split, then it restores as
  before.
- Given the full suite and pre-commit, then both are green, and no test
  assertion changed.
- ADR-000 §3 states the rule for the package instead of the single file.

## Evidence

- 4798 lines; most of the topics above already sit under section banners.
- The cross-section references are one-way (checked over all module-level
  names). The only misplaced shared helpers are `_DRAIN_SLOT`, `_restore_time`
  (drain section, used by efficiency, loss and battery), `_restore_number`,
  `_parse_energy_state` and `_slot_aligned`; they go to `common`.
- No abstract base class is proposed: these are pure functions and dataclasses,
  and nothing varies across a seam here.
