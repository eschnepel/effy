# Task: Merge amendments: statistics, slot timer and derived power

- **Status:** todo — pending Gate 1
- **Capability:** none (cross-cutting maintenance; human request 2026-12-23)
- **Related ADRs:** ADR-002, 003, 006, 007, 010, 011, 012, 013, 014, 015, 016
- **Dependencies:** TASK-0074-adr-amendment-merge-rule
- **Gate:** pending; drafted 2026-12-23, not yet reviewed

## Goal

These ADRs amend one another and describe one pipeline, so one writer merges
them together by the rule of TASK-0074.

## Scope

| ADR | What to merge |
| -- | -- |
| 002 | 1 amendment (about a third of the file) |
| 003 | 4 amendments (about a third of the file) |
| 006 | 1 amendment; says which parts describe the disabled live path |
| 007 | "Amended" header and the superseded "Initial approach" section |
| 010 | 1 amendment and "Corrections to earlier ADRs" |
| 011 | 4 amendments |
| 012 | 3 amendments |
| 013 | 2 amendments |
| 014 | 2 amendments (about half of the file) |
| 015 | 1 amendment |
| 016 | 3 amendments |

## Acceptance Criteria

- Given each ADR of the table, then it meets the acceptance criteria of
  TASK-0074.
- Given a constant or behaviour changed more than once (for example
  `TRAPEZOID_MAX_MINUTES` or `RECENT_RECALC_WINDOW`), then each ADR states the
  value in force or points to the one ADR that owns it, checked against the
  code.
- Given ADR-009 (superseded by ADR-012), then it stays as it is, with its
  status.
- Given an ADR whose path is disabled (006, 007, parts of 010), then its status
  says so.

## Evidence

Unconfirmed markers exist in ADR-011, 012, 013, 014, 015 and 016.
