"""Standby power, efficiencies and battery sensors."""

from __future__ import annotations

from typing import Any
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.restore_state import RestoreEntity
from ..calculation import (
    DrainState,
    EffEstimate,
    EfficiencyReading,
    EFF_BASIS_LOSS_FIT,
    RunState,
    BatteryState,
    band_fit,
    band_label,
    drain_restore_data,
    run_restore_data,
    battery_restore_data,
)
from ..catalog import (
    describe_capacity,
    describe_efficiency,
    describe_standby,
)
from ..const import (
    BATTERY_CAPACITY_KEY,
    BATTERY_EFFICIENCY_KEY,
    CHARGE_EFFICIENCY_KEY,
    DISCHARGE_EFFICIENCY_KEY,
    ROUNDTRIP_EFFICIENCY_KEY,
)
from ..coordinator import EffyCoordinator
from ..effy_exports import (
    EFFY_BATTERY_CAPACITY_ENTITY_ID,
    EFFY_BATTERY_EFFICIENCY_ENTITY_ID,
    EFFY_CHARGE_EFFICIENCY_ENTITY_ID,
    EFFY_DISCHARGE_EFFICIENCY_ENTITY_ID,
    EFFY_ROUNDTRIP_EFFICIENCY_ENTITY_ID,
    EFFY_SERIES_BATTERY,
    EFFY_SERIES_CHARGE,
    EFFY_SERIES_DISCHARGE,
    EFFY_SERIES_ROUNDTRIP,
    EFFY_STANDBY_POWER_ENTITY_ID,
    EffySeries,
)
from .base import (
    EffyEntity,
    EffyExtraData,
    standby_unique_id,
)


class EffyStandbyPowerSensor(EffyEntity, RestoreEntity):  # type: ignore[misc]
    """The battery system's standby power in W (ADR-018 §5).

    The state is the coordinator's 5 % average over the counted drain intervals,
    rounded to 0.1 W; the entity is *unavailable* (not unknown) until the first
    interval has counted, so a consumer never reads an invented number. It is
    recorded like every Effy sensor (ADR-020): state history and, with state
    class measurement, long-term statistics. The unrounded estimate and the
    machine's aggregates survive a restart as extra restore data; the
    coordinator rebuilds the rest by replay (``restore_standby``).
    """

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "W"
    _attr_name = "Standby power"

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: EffyCoordinator,
    ) -> None:
        super().__init__()
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._attr_unique_id = standby_unique_id(entry)
        self._drain: DrainState | None = None
        self._fixed_entity_id = EFFY_STANDBY_POWER_ENTITY_ID

    @property
    def available(self) -> bool:
        return self._drain is not None and self._drain.estimate is not None

    @property
    def native_value(self) -> float | None:
        if self._drain is None or self._drain.estimate is None:
            return None
        return round(self._drain.estimate, 1)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Provenance of the estimate (ADR-018 §5)."""
        drain = self._drain
        if drain is None or drain.estimate is None:
            return None
        processed = drain.last_slot or drain.suppress_until
        return {
            "last_counted_value": round(drain.last_value, 3)
            if drain.last_value is not None
            else None,
            "last_drain_interval_end": drain.last_end.isoformat() if drain.last_end else None,
            "drain_source": drain.last_source,
            "counted_intervals": drain.count,
            "first_processed_slot": drain.first_slot.isoformat() if drain.first_slot else None,
            "last_processed_slot": processed.isoformat() if processed else None,
        }

    @property
    def extra_restore_state_data(self) -> EffyExtraData | None:
        if self._drain is None:
            return None
        return EffyExtraData(drain_restore_data(self._drain))

    async def _async_attach(self) -> None:
        """Restore, then hand the coordinator the restored aggregates and subscribe.

        The coordinator feeds its machine only after this ran, so the first
        replay starts from the restored estimate instead of counting twice. The
        replay itself happens later inside a slot job: nothing here waits for the
        recorder, so Home Assistant's startup is never blocked (ADR-018 §6).
        """
        last = await self.async_get_last_extra_data()
        self._drain = self._coordinator.restore_standby(last.as_dict() if last else None)
        self._release_on_removal(self._coordinator.subscribe_standby(self._on_standby))
        self._release_on_removal(
            self._coordinator.register_published(describe_standby(self.entity_id))
        )

    @callback  # type: ignore[untyped-decorator]
    def _on_standby(self, state: DrainState) -> None:
        """The machine moved on after a slot job: take its state and publish it."""
        self._drain = state
        self.async_write_ha_state()


# What distinguishes the two efficiency sensors: (entity ID, unique ID key, published series,
# name). The machine's kinds are ``charging`` and ``discharging`` (calculation.py); the unique
# ID is the entry ID and the key, like ``{entry_id}_standby_power``.
_EFFICIENCY_KINDS: dict[str, tuple[str, str, EffySeries, str]] = {
    "charging": (
        EFFY_CHARGE_EFFICIENCY_ENTITY_ID,
        CHARGE_EFFICIENCY_KEY,
        EFFY_SERIES_CHARGE,
        "Charge efficiency",
    ),
    "discharging": (
        EFFY_DISCHARGE_EFFICIENCY_ENTITY_ID,
        DISCHARGE_EFFICIENCY_KEY,
        EFFY_SERIES_DISCHARGE,
        "Discharge efficiency",
    ),
}


def _efficiency_unique_id(entry: ConfigEntry, kind: str) -> str:
    return f"{entry.entry_id}_{_EFFICIENCY_KINDS[kind][1]}"


class EffyEfficiencySensor(EffyEntity, RestoreEntity):  # type: ignore[misc]
    """The charge or the discharge efficiency of the battery system in % (ADR-023 §2).

    The state is the coordinator's decayed estimate on a 0 to 100 scale, rounded to
    0.1, never capped. The entity is *unavailable* (not unknown) until the machine has
    its first measurement and until the standby power sensor has its first value (no
    invented default, ADR-018). Recorded like the standby sensor (ADR-020): state class
    measurement, the recorder compiles ``mean``, ``min`` and ``max``; Effy writes no
    statistics for it. Every efficiency sensor stores the whole machine dump; the
    coordinator takes the later one when two sensors restore (``restore_efficiency``).
    """

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "%"

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: EffyCoordinator,
        kind: str,
    ) -> None:
        super().__init__()
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._kind = kind
        self._entity_id, _key, self._series, self._attr_name = _EFFICIENCY_KINDS[kind]
        self._attr_unique_id = _efficiency_unique_id(entry, kind)
        self._machine: RunState | None = None
        self._fixed_entity_id = self._entity_id

    def _estimate(self) -> EffEstimate | None:
        if self._machine is None:
            return None
        return self._machine.charge if self._kind == "charging" else self._machine.discharge

    def _reading(self) -> EfficiencyReading:
        return self._coordinator.efficiency_reading(self._kind, self._machine)

    @property
    def available(self) -> bool:
        standby = self._coordinator.standby_state
        return (
            self._reading().value is not None
            and standby is not None
            and standby.estimate is not None
        )

    @property
    def native_value(self) -> float | None:
        value = self._reading().value
        if value is None:
            return None
        return round(value * 100.0, 1)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Provenance of the estimate (ADR-023 §2); the values are on the state's scale. ``basis``
        says where the state comes from: ``measured`` (the pure runs the other attributes
        describe) or, with the PV noise switch on, ``loss_fit`` (the product of the pinned stage 1
        loss factors ``loss_factors`` of the path, on ``loss_fit_slots`` slots; ADR-030 Amendment
        2026-12-21), then ``measured_value`` is the pure-run estimate for comparison."""
        reading = self._reading()
        estimate = self._estimate()
        if reading.value is None or self._machine is None:
            return None
        processed = self._machine.last_slot
        attributes: dict[str, Any] = {
            "basis": reading.basis,
            "last_counted_value": round(estimate.last_value * 100.0, 1)
            if estimate is not None and estimate.last_value is not None
            else None,
            "last_counted_end": estimate.last_end.isoformat()
            if estimate is not None and estimate.last_end
            else None,
            "counted_kwh": round(estimate.counted_kwh, 3) if estimate is not None else 0.0,
            "counted_runs": estimate.counted_runs if estimate is not None else 0,
            "first_processed_slot": self._machine.first_slot.isoformat()
            if self._machine.first_slot
            else None,
            "last_processed_slot": processed.isoformat() if processed else None,
        }
        if reading.basis == EFF_BASIS_LOSS_FIT:
            attributes["measured_value"] = (
                None if reading.measured is None else round(reading.measured * 100.0, 1)
            )
            attributes["loss_factors"] = {e: round(a, 4) for e, a in reading.factors.items()}
            attributes["loss_fit_slots"] = reading.slots
        return attributes

    @property
    def extra_restore_state_data(self) -> EffyExtraData | None:
        if self._machine is None:
            return None
        return EffyExtraData(run_restore_data(self._machine))

    async def _async_attach(self) -> None:
        """Restore, hand the coordinator the restored machine, subscribe and publish.

        The coordinator feeds its machine only after this ran, so the first catch-up
        starts from the restored state instead of counting twice. The catch-up itself
        happens later inside a slot job: nothing here waits for the recorder, so Home
        Assistant's startup is never blocked.
        """
        last = await self.async_get_last_extra_data()
        self._machine = self._coordinator.restore_efficiency(last.as_dict() if last else None)
        self._release_on_removal(self._coordinator.subscribe_efficiency(self._on_machine))
        # The standby sensor's first value makes this one available (ADR-023 §2).
        self._release_on_removal(self._coordinator.subscribe_standby(self._on_standby))
        self._release_on_removal(
            self._coordinator.register_published(describe_efficiency(self.entity_id, self._series))
        )

    @callback  # type: ignore[untyped-decorator]
    def _on_machine(self, state: RunState) -> None:
        """The machine moved on after a slot job: take its state and publish it."""
        self._machine = state
        self.async_write_ha_state()

    @callback  # type: ignore[untyped-decorator]
    def _on_standby(self, _state: DrainState) -> None:
        """The standby estimate changed: availability may have changed with it."""
        self.async_write_ha_state()


def _battery_efficiency_unique_id(entry: ConfigEntry) -> str:
    return f"{entry.entry_id}_{BATTERY_EFFICIENCY_KEY}"


def _battery_capacity_unique_id(entry: ConfigEntry) -> str:
    return f"{entry.entry_id}_{BATTERY_CAPACITY_KEY}"


def _roundtrip_efficiency_unique_id(entry: ConfigEntry) -> str:
    return f"{entry.entry_id}_{ROUNDTRIP_EFFICIENCY_KEY}"


class EffyBatteryEfficiencySensor(EffyEntity, RestoreEntity):  # type: ignore[misc]
    """Battery efficiency from the SoC bands; independent of standby."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_translation_key = BATTERY_EFFICIENCY_KEY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "%"

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: EffyCoordinator,
    ) -> None:
        super().__init__()
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._machine: BatteryState | None = coordinator.battery_state
        self._fixed_entity_id = EFFY_BATTERY_EFFICIENCY_ENTITY_ID

    @property
    def unique_id(self) -> str:
        return _battery_efficiency_unique_id(self._entry)

    @property
    def available(self) -> bool:
        return self._coordinator.battery_efficiency(self._machine) is not None

    @property
    def native_value(self) -> float | None:
        value = self._coordinator.battery_efficiency(self._machine)
        return None if value is None else round(value * 100.0, 1)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if not self.available or self._machine is None:
            return None
        return {
            "first_processed_slot": self._machine.first_slot.isoformat()
            if self._machine.first_slot
            else None,
            "last_processed_slot": self._machine.last_slot.isoformat()
            if self._machine.last_slot
            else None,
            "efficiency_per_band": {
                band_label(i): round(b.value * 100.0, 1) if b.value is not None else None
                for i, b in enumerate(self._machine.bands)
            },
            "counted_kwh_per_band": {
                band_label(i): round(b.counted_kwh, 3) for i, b in enumerate(self._machine.bands)
            },
            "episodes_per_band": {
                band_label(i): b.episodes for i, b in enumerate(self._machine.bands)
            },
        }

    @property
    def extra_restore_state_data(self) -> EffyExtraData | None:
        if self._machine is None:
            return None
        return EffyExtraData(
            {**battery_restore_data(self._machine), **self._coordinator.soc_limits_restore_data()}
        )

    async def _async_attach(self) -> None:
        last = await self.async_get_last_extra_data()
        self._machine = self._coordinator.restore_battery(last.as_dict() if last else None)
        self._release_on_removal(self._coordinator.subscribe_battery(self._on_battery))
        self._release_on_removal(self._coordinator.subscribe_soc_limits(self._on_soc_limits))
        self._release_on_removal(
            self._coordinator.register_published(
                describe_efficiency(self.entity_id, EFFY_SERIES_BATTERY)
            )
        )

    @callback  # type: ignore[untyped-decorator]
    def _on_soc_limits(self) -> None:
        """The BMS's min or max SoC changed: the bands that count changed with it."""
        self.async_write_ha_state()

    @callback  # type: ignore[untyped-decorator]
    def _on_battery(self, state: BatteryState) -> None:
        self._machine = state
        self.async_write_ha_state()


class EffyBatteryCapacitySensor(EffyEntity, RestoreEntity):  # type: ignore[misc]
    """The battery capacity the crossings of the SoC bands imply (ADR-023 decision 15).

    The mean of the rated capacities of the bands inside the BMS's minimum and maximum SoC,
    weighted by the kWh each moved; unavailable while no band there has one. Published like the
    battery efficiency, and part of no other calculation.
    """

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_translation_key = BATTERY_CAPACITY_KEY
    _attr_device_class = SensorDeviceClass.ENERGY_STORAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "kWh"
    _attr_suggested_display_precision = 2

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: EffyCoordinator,
    ) -> None:
        super().__init__()
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._machine: BatteryState | None = coordinator.battery_state
        self._fixed_entity_id = EFFY_BATTERY_CAPACITY_ENTITY_ID

    @property
    def unique_id(self) -> str:
        return _battery_capacity_unique_id(self._entry)

    @property
    def available(self) -> bool:
        return self._coordinator.battery_capacity(self._machine) is not None

    @property
    def native_value(self) -> float | None:
        result = self._coordinator.battery_capacity(self._machine)
        return None if result is None else round(result.capacity, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        result = self._coordinator.battery_capacity(self._machine)
        machine = self._machine
        if result is None or machine is None:
            return None

        def rounded(value: float | None, digits: int) -> float | None:
            return None if value is None else round(value, digits)

        fits = [band_fit(b) for b in machine.capacity]
        return {
            "first_processed_slot": machine.first_slot.isoformat() if machine.first_slot else None,
            "last_processed_slot": machine.last_slot.isoformat() if machine.last_slot else None,
            "capacity_per_band": {
                band_label(i): rounded(fit[0] if fit else None, 2) for i, fit in enumerate(fits)
            },
            "loss_per_kwh_per_band": {
                band_label(i): rounded(fit[1] * 100.0 if fit else None, 1)
                for i, fit in enumerate(fits)
            },
            "crossings_per_band": {
                band_label(i): {"rises": b.rises, "falls": b.falls}
                for i, b in enumerate(machine.capacity)
            },
            "counted_kwh_per_band": {
                band_label(i): round(b.counted_kwh, 3) for i, b in enumerate(machine.capacity)
            },
            "loss_per_kwh": rounded(None if result.loss is None else result.loss * 100.0, 1),
            "capacity_from_discharge": rounded(result.from_discharge, 2),
            "capacity_from_charge": rounded(result.from_charge, 2),
            "counted_crossings": result.crossings,
            "counted_kwh": round(result.counted_kwh, 3),
        }

    @property
    def extra_restore_state_data(self) -> EffyExtraData | None:
        if self._machine is None:
            return None
        return EffyExtraData(
            {**battery_restore_data(self._machine), **self._coordinator.soc_limits_restore_data()}
        )

    async def _async_attach(self) -> None:
        last = await self.async_get_last_extra_data()
        self._machine = self._coordinator.restore_battery(last.as_dict() if last else None)
        self._release_on_removal(self._coordinator.subscribe_battery(self._on_battery))
        self._release_on_removal(self._coordinator.subscribe_soc_limits(self._on_soc_limits))
        self._release_on_removal(
            self._coordinator.register_published(describe_capacity(self.entity_id))
        )

    @callback  # type: ignore[untyped-decorator]
    def _on_soc_limits(self) -> None:
        """The BMS's min or max SoC changed: the bands that count changed with it."""
        self.async_write_ha_state()

    @callback  # type: ignore[untyped-decorator]
    def _on_battery(self, state: BatteryState) -> None:
        self._machine = state
        self.async_write_ha_state()


class EffyRoundtripEfficiencySensor(EffyEntity, RestoreEntity):  # type: ignore[misc]
    """Product of the published charge, battery, and discharge efficiencies."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_translation_key = ROUNDTRIP_EFFICIENCY_KEY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "%"

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: EffyCoordinator,
    ) -> None:
        super().__init__()
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._run_machine: RunState | None = coordinator.efficiency_state
        self._battery_machine: BatteryState | None = coordinator.battery_state
        self._standby = coordinator.standby_state
        self._fixed_entity_id = EFFY_ROUNDTRIP_EFFICIENCY_ENTITY_ID

    @property
    def unique_id(self) -> str:
        return _roundtrip_efficiency_unique_id(self._entry)

    def _component_values(self) -> tuple[float, float, float] | None:
        run = self._run_machine
        battery = self._battery_machine
        standby = self._standby
        if run is None or battery is None or standby is None or standby.estimate is None:
            return None
        charge = self._coordinator.efficiency_reading("charging", run).value
        discharge = self._coordinator.efficiency_reading("discharging", run).value
        if charge is None or discharge is None:
            return None
        battery_value = self._coordinator.battery_efficiency(battery)
        if battery_value is None:
            return None
        return (
            round(charge * 100.0, 1),
            round(battery_value * 100.0, 1),
            round(discharge * 100.0, 1),
        )

    @property
    def available(self) -> bool:
        return self._component_values() is not None

    @property
    def native_value(self) -> float | None:
        values = self._component_values()
        if values is None:
            return None
        charge, battery, discharge = values
        return round(charge * battery * discharge / 10000.0, 1)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        values = self._component_values()
        battery = self._battery_machine
        if values is None or battery is None:
            return None
        charge, battery_value, discharge = values
        firsts = [
            m.first_slot
            for m in (self._run_machine, battery)
            if m is not None and m.first_slot is not None
        ]
        return {
            "last_counted_value": round(charge * battery_value * discharge / 10000.0, 1),
            # where charge and discharge efficiency come from: ``measured`` (pure runs) or
            # ``loss_fit`` (pinned stage 1 loss factors, PV noise switch on; ADR-030 Amendment
            # 2026-12-21); the battery efficiency is always measured
            "charge_basis": self._coordinator.efficiency_reading(
                "charging", self._run_machine
            ).basis,
            "discharge_basis": self._coordinator.efficiency_reading(
                "discharging", self._run_machine
            ).basis,
            # the product is only complete from the later of the two machines' first slots
            "first_processed_slot": max(firsts).isoformat() if len(firsts) == 2 else None,
            "last_processed_slot": battery.last_slot.isoformat() if battery.last_slot else None,
        }

    @property
    def extra_restore_state_data(self) -> EffyExtraData | None:
        if self._run_machine is None or self._battery_machine is None:
            return None
        return EffyExtraData(
            {
                "efficiency": run_restore_data(self._run_machine),
                "battery": {
                    **battery_restore_data(self._battery_machine),
                    **self._coordinator.soc_limits_restore_data(),
                },
            }
        )

    async def _async_attach(self) -> None:
        last = await self.async_get_last_extra_data()
        restored = last.as_dict() if last else {}
        run_data = restored.get("efficiency")
        battery_data = restored.get("battery")
        self._run_machine = self._coordinator.restore_efficiency(
            run_data if isinstance(run_data, dict) else None
        )
        self._battery_machine = self._coordinator.restore_battery(
            battery_data if isinstance(battery_data, dict) else None
        )
        self._standby = self._coordinator.standby_state
        self._release_on_removal(self._coordinator.subscribe_efficiency(self._on_efficiency))
        self._release_on_removal(self._coordinator.subscribe_battery(self._on_battery))
        self._release_on_removal(self._coordinator.subscribe_standby(self._on_standby))
        self._release_on_removal(self._coordinator.subscribe_soc_limits(self._on_soc_limits))
        self._release_on_removal(
            self._coordinator.register_published(
                describe_efficiency(self.entity_id, EFFY_SERIES_ROUNDTRIP)
            )
        )

    @callback  # type: ignore[untyped-decorator]
    def _on_efficiency(self, state: RunState) -> None:
        self._run_machine = state
        self.async_write_ha_state()

    @callback  # type: ignore[untyped-decorator]
    def _on_battery(self, state: BatteryState) -> None:
        self._battery_machine = state
        self.async_write_ha_state()

    @callback  # type: ignore[untyped-decorator]
    def _on_soc_limits(self) -> None:
        self.async_write_ha_state()

    @callback  # type: ignore[untyped-decorator]
    def _on_standby(self, state: DrainState) -> None:
        self._standby = state
        self.async_write_ha_state()
