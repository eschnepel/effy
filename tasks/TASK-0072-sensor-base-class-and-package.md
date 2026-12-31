# Task: An abstract Effy entity, then one sensor module per entity family

- **Status:** done (2026-12-25, Lead Agent)
- **Capability:** none (cross-cutting maintenance; human request 2026-12-23)
- **Related ADRs:** ADR-000 §2 and §3, ADR-016, ADR-021
- **Dependencies:** TASK-0068-shared-test-harness
- **Gate:** released by the maintainer's "Continue", which named Home Assistant
  2026.12.3 as the current version.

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

## Consumed Interfaces

- `tests/harness/loader.py` (→ task: TASK-0068-shared-test-harness)

## Delivered Artifacts

- `custom_components/effy/sensor/{__init__,base,series,integrals,estimates,diagnostics}.py`
- `sensor/base.py` → `EffyEntity` (abstract `_async_attach`,
  `_release_on_removal`), `EffyExtraData`
- `sensor/series.py` → `EffyPushSensor`
- `tests/harness/loader.py` → `patch_package(monkeypatch, package, name, value)`
- `tests/test_sensor_base.py`, `mypy.ini`, ADR-000 §3
- External dependencies added: none

## Comments

Checked on real Home Assistant 2026.3.4 (minimum, `hacs.json` says 2026.3) and
2026.12.3 (current), with a recorder and three days of synthetic states:

- Both load `sensor` as a package. An installation created by the previous code
  and restarted on the new code has the same 33 entities: IDs, unique IDs,
  registry data, states, attributes and restored values. Only `restored_at`
  differs, being the time of the restart. Efficiency and battery restore data
  were edited to non-zero values before the restart.
- Unload releases all 41 callbacks the coordinator holds for entities.
- Not covered by real values: `eps`, `eps_smoothed`, `loss_fit`,
  `battery_capacity_calculated` (no value in the synthetic data).

`EffyEntity` comes before `RestoreEntity` in the bases, so that its
`async_added_to_hass` is the one that runs.
