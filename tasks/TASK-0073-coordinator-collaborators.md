# Task: Deepen the coordinator: collaborators behind one interface

- **Status:** done (2026-12-25, Lead Agent)
- **Capability:** none (cross-cutting maintenance; human request 2026-12-23)
- **Related ADRs:** ADR-000 §3 and §5, ADR-006, ADR-011, ADR-030
- **Dependencies:** TASK-0068-shared-test-harness
- **Gate:** the design below was approved by the human on 2026-12-25 ("Agreed"),
  with its two proposals: the coordinator forwards, and eight modules.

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

## Design (proposed and approved 2026-12-25)

Sizes are today's method lines. The package is `coordinator/`, so imports stay.

| Module | Class | Owns | Public interface for the others | Lines |
| -- | -- | -- | -- | -- |
| `__init__` | `EffyCoordinator` | role IDs, the recorder lock, clock, the order of a slot job and a history run | what entities call today (forwarded) | 560 |
| `publication` | `Publication` | state-push subscribers, published descriptors, recalculated-from | `subscribe*`, `register_published`, `published_descriptors`, `set_recalculated_from`, `notify_updated` | 130 |
| `trigger` | `SlotTrigger` | recorder event, timer, probe, watchdog, the slot-job task | `setup()`, `shutdown()` | 65 + `_async_slot_job` |
| `estimates` | `Estimates` | standby, efficiency, battery, SoC limits, recovery | `update(now)`, `rebuild()`, `recover(now, again=False)`, `restore_*`, `subscribe_*`, `standby_state`, `efficiency_state`, `battery_state`, `notify_efficiency()`, `burst_slots(...)` | 430 |
| `loss` | `Loss` | loss state and store, publication, offset scoring | `load()`, `update(now)`, `rebuild()`, `score_offsets()`, `levels_changed()`, `subscribe_loss`, `efficiency_reading`, `loss_published` | 270 |
| `noise` | `Noise` | levels, learning, noise-deducted history and live push, hour rewrite | `learn(...)`, `update(now, slot)`, `rewrite_hour(slot, values)`, `levels` | 190 |
| `integrals` | `Integrals` | delta integrals, midnight timer | `restore`, `subscribe`, `hand_over`, `skip()`, `book(deltas)`, `schedule_midnight()` | 90 |
| `export` | `DebugExporter` | pending export, rebuild summary | `begin()`, `hook`, `note(name, state)`, `write()` | 75 |

Dependencies point one way: `Publication`, `Integrals`, `DebugExporter` ←
`Estimates` ← `Loss` ← `Noise`; `SlotTrigger` gets the slot job as a callback.
No collaborator imports the facade.

### Where today's code crosses these lines

| Today | Proposed |
| -- | -- |
| Loss notifies the efficiency subscribers itself | `Estimates.notify_efficiency()` |
| Noise sets `_loss_publish_due` and `_offsets.due` | `Loss.levels_changed()` |
| The history run sets `_estimates_recovered = False` | `Estimates.recover(now, again=True)` |
| The history run writes `_pending_export` and `_rebuild_summary` | methods of `DebugExporter` |
| The facade and the trigger both write `_slot_job_*` | `_async_slot_job` moves into `SlotTrigger` |
| Loss and noise call `_async_burst_slots` | public `Estimates.burst_slots`, given the noise levels |
| `Estimates` reads the noise levels, though `Noise` sits above it | the levels are passed in as arguments |

### Test seams

`EffyCoordinator(hass, entry, *, clock=None, probe_interval=PROBE_INTERVAL, max_probes=MAX_PROBES)`
and `Estimates.preset(standby=…)` replace the 60, 14 and 12 assignments to
`_now`, `_probe_interval` and `_standby_state`.

### Decisions for the human

1. **Forwarding.** The entities keep their calls, so the facade gets about 35
   one-line forwards. Proposed: accept them. Alternative: entities call
   `coordinator.estimates.…`, which drops the forwards but changes the sensors
   and the first acceptance criterion.
1. **Eight modules or fewer.** `export` and `integrals` are small. Proposed:
   keep them apart, as each owns its own state.

## Consumed Interfaces

- `tests/harness/loader.py` (→ task: TASK-0068-shared-test-harness)

## Delivered Artifacts

- `custom_components/effy/coordinator/{__init__,roles,publication,trigger,integrals,export,estimates,loss,noise}.py`
- `EffyCoordinator(hass, entry, *, clock=None, probe_interval=…, max_probes=…)`,
  public attributes `clock`, `roles`, `publication`, `trigger`, `integrals`,
  `export`, `estimates`, `loss`, `noise`
- `Estimates.preset(standby=, efficiency=, battery=)`, `Noise.preset(learned)`
- `tests/harness/loader.py` → `set_in_package(package, name, value)`
- `tests/test_coordinator_boundaries.py`, ADR-000 §3
- External dependencies added: none

## Comments

Where the code differs from the approved table:

- `Estimates` and `Loss` have one update and one rebuild per machine, not one of
  each: the history run rebuilds the loss fit between standby and efficiency,
  and the slot job's order had to stay.
- Values read across a boundary (noise levels, standby and efficiency state)
  come through a read-only property over the owner's public accessor, instead of
  as arguments, so the method bodies did not change.
- `roles.py` is a ninth module: the sensor role IDs that several classes share.
- The facade is about 900 lines: it keeps the history run, the formula
  recalculation, the slot job's steps and the forwards.

Checked on Home Assistant 2026.3.4 and 2026.12.3 against the code before this
task: an installation restarted on the new code has the same entities, states,
attributes and restored values (only `restored_at` differs). Fresh installs run
side by side differ only slightly in live-derived numbers (under 0.01 %),
consistent with the two processes reading their inputs at different
milliseconds. Unload releases all 41 entity callbacks.

In the tests, private access moved to the owning collaborator. Writes of the
time, the probe interval and preset estimates go through the seams. A one-off
run that rejected writes to unknown attributes found none left.
