# Task: One test harness, so that production modules can be split

- **Status:** todo — pending Gate 1
- **Capability:** none (cross-cutting maintenance; human request 2026-12-23)
- **Related ADRs:** ADR-000 §6 (test loading)
- **Dependencies:** none
- **Gate:** pending; drafted 2026-12-23 from the split survey, not yet reviewed

## Goal

Module loading, Home Assistant stubs and fakes live in one harness under
`tests/`. Tests reach a production module by its import name, so turning a
module into a package (TASK-0069 to TASK-0073) changes one place. The largest
test file is split by concern.

## Acceptance Criteria

- Given a production module that becomes a package, then only the harness needs
  to know; no test names a `.py` file of `custom_components/effy` to load it.
  The `effy_exports.py` test keeps loading the file as a top-level module
  (ADR-000 Amendment 2026-10-23).
- Given any `tests/test_*.py`, then it imports nothing from another test module;
  what two files share is in the harness.
- Given `test_coordinator_slot.py`, then it is replaced by files per concern
  (suggested: shell and subscriptions; slot job and watchdog; standby and
  efficiency; battery; storage, debug export and rebuild).
- Given the test files run alone or all together, then both pass: the stubbed
  `effy.history` of the coordinator tests does not leak into the history tests.
- Given the full suite, then the 3497 tests collected on 2026-12-23 are still
  collected (any difference is explained) and pass, and pre-commit is green.
- No file of `custom_components/` changes. ADR-000 §6 describes the harness.

## Evidence

- `test_coordinator_slot.py` has 3686 lines and about 30 test classes. Its fakes
  are imported by other coordinator tests.
- 35 test files carry their own `spec_from_file_location` loader, several with a
  hand-written dependency order of modules.
- `test_history_recent_equivalence.py`, `test_history_write_only_changed.py`,
  `test_standby_sensor.py`, `test_sensor_setup.py` and
  `test_published_sensors.py` are used as fixture libraries by other test files.
