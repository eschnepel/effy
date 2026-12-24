"""Moved from ``test_sensor_setup.py``."""

from __future__ import annotations
from types import SimpleNamespace
from typing import Any
from tests.support import role_options
from tests.harness.published_sensors import _Coordinator
from tests.harness.standby_sensor import _sensor

__all__ = [
    "ENERGY",
    "POWER",
    "_Platform",
    "_SetupCoordinator",
    "_SetupEntry",
    "_Tracker",
    "_event",
    "_kinds",
    "_state",
]

ENERGY = {"state_class": "total_increasing", "unit_of_measurement": "kWh"}
POWER = {"state_class": "measurement", "unit_of_measurement": "W"}


def _state(attributes: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(state="1.0", attributes=attributes)


class _SetupCoordinator(_Coordinator):
    def __init__(self) -> None:
        super().__init__()
        self.standby_enabled = False
        self.battery_enabled = False
        self.grid_import_id = None
        self.charge_id = None
        self.discharge_id = None
        self.grid_export_id = None
        self.eps_id: str | None = None
        self.refreshes = 0

    def force_refresh(self) -> None:
        self.refreshes += 1


class _SetupEntry:
    entry_id = "entry1"

    def __init__(self, pv: list[str], out: list[str]) -> None:
        self.options: dict[str, Any] = role_options(pv, (), out)
        self.unloads: list[Any] = []

    def async_on_unload(self, callback: Any) -> None:
        self.unloads.append(callback)


class _Platform:
    """hass, the coordinator behind it, and what the platform added."""

    def __init__(self, entry: _SetupEntry, states: dict[str, Any]) -> None:
        self.entry = entry
        self.states = states
        self.coordinator = _SetupCoordinator()
        self.hass = SimpleNamespace(
            data={_sensor.DOMAIN: {entry.entry_id: self.coordinator}},
            states=SimpleNamespace(get=states.get),
        )
        self.added: list[list[Any]] = []
        self.add_kwargs: list[dict[str, Any]] = []

    def add_entities(self, entities: list[Any], **kwargs: Any) -> None:
        self.added.append(list(entities))
        self.add_kwargs.append(kwargs)

    async def setup(self) -> None:
        await _sensor.async_setup_entry(self.hass, self.entry, self.add_entities)


def _kinds(entities: list[Any]) -> list[tuple[str, str | None]]:
    return [(type(e).__name__, getattr(e, "_source_entity_id", None)) for e in entities]


class _Tracker:
    """Stands in for ``async_track_state_change_event``."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, list[str], Any]] = []
        self.unsubscribed = 0

    def __call__(self, hass: Any, entity_ids: list[str], callback: Any) -> Any:
        self.calls.append((hass, list(entity_ids), callback))

        def unsub() -> None:
            self.unsubscribed += 1

        return unsub


def _event(entity_id: str, new_state: Any) -> Any:
    return SimpleNamespace(data={"entity_id": entity_id, "new_state": new_state})
