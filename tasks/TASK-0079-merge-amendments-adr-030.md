# Task: Merge amendments: ADR-030 (PV noise, loss fit, offset scoring)

- **Status:** todo — pending Gate 1
- **Capability:** none (cross-cutting maintenance; human request 2026-12-23)
- **Related ADRs:** ADR-030
- **Dependencies:** TASK-0074-adr-amendment-merge-rule
- **Gate:** pending; drafted 2026-12-23, not yet reviewed

## Goal

Decisions 5 and 6 state the two-stage loss fit and the offset scoring in force,
without reading six amendments behind them.

## Acceptance Criteria

- Given ADR-030, then it meets the acceptance criteria of TASK-0074.
- Given what the two-stage fit replaced (for example a constant loss for PV),
  then no section still states it as in force.
- Given "Open questions" and "Not shown by the evidence", then a question a
  later amendment answered is gone from them.
- Given the file is still very long, then the writer proposes (does not perform)
  a split into two ADRs: noise levels and series; loss fit and scoring. ADR
  numbers are referenced from code, so that needs the human.

## Evidence

963 lines; the six amendments are about 40 % of the text, one of them
(2026-12-21) about 230 lines.
