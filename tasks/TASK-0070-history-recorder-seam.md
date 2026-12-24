# Task: History, step 1: recorder reads behind the storage; writer and timings on their own

- **Status:** done (2026-12-24, Lead Agent)
- **Capability:** none (cross-cutting maintenance; human request 2026-12-23)
- **Related ADRs:** ADR-000 (Amendment 2026-10-31), ADR-022, ADR-024, ADR-025
- **Dependencies:** TASK-0068-shared-test-harness
- **Gate:** released by the maintainer's "work on task 67 ff." and "Continue".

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

## Consumed Interfaces

- `load(package, name)`, `source_files(name)` from `tests/harness/loader.py` (→
  task: TASK-0068-shared-test-harness)

## Delivered Artifacts

- `custom_components/effy/history/{__init__,ids,timings,writer}.py`
- `custom_components/effy/recorder_storage.py` → every recorder read function,
  `_storage_or_default`, `RecorderStorage(hass, *, timings=None, max_ids=())`
- `tests/harness/history_recent_equivalence.py` → `_reads`,
  `patch_get_recorder(monkeypatch, get_recorder)`
- ADR-000 §3 and §5, ADR-025
- External dependencies added: none

## Comments

- Moved functions are not re-exported from `history`, so a test that patches the
  old place fails loudly.
- The new modules and `recorder_storage` log under
  `custom_components.effy.history`, as the code did before.
- `get_recorder` is looked up by four modules; `patch_get_recorder` replaces it
  in all of them. The timing tests also replace the parser and `datetime` where
  `timings` looks them up.
- 3497 tests pass; no expected value changed.
