# Task: An abstract Effy entity, then one sensor module per entity family

- **Status:** todo — pending Gate 1
- **Capability:** none (cross-cutting maintenance; human request 2026-12-23)
- **Related ADRs:** ADR-000 §2 and §3, ADR-016, ADR-021
- **Dependencies:** TASK-0068-shared-test-harness
- **Gate:** pending; drafted 2026-12-23 from the split survey, not yet reviewed

## Goal

First, what every Effy sensor does the same way is in an abstract base class
(`EffyEntity`). Then `sensor/` is a platform package.

1. Base class: device info, the fixed `entity_id` with its ignoring setter,
   `unique_id`, and releasing subscriptions on removal (Home Assistant's
   `async_on_remove` may be enough for that). A second base for the three
   sensors that only mirror a pushed slot value. One class replaces the four
   identical `_...ExtraData` classes.
1. Package: `__init__` (setup, entity builders, registry cleanup), `base`,
   `series`, `integrals`, `estimates` (standby, efficiencies, battery,
   roundtrip), `diagnostics` (recalculated-from, loss fit).

## Acceptance Criteria

- Given any Effy sensor class, then it defines neither `device_info` nor an
  `entity_id` setter of its own.
- Given an existing installation, then every entity ID, unique ID, state,
  attribute, restored value and published descriptor is unchanged.
- Given an entity that is removed, then all of its subscriptions are released.
- Given Home Assistant, then it loads `sensor` as a platform package; this and
  the abstract base beside `Entity`'s metaclass are confirmed on the minimum
  Home Assistant version, not only against the stubs.
- Given the full suite and pre-commit, then both are green; `mypy.ini` covers
  the package's modules.

## Evidence

- 2746 lines, 16 entity classes.
- Identical bodies: `entity_id` and `device_info` in 15 classes, `unique_id` in
  7, `async_will_remove_from_hass` in 5 (and near-identical in the rest),
  `__init__` and `_on_updated` in the 3 push sensors, `__init__` and `as_dict`
  in the 4 extra-data classes.
