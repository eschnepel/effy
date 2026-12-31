"""The abstract Effy entity and what several sensor families share."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity
from ..catalog import (
    EffyDescriptor,
    describe_source_series,
)
from ..const import (
    HOUSEHOLD_CONSUMPTION_UNIQUE_ID_SUFFIX,
    CONF_MAX_HISTORY_DAYS,
    DEFAULT_MAX_HISTORY_DAYS,
    DOMAIN,
    PV_SHARE_UNIQUE_ID_SUFFIX,
    PV_SUM_UNIQUE_ID_SUFFIX,
    POWER_FAMILY_UNITS,
)
from ..coordinator import EffyCoordinator
from ..effy_exports import (
    EffySeries,
)
from ..inputs import household_import_is_signed


def standby_unique_id(entry: ConfigEntry) -> str:
    """Unique ID of the standby power sensor of one config entry."""
    return f"{entry.entry_id}_standby_power"


def pv_share_unique_id(entry: ConfigEntry) -> str:
    """The unique ID of the PV share now sensor (ADR-027 amendment 2026-11-09)."""
    return f"{entry.entry_id}_{PV_SHARE_UNIQUE_ID_SUFFIX}"


def household_consumption_unique_id(entry: ConfigEntry) -> str:
    """Unique ID of the Household consumption now sensor of one config entry (ADR-029)."""
    return f"{entry.entry_id}_{HOUSEHOLD_CONSUMPTION_UNIQUE_ID_SUFFIX}"


def pv_sum_unique_id(entry: ConfigEntry) -> str:
    """Unique ID of the Effective PV Sum now sensor of one config entry."""
    return f"{entry.entry_id}_{PV_SUM_UNIQUE_ID_SUFFIX}"


def _series_device_class(
    hass: HomeAssistant, source_entity_id: str, additional: bool
) -> SensorDeviceClass | None:
    """The device class of a derived power or smoothed entity.

    POWER, except for an additional sensor (ADR-028) whose unit is not W, kW, Wh or kWh: its
    series is in that unit (or a rate of it), and Home Assistant refuses a unit that does not
    fit the class. A source without a unit counts as W, as everywhere else in Effy.
    """
    if not additional:
        return SensorDeviceClass.POWER
    state = hass.states.get(source_entity_id)
    unit = state.attributes.get("unit_of_measurement", "W") if state else "W"
    return SensorDeviceClass.POWER if unit in POWER_FAMILY_UNITS else None


def _device_info(entry: ConfigEntry) -> DeviceInfo:
    """Shared device grouping for every Effy entity."""
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name="Effy",
        manufacturer="Effy",
        model="PV Loss Distributor",
    )


# Home Assistant's STATE_UNKNOWN / STATE_UNAVAILABLE: a last state with either one is
# not restored (ADR-021 §6).
_NO_STATE = frozenset({"unknown", "unavailable"})


async def _async_restore_measurement(
    entity: RestoreEntity,
) -> tuple[float | None, str | None, dict[str, Any]]:
    """The last state of a numeric Effy sensor: value, unit and attributes.

    A missing last state, or one that was ``unknown``, ``unavailable`` or not a
    number, restores nothing (ADR-021 §6): ``(None, None, {})``.
    """
    last = await entity.async_get_last_state()
    if last is None or last.state in _NO_STATE:
        return None, None, {}
    try:
        value = float(last.state)
    except (TypeError, ValueError):
        return None, None, {}
    unit = last.attributes.get("unit_of_measurement")
    return value, unit if isinstance(unit, str) else None, dict(last.attributes)


def _max_history_days(entry: ConfigEntry) -> int:
    """The configured history days, as published (ADR-021)."""
    return int(entry.options.get(CONF_MAX_HISTORY_DAYS, DEFAULT_MAX_HISTORY_DAYS))


def _source_descriptor(
    entry: ConfigEntry,
    coordinator: EffyCoordinator,
    entity_id: str,
    series: EffySeries,
    source_entity_id: str,
) -> EffyDescriptor:
    """The published description of an Effy sensor that is a series of a source."""
    return describe_source_series(
        entity_id,
        series,
        source_entity_id,
        pv_input_ids=coordinator.pv_input_ids,
        grid_import_id=coordinator.grid_import_id,
        discharge_id=coordinator.discharge_id,
        charge_id=coordinator.charge_id,
        grid_export_id=coordinator.grid_export_id,
        eps_id=coordinator.eps_id,
        additional_ids=coordinator.additional_ids,
        household_import_id=coordinator.household_import_id,
        household_export_id=coordinator.household_export_id,
        household_import_signed=household_import_is_signed(entry.options),
    )


class EffyEntity(SensorEntity, ABC):  # type: ignore[misc]
    """What every Effy sensor does the same way.

    A subclass sets ``_entry``, ``_attr_unique_id`` and ``_fixed_entity_id`` in its
    ``__init__``, and restores and subscribes in ``_async_attach``. What it registers
    there with ``_release_on_removal`` is released when the entity is removed.
    """

    _entry: ConfigEntry
    _fixed_entity_id: str

    def __init__(self) -> None:
        self._releases: list[Callable[[], None]] = []

    @property
    def unique_id(self) -> str:
        return self._attr_unique_id or ""

    @property
    def entity_id(self) -> str:
        return self._fixed_entity_id

    @entity_id.setter
    def entity_id(self, value: str) -> None:
        pass  # the ID is fixed: what Home Assistant suggests is ignored

    @property
    def device_info(self) -> DeviceInfo:
        return _device_info(self._entry)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        await self._async_attach()

    @abstractmethod
    async def _async_attach(self) -> None:
        """Restore what the entity keeps, then subscribe."""

    def _release_on_removal(self, release: Callable[[], None]) -> None:
        self._releases.append(release)

    async def async_will_remove_from_hass(self) -> None:
        releases, self._releases = self._releases, []
        for release in releases:
            release()


class EffyExtraData(ExtraStoredData):  # type: ignore[misc]
    """Restore data kept beside the state: a plain dictionary."""

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def as_dict(self) -> dict[str, Any]:
        return dict(self._data)
