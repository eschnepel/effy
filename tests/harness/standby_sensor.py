"""Moved from ``test_standby_sensor.py``."""

from __future__ import annotations
import sys
from types import ModuleType, SimpleNamespace
from typing import Any
from tests.harness.loader import load, new_package

__all__ = ["_Entry", "_Registry", "_calc", "_registry", "_sensor"]
_PKG = "effy_sensor_under_test"


class _Stub:
    """Base for the entity stubs: records the state writes."""

    writes = 0

    def async_write_ha_state(self) -> None:
        self.writes += 1


class _SensorEntity(_Stub):
    async def async_added_to_hass(self) -> None:  # every Home Assistant entity has it
        return None


class _RestoreEntity(_Stub):
    restored: dict[str, Any] | None = None

    async def async_added_to_hass(self) -> None:
        return None

    last_state: Any = None

    async def async_get_last_state(self) -> Any:
        return self.last_state

    async def async_get_last_extra_data(self) -> Any:
        if self.restored is None:
            return None
        data = self.restored
        return type("Restored", (), {"as_dict": lambda _self: dict(data)})()


class _Registry:
    def __init__(self, known: dict[tuple[str, str, str], str]) -> None:
        self.known = known
        self.removed: list[str] = []

    def async_get_entity_id(self, domain: str, platform: str, unique_id: str) -> str | None:
        return self.known.get((domain, platform, unique_id))

    def async_remove(self, entity_id: str) -> None:
        self.removed.append(entity_id)

    def entries(self, _entry_id: str) -> list[Any]:
        """What ``er.async_entries_for_config_entry`` lists: every known entity."""
        return [
            SimpleNamespace(domain=domain, platform=platform, unique_id=unique_id, entity_id=eid)
            for (domain, platform, unique_id), eid in self.known.items()
        ]


_registry: list[_Registry] = [_Registry({})]


def _load() -> tuple[ModuleType, ModuleType]:
    stub_names = [
        "homeassistant",
        "homeassistant.core",
        "homeassistant.util",
        "homeassistant.config_entries",
        "homeassistant.components",
        "homeassistant.components.sensor",
        "homeassistant.helpers",
        "homeassistant.helpers.entity",
        "homeassistant.helpers.entity_platform",
        "homeassistant.helpers.entity_registry",
        "homeassistant.helpers.event",
        "homeassistant.helpers.restore_state",
    ]
    module_names = [
        f"{_PKG}.{n}"
        for n in (
            "const",
            "effy_exports",
            "inputs",
            "catalog",
            "calculation",
            "delta_integrals",
            "sensor_utils",
            "coordinator",
            "sensor",
        )
    ]
    touched = [*stub_names, _PKG, *module_names]
    saved = {name: sys.modules.get(name) for name in touched}

    def stub(name: str, **attrs: Any) -> None:
        mod = ModuleType(name)
        for key, value in attrs.items():
            setattr(mod, key, value)
        sys.modules[name] = mod

    class _DeviceClass:
        POWER = "power"
        ENERGY = "energy"
        TIMESTAMP = "timestamp"
        ENERGY_STORAGE = "energy_storage"

    class _StateClass:
        TOTAL_INCREASING = "total_increasing"
        TOTAL = "total"
        MEASUREMENT = "measurement"

    try:
        stub("homeassistant")
        stub("homeassistant.core", HomeAssistant=object, callback=lambda f: f)
        stub("homeassistant.util", slugify=lambda s: s.lower().replace(".", "_"))
        stub("homeassistant.config_entries", ConfigEntry=object)
        stub("homeassistant.components")
        stub(
            "homeassistant.components.sensor",
            SensorDeviceClass=_DeviceClass,
            SensorEntity=_SensorEntity,
            SensorStateClass=_StateClass,
        )
        stub("homeassistant.helpers")
        stub(
            "homeassistant.helpers.entity",
            DeviceInfo=dict,
            EntityCategory=type("EntityCategory", (), {"DIAGNOSTIC": "diagnostic"}),
        )
        stub("homeassistant.helpers.entity_platform", AddEntitiesCallback=object)
        stub(
            "homeassistant.helpers.entity_registry",
            async_get=lambda _hass: _registry[0],
            async_entries_for_config_entry=lambda registry, entry_id: registry.entries(entry_id),
        )
        sys.modules["homeassistant.helpers"].entity_registry = sys.modules[  # type: ignore[attr-defined]
            "homeassistant.helpers.entity_registry"
        ]
        stub(
            "homeassistant.helpers.event",
            async_track_state_change_event=lambda *a, **k: lambda: None,
        )
        stub(
            "homeassistant.helpers.restore_state",
            ExtraStoredData=object,
            RestoreEntity=_RestoreEntity,
        )

        pkg = new_package(_PKG)

        fake_coordinator = ModuleType(f"{_PKG}.coordinator")
        fake_coordinator.EffyCoordinator = object  # type: ignore[attr-defined]
        fake_coordinator.__package__ = _PKG
        sys.modules[f"{_PKG}.coordinator"] = fake_coordinator
        pkg.coordinator = fake_coordinator  # type: ignore[attr-defined]

        loaded: dict[str, ModuleType] = {}
        for name in (
            "const",
            "effy_exports",
            "inputs",
            "catalog",
            "calculation",
            "delta_integrals",
            "sensor_utils",
            "sensor",
        ):
            mod = load(_PKG, name)
            loaded[name] = mod
    finally:
        for name, previous in saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
    return loaded["sensor"], loaded["calculation"]


_sensor, _calc = _load()


class _Entry:
    entry_id = "entry1"

    def __init__(self) -> None:
        # read by the published description of a household import (signed or not, ADR-029)
        self.options: dict[str, Any] = {}
