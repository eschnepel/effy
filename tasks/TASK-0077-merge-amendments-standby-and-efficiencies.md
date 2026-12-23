# Task: Merge amendments: standby power and battery efficiencies

- **Status:** todo — pending Gate 1
- **Capability:** none (cross-cutting maintenance; human request 2026-12-23)
- **Related ADRs:** ADR-018, ADR-023
- **Dependencies:** TASK-0074-adr-amendment-merge-rule
- **Gate:** pending; drafted 2026-12-23, not yet reviewed

## Goal

The standby machine and the efficiency machines each read as one current text.

## Scope

| ADR | What to merge |
| -- | -- |
| 018 | 6 amendments (about 40 % of the file) |
| 023 | 1 amendment (the PV noise switch) |

## Acceptance Criteria

- Given each ADR of the table, then it meets the acceptance criteria of
  TASK-0074.
- Given behaviour that depends on the "Deduct the PV noise" switch, then the
  section states both cases side by side.
- Given ADR-023, then its statements about published attributes and the loss
  model agree with ADR-030 or point to it.
