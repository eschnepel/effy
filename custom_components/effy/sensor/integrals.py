"""The delta integral sensors."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import slugify
from ..catalog import (
    EffyDescriptor,
    describe_household_consumption,
    describe_pv_energy,
)
from ..const import (
    HOUSEHOLD_CONSUMPTION_ENTITY_ID,
    HOUSEHOLD_CONSUMPTION_TODAY_ENTITY_ID,
    HOUSEHOLD_CONSUMPTION_TODAY_TRANSLATION_KEY,
    HOUSEHOLD_CONSUMPTION_TODAY_UNIQUE_ID_SUFFIX,
    HOUSEHOLD_CONSUMPTION_TOTAL_ENTITY_ID,
    HOUSEHOLD_CONSUMPTION_TOTAL_TRANSLATION_KEY,
    HOUSEHOLD_CONSUMPTION_TOTAL_UNIQUE_ID_SUFFIX,
    PV_DELTA_INPUT_TRANSLATION_KEY,
    PV_DELTA_INTEGRAL_TODAY_SUFFIX,
    PV_DELTA_TODAY_ENTITY_ID,
    PV_DELTA_TODAY_TRANSLATION_KEY,
    PV_DELTA_TODAY_UNIQUE_ID_SUFFIX,
    PV_DELTA_TOTAL_ENTITY_ID,
    PV_DELTA_TOTAL_TRANSLATION_KEY,
    PV_DELTA_TOTAL_UNIQUE_ID_SUFFIX,
)
from ..coordinator import EffyCoordinator
from ..delta_integrals import TODAY, TOTAL, DeltaIntegral, Kind
from ..effy_exports import (
    EFFY_QUANTITY_ENERGY,
    EFFY_SPAN_TODAY,
    EFFY_SPAN_TOTAL,
    EffySpan,
)
from ..sensor_utils import effective_unit_for, get_sensor_meta
from .base import (
    EffyEntity,
    _async_restore_measurement,
)


_DELTA_UNITS = ("Wh", "kWh")


def _parse_last_reset(value: Any) -> datetime | None:
    """A restored ``last_reset`` attribute; ``None`` if it is missing or not a full timestamp."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


class EffyDeltaIntegralSensor(EffyEntity, RestoreEntity):  # type: ignore[misc]
    """A delta integral: the energy the recalculations added to or took from a series' history.

    Two users of one mechanism, all device class energy and state class ``total``. The PV case
    (ADR-027 decision 3, glossary "PV delta integral"): the *today* integral of one PV input
    (``source_entity_id`` given; Wh if its effective unit is W, kWh if kW), and the combined
    *today* and *total* ones (kWh, no source). The household consumption (ADR-029 decision 5,
    ``household=True``): its *today* and *total* energy sensors (kWh), whose series is the
    consumption power series. *Today* has a ``last_reset`` at local midnight, *total* none.

    The state is the coordinator's live integral, shown at full precision: the coordinator
    books each run's PV delta after its write, resets *today* at local midnight and hands over
    the base the derivation wrote (``DeltaIntegrals``). The sensor is *unavailable* until it
    has a base, restored or handed over; Home Assistant compiles its statistics from the
    states (decision 4). The last state, with its ``last_reset``, is restored after a restart
    (ADR-021 section 6); a *today* state of an earlier day is reset by the coordinator. It is
    published as an energy sensor (ADR-029): span *today* or *total*, scope ``source`` for a PV
    input and ``combined`` or ``system`` otherwise.
    """

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: EffyCoordinator,
        kind: Kind,
        source_entity_id: str | None = None,
        *,
        household: bool = False,
    ) -> None:
        super().__init__()
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._source_entity_id = source_entity_id
        # the key of the series of a household consumption integral, ``None`` for a PV one
        self._kind: Kind
        self._series: str | None = HOUSEHOLD_CONSUMPTION_ENTITY_ID if household else None
        self._slug = slugify(source_entity_id.split(".")[-1]) if source_entity_id else ""
        if household:
            if kind == TODAY:
                self._kind = TODAY
                self._entity_id = HOUSEHOLD_CONSUMPTION_TODAY_ENTITY_ID
                self._unique_id = f"{entry.entry_id}_{HOUSEHOLD_CONSUMPTION_TODAY_UNIQUE_ID_SUFFIX}"
                self._attr_translation_key = HOUSEHOLD_CONSUMPTION_TODAY_TRANSLATION_KEY
            else:
                self._kind = TOTAL
                self._entity_id = HOUSEHOLD_CONSUMPTION_TOTAL_ENTITY_ID
                self._unique_id = f"{entry.entry_id}_{HOUSEHOLD_CONSUMPTION_TOTAL_UNIQUE_ID_SUFFIX}"
                self._attr_translation_key = HOUSEHOLD_CONSUMPTION_TOTAL_TRANSLATION_KEY
        elif source_entity_id is not None:
            self._kind = TODAY  # a PV input has a *today* integral only
            self._entity_id = f"sensor.effy_{self._slug}{PV_DELTA_INTEGRAL_TODAY_SUFFIX}"
            self._unique_id = f"{entry.entry_id}_{self._slug}{PV_DELTA_INTEGRAL_TODAY_SUFFIX}"
            self._attr_translation_key = PV_DELTA_INPUT_TRANSLATION_KEY
        elif kind == TODAY:
            self._kind = TODAY
            self._entity_id = PV_DELTA_TODAY_ENTITY_ID
            self._unique_id = f"{entry.entry_id}_{PV_DELTA_TODAY_UNIQUE_ID_SUFFIX}"
            self._attr_translation_key = PV_DELTA_TODAY_TRANSLATION_KEY
        else:
            self._kind = TOTAL
            self._entity_id = PV_DELTA_TOTAL_ENTITY_ID
            self._unique_id = f"{entry.entry_id}_{PV_DELTA_TOTAL_UNIQUE_ID_SUFFIX}"
            self._attr_translation_key = PV_DELTA_TOTAL_TRANSLATION_KEY
        self._integral: DeltaIntegral | None = None
        self._fixed_entity_id = self._entity_id

    def _descriptor(self) -> EffyDescriptor:
        """The published description (ADR-029): energy, span *today* or *total*.

        A household integral is the household consumption energy; a PV one is the PV energy of
        one input (scope ``source``, listed under the input) or of all PV (scope ``combined``).
        """
        span: EffySpan = EFFY_SPAN_TODAY if self._kind == TODAY else EFFY_SPAN_TOTAL
        if self._series is not None:
            return describe_household_consumption(self.entity_id, EFFY_QUANTITY_ENERGY, span)
        return describe_pv_energy(self.entity_id, span, self._source_entity_id)

    @property
    def unique_id(self) -> str:
        return self._unique_id

    @property
    def translation_placeholders(self) -> dict[str, str]:
        """The source's name for the per-input sensor, like the other per-source sensors."""
        if self._source_entity_id is None:
            return {}
        state = self._hass.states.get(self._source_entity_id)
        friendly = state.attributes.get("friendly_name", self._slug) if state else self._slug
        return {"source_name": str(friendly)}

    @property
    def available(self) -> bool:
        return self._integral is not None and self._integral.available

    @property
    def native_value(self) -> float | None:
        return self._integral.state if self._integral is not None else None

    @property
    def native_unit_of_measurement(self) -> str:
        if self._integral is not None:
            return self._integral.unit
        return self._unit_for(None)

    @property
    def last_reset(self) -> datetime | None:
        if self._kind == TOTAL or self._integral is None:
            return None
        return self._integral.last_reset

    def _unit_for(self, restored: str | None) -> str:
        """Wh or kWh: what the restored state said, else what the source's unit implies.

        Never ``None``: the energy device class has no state without a valid unit. Without a
        restored unit and without a source state (it may not have loaded yet) the unit is Wh;
        the derivation's hand-over can name the unit of its statistics (``hand_over``).
        """
        if self._source_entity_id is None:
            return "kWh"
        if restored in _DELTA_UNITS:
            return str(restored)
        unit = get_sensor_meta(self._hass, self._source_entity_id).get("unit")
        if isinstance(unit, str):
            return "Wh" if effective_unit_for(unit) == "W" else "kWh"
        return "Wh"

    async def _async_attach(self) -> None:
        """Restore the last state, give it to the coordinator and subscribe (ADR-027 decision 5).

        The coordinator keeps the live integral; it resets a *today* state of an earlier day
        and starts the sensor unavailable if nothing was restored. Restoring comes first, so
        a push is never overwritten by it.
        """
        value, unit, attrs = await _async_restore_measurement(self)
        last_reset = _parse_last_reset(attrs.get("last_reset")) if self._kind == TODAY else None
        # the series is passed only by a household integral: a PV integral's call is unchanged
        series = {"series": self._series} if self._series is not None else {}
        self._integral = self._coordinator.restore_delta_integral(
            self.entity_id,
            self._kind,
            self._source_entity_id,
            self._unit_for(unit),
            value,
            last_reset,
            **series,
        )
        self._release_on_removal(
            self._coordinator.subscribe_delta_integral(self.entity_id, self._on_integral)
        )
        self._release_on_removal(self._coordinator.register_published(self._descriptor()))

    @callback  # type: ignore[untyped-decorator]
    def _on_integral(self, integral: DeltaIntegral) -> None:
        """The integral changed (a booking, the midnight, the base): publish its state as is."""
        self._integral = integral
        self.async_write_ha_state()


class EffyPvDeltaIntegralSensor(EffyDeltaIntegralSensor):
    """The PV case of the delta integral (ADR-027, CAP-13): per PV input and combined.

    The class keeps the name the glossary and the tests of CAP-13 know it by; it adds nothing.
    The household consumption integrals are ``EffyDeltaIntegralSensor`` with ``household=True``.
    """
