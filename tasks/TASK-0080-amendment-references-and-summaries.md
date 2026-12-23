# Task: Bring references and summaries in line with the merged ADRs

- **Status:** todo — pending Gate 1
- **Capability:** none (cross-cutting maintenance; human request 2026-12-23)
- **Related ADRs:** all of TASK-0074 to TASK-0079
- **Dependencies:** TASK-0075-merge-amendments-slot-pipeline,
  TASK-0076-merge-amendments-recorder-and-storage,
  TASK-0077-merge-amendments-standby-and-efficiencies,
  TASK-0078-merge-amendments-published-contract,
  TASK-0079-merge-amendments-adr-030
- **Gate:** pending; drafted 2026-12-23, not yet reviewed

## Goal

No document or comment sends the reader to a section that is gone.

## Acceptance Criteria

- Given `tasks/adr-summary.md`, then it summarises the merged texts, not a chain
  of amendments.
- Given `README.md` and `GLOSSARY.md`, then they cite "ADR-NNN" without an
  amendment date (three places each).
- Given a comment or docstring citing "ADR-NNN Amendment DATE", then it resolves
  through that ADR's History table, or is shortened to "ADR-NNN" (see below).
- Task files and the Refinement Log are records and stay as they are.
- The full suite and pre-commit are green.

## Decisions of the human

Open: leave the references in code and tests (they resolve through the History
tables, proposed), or shorten them all? Shortening touches many of the files the
Python split tasks move, so it would come after TASK-0073.
