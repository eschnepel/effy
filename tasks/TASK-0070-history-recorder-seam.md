# Task: History, step 1: recorder reads behind the storage; writer and timings on their own

- **Status:** todo — pending Gate 1
- **Capability:** none (cross-cutting maintenance; human request 2026-12-23)
- **Related ADRs:** ADR-000 (Amendment 2026-10-31), ADR-022, ADR-024, ADR-025
- **Dependencies:** TASK-0068-shared-test-harness
- **Gate:** pending; drafted 2026-12-23 from the split survey, not yet reviewed

## Goal

The three parts of `history.py` that do not compute anything leave it, with real
seams. `history` becomes a package whose `__init__.py` keeps today's names.

- **Reads:** the recorder read functions move into `recorder_storage.py`.
  `RecorderStorage` no longer takes the `history` module as its `reads`
  argument, and `_SELF` is gone.
- **Writer:** writing statistics, the unchanged-row comparison, hourly rows,
  series deltas and the earliest change.
- **Timings:** the phase and recorder-job timing record with its figures.
- **IDs:** the four `_effy_*_entity_id` helpers.

## Acceptance Criteria

- Given any recorder read, then only `recorder_storage.py` performs it (true to
  ADR-000 Amendment 2026-10-31, which the code does not meet today).
- Given a test that replaces a read or the writer, then it patches the module
  that looks the name up, and fails if the replacement is not called.
- Given the same recorder content, then the written statistics, the timing log
  lines and the debug export are unchanged (replay and curated fixtures).
- Given the full suite and pre-commit, then both are green.
- A logging filter on `custom_components.effy.history` still covers the new
  modules.

## Evidence

- `history.py` has 4908 lines and no section structure.
- `recorder_storage.py` says of the read bodies: "Moving their bodies here is a
  later step (TASK-0036 findings)". This task is that step.
- The timing record is about 440 lines and needs only its own helpers.
- Tests replace `history.get_recorder` 39 times, `_get_statistics_units` 20,
  `_fetch_statistics` 19 and `_write_recorder_statistics` 14 times. After the
  split a patch on the package no longer reaches the caller.
