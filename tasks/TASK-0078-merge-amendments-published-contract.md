# Task: Merge amendments: input roles, derived sensors and the published contract

- **Status:** todo — pending Gate 1
- **Capability:** none (cross-cutting maintenance; human request 2026-12-23)
- **Related ADRs:** ADR-019, 021, 027, 028, 029
- **Dependencies:** TASK-0074-adr-amendment-merge-rule
- **Gate:** pending; drafted 2026-12-23, not yet reviewed

## Goal

Other projects and new contributors can read the contract Effy publishes without
replaying eight amendments of ADR-021.

## Scope

| ADR | What to merge |
| -- | -- |
| 019 | 5 amendments |
| 021 | 8 amendments (about half of the file) |
| 027 | 4 amendments, out of date order, and the list of amendments elsewhere |
| 028 | 2 amendments |
| 029 | 6 amendments (half of the file) |

## Acceptance Criteria

- Given each ADR of the table, then it meets the acceptance criteria of
  TASK-0074.
- Given the contract (keys, types, groups, symbols), then it is described once,
  in one ADR, and matches `effy_exports.py`; the others point to it.
- Given ADR-029's "implementation" amendments, then what they decided is in the
  decision it refines, and pure work notes are dropped.
