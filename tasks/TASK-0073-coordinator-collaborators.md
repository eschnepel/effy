# Task: Deepen the coordinator: collaborators behind one interface

- **Status:** todo — pending Gate 1
- **Capability:** none (cross-cutting maintenance; human request 2026-12-23)
- **Related ADRs:** ADR-000 §3 and §5, ADR-006, ADR-011, ADR-030
- **Dependencies:** TASK-0068-shared-test-harness
- **Gate:** pending; the cut and each collaborator's interface are to be
  reviewed by the human before code moves

## Goal

`EffyCoordinator` keeps the interface the entities use and hands the work to
collaborators that own their state. Composition, not an abstract base class or
mixins: mixins would spread the same shared `self` over several files.

## Proposed collaborators

| Collaborator | Owns |
| -- | -- |
| publication | subscribers, published descriptors, recalculated-from, state pushes |
| slot trigger | recorder event, timer, probe, watchdog, midnight |
| estimates | standby, efficiency, battery, SoC limits, restore and recovery |
| loss | loss state and store, publication, offset scoring |
| noise | levels, learning, noise-deducted history and live push |
| delta integrals | restore, hand-over, formula recalculation |
| rebuild | history button run, per-estimate rebuilds, debug export |

## Acceptance Criteria

- Given an entity, then it calls the same coordinator members as today.
- Given any collaborator, then no other one reads or writes its private state.
- Given the recorder-job lock, then one owner holds it and the order of the
  steps of a slot job and of a history run is unchanged.
- Given a test that needs time, probe interval or a preset estimate, then it
  passes it through a seam instead of assigning a private attribute.
- Given the full suite and pre-commit, then both are green.

## Evidence

- 2296 lines, one class with 99 methods; `_async_recalculate_recent_and_report`
  calls 17 of them.
- The methods cluster by the state they use (noise, loss, estimates,
  subscribers, timer).
- Tests assign `_now` 60 times, `_probe_interval` 14 and `_standby_state` 11.
  This is the riskiest split of the Python group; do it last.
