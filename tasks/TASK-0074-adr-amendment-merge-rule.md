# Task: A rule for merging ADR amendments, proven on ADR-000

- **Status:** done (2026-12-24, Lead Agent)
- **Capability:** none (cross-cutting maintenance; human request 2026-12-23)
- **Related ADRs:** ADR-000 §7 and its two Amendments
- **Dependencies:** none
- **Gate:** released by the maintainer's "Continue"; the History table is
  decided against.

## Goal

One written rule says how an ADR with amendments becomes one current text.
ADR-000 is merged by that rule as the example the other merge tasks (TASK-0075
to TASK-0079) follow.

## Rule

As written in ADR-000 §7. There is no History table: git is the only trace.

## Acceptance Criteria

- Given ADR-000, then it has no `## Amendment` section and §3 shows one module
  diagram.
- Given §7, then it states the rule, so amendments do not pile up again.
- Given every statement of a removed amendment, then a reviewer finds it in the
  new text or a later one replaced it.
- pre-commit is green.

## Decisions of the human

- 2026-12-23: the main text is edited (rule 6).

- 2026-12-24: no history table.

## Evidence

23 ADRs hold 72 `## Amendment` headings (one of them, in ADR-027, only lists
amendments of other ADRs). The code and tests mention "Amendment" over 130
times.

## Delivered Artifacts

- `adr/000-coding-standards.md` → one current text; the merge rule is in §7
- External dependencies added: none

## Comments

Found while merging and left as they are (the merge changes no decision):

- §1 says "Four tools", its table lists five, and the text below says "All
  five".
- The §3 diagram puts `coordinator.py` below `history`, so `history` could
  import from the coordinator. The code is the other way round: `coordinator.py`
  imports from `history`.
- Without a History table, a reference "ADR-NNN Amendment DATE" in code, tests
  or tasks resolves only through git. TASK-0080 should rewrite those references.
