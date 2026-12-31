# Task: History, step 2: one module per history topic

- **Status:** done (2026-12-25, Lead Agent)
- **Capability:** none (cross-cutting maintenance; human request 2026-12-23)
- **Related ADRs:** ADR-000 §5, ADR-011, ADR-018, ADR-023, ADR-027, ADR-030
- **Dependencies:** TASK-0070-history-recorder-seam
- **Gate:** released by the maintainer's "work on task 67 ff." and "continue".

## Goal

What remains of `history` after step 1 is split by topic. The package offers the
functions the coordinator imports today, under the same names.

## Proposed modules (imports point to earlier rows only)

| Module | Content |
| -- | -- |
| `common` | sensor classification, slot floor, unseen settled slots, rebuild window, levels to deduct |
| `compute` | effective slots, additional and household series |
| `recalculate` | full, recent and hourly recalculation, readiness probe |
| `integrals` | PV and household delta integrals, delta bases, PV re-derivation |
| `standby` | drain events and activity, standby update and rebuild, bursts |
| `efficiency` | efficiency energy, update, rebuild; battery update, rebuild |
| `loss` | fit slots, PV scales, loss update and rebuild |
| `noise` | level learning, noise-deducted series, offset scoring slots |

## Acceptance Criteria

- Given the coordinator's imports from `.history`, then they are unchanged.
- Given the package, then it has no import cycle; helpers two topics need are in
  `common`, not imported sideways from one topic into an earlier one.
- Given the full suite, replay fixtures and pre-commit, then all are green with
  no changed assertion.
- ADR-000 §3 names the package.

## Evidence

- Without moving `efficiency_rebuild_window`, standby and efficiency would
  import each other; `_levels_to_deduct` is likewise used by both compute and
  standby.
- Noise reads through loss (`async_read_pv_scales`, `_read_fit_slots`), loss
  does not read through noise, so loss comes first.

## Not in this task

`_compute_effective_slots` is one function of about 470 lines. Deepening it into
stages changes structure inside a behaviour-critical path and would get its own
task if wanted.

## Consumed Interfaces

- `history/{ids,timings,writer}`, `recorder_storage` (→ task: TASK-0070)

## Delivered Artifacts

- `custom_components/effy/history/{common,compute,recalculate,integrals,standby,efficiency,loss,noise}.py`
- `history/__init__.py` → the names callers and tests read
- `tests/harness/history_recent_equivalence.py` →
  `patch_history(monkeypatch, name, value)`
- ADR-000 §3
- External dependencies added: none

## Comments

- Tests patch through `patch_history`, which replaces a name in every history
  module that has it and fails if none does. A patch on the package alone would
  no longer reach the callers.
- No function changed; no assertion changed.
- `test_slot_job_calls_recalculate_recent_with_current_time` failed once in a
  full run on a time comparison and passed on every rerun. Its code is not
  touched by this task; the cause is not known.
