# Task: Merge amendments: recorder writes and storage

- **Status:** review (2027-01-01, Lead Agent) — merged; wants a read by the
  human
- **Capability:** none (cross-cutting maintenance; human request 2026-12-23)
- **Related ADRs:** ADR-004, 017, 020, 024, 025
- **Dependencies:** TASK-0074-adr-amendment-merge-rule
- **Gate:** released by the maintainer's "proceed".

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

## Delivered Artifacts

- `adr/004, 017, 020, 024, 025` → each one current text, no amendment sections
- External dependencies added: none

## Comments

Where the merged text follows the code and not the old ADR text:

- ADR-025: the methods of `Storage` (`capacity_states` and `stored_rows` no
  longer exist; `stored_means`, `stored_integral` and the live accessors do),
  and the debug export, which is written after the rebuilds and holds their
  results and the noise levels and standby estimate.

Unconfirmed decisions stay marked: ADR-020 (the settled rule), ADR-024 (three
points), ADR-025 (beyond the draft). The human's approval of a merge does not
confirm them.

Fixed after the review of 2027-01-02: one marker restored in ADR-024, the "not
verified on a live instance" statement restored in ADR-020, and references and
statements corrected in ADR-020, 024, 025 and `storage.py`. The merge also made
small edits to ADR-006 and ADR-016.

ADR-017 keeps its problem, the decision taken then and the pointer; the detail
of the removed setup check is gone. No separate reviewer pass was run.
