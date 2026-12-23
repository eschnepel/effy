# Task: Merge amendments: recorder writes and storage

- **Status:** todo — pending Gate 1
- **Capability:** none (cross-cutting maintenance; human request 2026-12-23)
- **Related ADRs:** ADR-004, 017, 020, 024, 025
- **Dependencies:** TASK-0074-adr-amendment-merge-rule
- **Gate:** pending; drafted 2026-12-23, not yet reviewed

## Goal

How Effy writes to and reads from the recorder reads as one current text per
ADR.

## Scope

| ADR | What to merge |
| -- | -- |
| 004 | the "superseded implementation detail" of its status |
| 017 | 1 amendment; superseded by ADR-020, so only shorten |
| 020 | 1 amendment (about half of the file) |
| 024 | 5 amendments |
| 025 | 2 amendments |

## Acceptance Criteria

- Given each ADR of the table, then it meets the acceptance criteria of
  TASK-0074.
- Given ADR-017, then it keeps its problem, its decision and the pointer to
  ADR-020; nothing reads as still in force.
- Given what ADR-024 and ADR-025 say about reads and writes, then it matches the
  code (and TASK-0070, if that is done first).

## Evidence

Unconfirmed markers exist in ADR-020, 024 and 025.
