# Task: A rule for merging ADR amendments, proven on ADR-000

- **Status:** todo — pending Gate 1
- **Capability:** none (cross-cutting maintenance; human request 2026-12-23)
- **Related ADRs:** ADR-000 §7 and its two Amendments
- **Dependencies:** none
- **Gate:** pending; rule 6 decided 2026-12-23, the rest of the rule below is a
  proposal to confirm or change

## Goal

One written rule says how an ADR with amendments becomes one current text.
ADR-000 is merged by that rule as the example the other merge tasks (TASK-0075
to TASK-0079) follow.

## Proposed rule

1. The main text states the decision in force, in the section it belongs to.
   Replaced statements are removed; git keeps them.
1. Each ADR ends with a `## History` table: date, sections changed, reason in
   one line, decided by. A reference "ADR-NNN Amendment DATE" resolves through
   it.
1. A decision the human has not confirmed stays marked so, in the text and in
   the table. A merge confirms nothing.
1. Measurements and rejected options that justify a decision are kept.
1. The merge changes no decision. A contradiction found on the way is reported,
   not resolved by the writer.
1. From now on a change edits the main text; no more appended amendments
   (decided). It also adds a History row, if rule 2 stands.

## Acceptance Criteria

- Given ADR-000, then it has no `## Amendment` section, §3 shows one module
  diagram, and its History table lists both amendments with "not yet confirmed"
  where that applied.
- Given §7, then it states the rule, so amendments do not pile up again.
- Given every statement of a removed amendment, then a reviewer finds it in the
  new text or a later one replaced it.
- pre-commit is green.

## Decisions of the human

- 2026-12-23: the main text is edited (rule 6).

Open: the History table of rule 2, or no trace beyond git?

## Evidence

23 ADRs hold 72 `## Amendment` headings (one of them, in ADR-027, only lists
amendments of other ADRs). The code and tests mention "Amendment" over 130
times.
