"""The sensors of the written series."""

from __future__ import annotations

from abc import abstractmethod
from typing import Any
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import slugify
from ..calculation import (
    LossDistribution,
    effective_in_original_unit,
    noise_deducted,
    parse_reading,
)
from ..catalog import (
    EffyDescriptor,
    describe_household_consumption,
    describe_pv_share,
    describe_pv_sum,
)
from ..const import (
    ADDITIONAL_UNIQUE_ID_MARKER,
    HOUSEHOLD_CONSUMPTION_ENTITY_ID,
    HOUSEHOLD_CONSUMPTION_TRANSLATION_KEY,
    HOUSEHOLD_UNIQUE_ID_MARKER,
    NOISE_DEDUCTED_SUFFIX,
    NOISE_DEDUCTED_TRANSLATION_KEY,
    PV_SHARE_ENTITY_ID,
    PV_SHARE_TRANSLATION_KEY,
    PV_SUM_ENTITY_ID,
    PV_SUM_TRANSLATION_KEY,
)
from ..coordinator import EffyCoordinator
from ..effy_exports import (
    EFFY_QUANTITY_POWER,
    EFFY_SERIES_DERIVED,
    EFFY_SERIES_EFFECTIVE,
    EFFY_SERIES_NOISE_DEDUCTED,
    EFFY_SERIES_SMOOTHED,
    EFFY_SPAN_SLOT,
)
from ..sensor_utils import effective_unit_for
from .base import (
    EffyEntity,
    _async_restore_measurement,
    _series_device_class,
    _source_descriptor,
    household_consumption_unique_id,
    pv_share_unique_id,
    pv_sum_unique_id,
)


# The only extra attributes an EffySensor carries (``_on_distribution``).
_EFFECTIVE_ATTRIBUTE_KEYS = ("source_entity", "total_loss_w", "loss_share_w")


class EffySensor(EffyEntity, RestoreEntity):  # type: ignore[misc]
    """Effective-power sensor for one input source.

    Always device_class POWER: ``_on_distribution`` labels its value via
    ``effective_unit_for``, whose own docstring guarantees the result is
    "always a power reading, never an energy one" regardless of whether
    the source is W/kW or Wh/kWh (ADR-008) — so unlike the source entity,
    this sensor's unit is never ambiguous between the two families and a
    static device_class is safe and correct, not just a convenient guess.
    """

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.POWER

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: EffyCoordinator,
        source_entity_id: str,
    ) -> None:
        super().__init__()
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._source_entity_id = source_entity_id

        self._slug = slugify(source_entity_id.split(".")[-1])
        self._attr_unique_id = f"{entry.entry_id}_{self._slug}"
        self._attr_native_value: float | None = None
        self._attr_native_unit_of_measurement: str | None = None
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._source_unit: str = "W"
        self._attr_extra_state_attributes: dict[str, Any] = {}

        self._fixed_entity_id = f"sensor.effy_{self._slug}"

    @property
    def name(self) -> str:
        state = self._hass.states.get(self._source_entity_id)
        friendly = state.attributes.get("friendly_name", self._slug) if state else self._slug
        return f"{friendly} (effective)"

    async def _async_attach(self) -> None:
        """Restore the last state (ADR-021 §6), then subscribe to coordinator updates
        (ADR-006 Option C) and the "push unknown after recalculation" channel (see
        _on_updated), and register the published descriptor (ADR-021 §5).

        The restored value is provisional like the live state ADR-016 pushes; the
        first ``_on_updated`` replaces it. Restoring comes before subscribing, so a
        push can never be overwritten by it."""
        value, unit, attrs = await _async_restore_measurement(self)
        if value is not None:
            self._attr_native_value = value
            if unit is not None:
                self._attr_native_unit_of_measurement = unit
                self._source_unit = unit
            kept = {k: attrs[k] for k in _EFFECTIVE_ATTRIBUTE_KEYS if k in attrs}
            if kept:
                self._attr_extra_state_attributes = kept
        self._release_on_removal(
            self._coordinator.subscribe(self._source_entity_id, self._on_distribution)
        )
        self._release_on_removal(
            self._coordinator.subscribe_updates(self.entity_id, self._on_updated)
        )
        self._release_on_removal(
            self._coordinator.register_published(
                _source_descriptor(
                    self._entry,
                    self._coordinator,
                    self.entity_id,
                    EFFY_SERIES_EFFECTIVE,
                    self._source_entity_id,
                )
            )
        )

    @callback  # type: ignore[untyped-decorator]
    def _on_updated(self, value: float | None, unit: str | None) -> None:
        """Push the last-written slot's value as this entity's live state (ADR-016).

        Fires after a recalculation has written new statistics for this
        entity, with the ``(value, unit)`` of the last (most recent) slot
        just written (EffyCoordinator.notify_updated). This state change
        is timestamped "now" like any other, so it lands in whatever
        5-minute slot is currently open — the *statistics* write is what
        actually corrects the already-closed slot the value truly
        belongs to (ADR-011 — no API to backdate a live state into a
        closed slot). ADR-016 accepts that "right value, provisionally
        wrong slot" tradeoff so the dashboard shows a real number instead
        of "unknown" between recalculations; the next recalculation of
        the now-open slot corrects it in turn. Also guarantees a
        state_changed event fires, for dashboard cards that only refresh
        on that event (e.g. history/statistics graph cards).

        ``value`` may still be None (notify_updated's defensive fallback
        for an entity_id missing from last_values, which shouldn't
        normally happen) — falls back to "unknown" in that case rather
        than writing a bogus number.
        """
        self._attr_native_value = round(value, 3) if value is not None else None
        if unit is not None:
            self._attr_native_unit_of_measurement = unit
            self._source_unit = unit
        self.async_write_ha_state()

    @callback  # type: ignore[untyped-decorator]
    def _on_distribution(self, distribution: LossDistribution) -> None:
        """Receive a new distribution result from the coordinator and update state.

        ``distribute_loss`` (and, upstream of it, ``LiveReading.to_sensor_reading``
        for TOTAL_INCREASING/TOTAL-as-energy sources) always works in Watts —
        an energy-family source's raw Wh/kWh delta is converted to a
        W-equivalent *before* it ever reaches the coordinator's distribution
        call (ADR-008), and never converted back to an energy unit, because
        ``_from_w`` only strips a kilo- prefix and has no notion of "per
        hour". So the value reported here for an energy-family source is
        always itself a power reading, and must be labeled and converted
        as such (``effective_unit_for``) — not with the source entity's own
        raw Wh/kWh unit, which would be a category error (energy vs. power),
        not just a scale error. See the bug this fixed for the long version.
        """
        # Effective value may not be present if this sensor had no reading
        if self._source_entity_id not in distribution.effective_values_w:
            return

        src_state = self._hass.states.get(self._source_entity_id)
        if src_state:
            raw_unit = src_state.attributes.get("unit_of_measurement", "W")
            self._source_unit = effective_unit_for(raw_unit)
            self._attr_native_unit_of_measurement = self._source_unit

        self._attr_native_value = round(
            effective_in_original_unit(self._source_entity_id, distribution, self._source_unit),
            3,
        )

        self._attr_extra_state_attributes = {
            "source_entity": self._source_entity_id,
            "total_loss_w": round(distribution.total_loss_w, 3),
            "loss_share_w": round(distribution.shares.get(self._source_entity_id, 0.0), 3),
        }

        self.async_write_ha_state()


class EffyDerivedPowerSensor(EffyEntity, RestoreEntity):  # type: ignore[misc]
    """Raw, pre-loss-distribution derived-power sensor (ADR-012).

    One per energy-family (TOTAL_INCREASING / TOTAL-as-energy) sensor,
    input or output — the trapezoidal-redistributed power
    (calculation.trapezoidal_slot_contributions) is a per-sensor quantity
    independent of the input/output role that only matters for
    distribute_loss, unlike EffySensor's "effective" value.

    Exists mainly so history.py's async_recalculate_history /
    async_recalculate_recent have a stable entity_id to attach statistics
    to (sensor.effy_{slug}_power) — like EffySensor, its statistics are
    populated directly by history.py rather than live event accumulation
    (see disabled/README.md). It does, however, receive a live state push
    (the last-written slot's value, ADR-016) after each recalculation
    that touches it — see _on_updated / EffyCoordinator.notify_updated.

    Always device_class POWER: trapezoidal_slot_contributions redistributes
    an energy-family source's Wh/kWh counter into a W-equivalent series
    (ADR-012) — the "power" in this class's own name is not just a label,
    the value is never itself an energy quantity.
    """

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.POWER

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: EffyCoordinator,
        source_entity_id: str,
        additional: bool = False,
        household: bool = False,
    ) -> None:
        super().__init__()
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._source_entity_id = source_entity_id

        self._slug = slugify(source_entity_id.split(".")[-1])
        # An additional sensor (ADR-028) or a household sensor (ADR-029) marks its unique ID, so
        # that the registry cleanup of a sensor taken out of its role finds exactly these
        # entities.
        marker = (
            HOUSEHOLD_UNIQUE_ID_MARKER
            if household
            else ADDITIONAL_UNIQUE_ID_MARKER
            if additional
            else ""
        )
        self._attr_unique_id = f"{entry.entry_id}_{marker}{self._slug}_power"
        self._attr_device_class = _series_device_class(hass, source_entity_id, additional)
        self._attr_native_value: float | None = None
        self._attr_native_unit_of_measurement: str | None = None
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._fixed_entity_id = f"sensor.effy_{self._slug}_power"

    @property
    def name(self) -> str:
        state = self._hass.states.get(self._source_entity_id)
        friendly = state.attributes.get("friendly_name", self._slug) if state else self._slug
        return f"{friendly} (derived power)"

    async def _async_attach(self) -> None:
        """Restore the last state (ADR-021 §6), subscribe to the "push unknown after
        recalculation" channel (see _on_updated) and register the published
        descriptor (ADR-021 §5). The restored value is provisional (ADR-016)."""
        value, unit, _attrs = await _async_restore_measurement(self)
        if value is not None:
            self._attr_native_value = value
            if unit is not None:
                self._attr_native_unit_of_measurement = unit
        self._release_on_removal(
            self._coordinator.subscribe_updates(self.entity_id, self._on_updated)
        )
        self._release_on_removal(
            self._coordinator.register_published(
                _source_descriptor(
                    self._entry,
                    self._coordinator,
                    self.entity_id,
                    EFFY_SERIES_DERIVED,
                    self._source_entity_id,
                )
            )
        )

    @callback  # type: ignore[untyped-decorator]
    def _on_updated(self, value: float | None, unit: str | None) -> None:
        """Push the last-written slot's value as this entity's live state (ADR-016).

        See EffySensor._on_updated for the full rationale and the
        "right value, provisionally wrong slot" tradeoff this accepts.
        """
        self._attr_native_value = round(value, 3) if value is not None else None
        if unit is not None:
            self._attr_native_unit_of_measurement = unit
        self.async_write_ha_state()


class EffySmoothedSensor(EffyEntity, RestoreEntity):  # type: ignore[misc]
    """Gap-interpolated power-family INPUT sensor.

    Home Assistant's compiled 5-minute statistics for a MEASUREMENT/
    TOTAL-as-power *input* sensor occasionally have short gaps — a slot
    the recorder simply never compiled a ``mean`` for (a transient
    connectivity blip, a slow-polling source, etc.). TOTAL_INCREASING/
    energy-family sensors don't have this problem in the same way — their
    raw counter history is instead redistributed via the trapezoidal rule
    (ADR-012, EffyDerivedPowerSensor above).

    history.py's ``_compute_effective_slots`` bridges gaps of up to
    ``calculation.INTERPOLATION_MAX_GAP_SLOTS`` (2) consecutive missing
    slots via linear interpolation between the nearest valid readings on
    either side, merges that smoothed series into distribute_loss's own
    input (so the waterfall calculation sees it too, not just this
    sensor), and also writes it out here as its own statistic
    (``sensor.effy_{slug}_smoothed``) so the smoothing is visible, not
    just an invisible internal correction. A gap longer than that is left
    as a genuine gap rather than extrapolated across.

    Exists mainly so history.py has a stable place to attach these
    statistics to — like EffySensor/EffyDerivedPowerSensor, its statistics
    are populated directly by history.py rather than live event
    accumulation (see disabled/README.md). It does, however, receive a
    live state push (the last-written slot's value, ADR-016) after each
    recalculation that touches it — see _on_updated /
    EffyCoordinator.notify_updated. Output sensors never get one of these
    (out of scope for this feature).

    Always device_class POWER: per _build_derived_entities, this class is
    only ever constructed for a power-family (MEASUREMENT/TOTAL-as-power)
    *input* sensor in the first place — an energy-family source gets an
    EffyDerivedPowerSensor instead, never one of these.
    """

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.POWER

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: EffyCoordinator,
        source_entity_id: str,
        additional: bool = False,
        household: bool = False,
    ) -> None:
        super().__init__()
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._source_entity_id = source_entity_id

        self._slug = slugify(source_entity_id.split(".")[-1])
        # An additional sensor (ADR-028) or a household sensor (ADR-029) marks its unique ID, so
        # that the registry cleanup of a sensor taken out of its role finds exactly these
        # entities.
        marker = (
            HOUSEHOLD_UNIQUE_ID_MARKER
            if household
            else ADDITIONAL_UNIQUE_ID_MARKER
            if additional
            else ""
        )
        self._attr_unique_id = f"{entry.entry_id}_{marker}{self._slug}_smoothed"
        self._attr_device_class = _series_device_class(hass, source_entity_id, additional)
        self._attr_native_value: float | None = None
        self._attr_native_unit_of_measurement: str | None = None
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._fixed_entity_id = f"sensor.effy_{self._slug}_smoothed"

    @property
    def name(self) -> str:
        state = self._hass.states.get(self._source_entity_id)
        friendly = state.attributes.get("friendly_name", self._slug) if state else self._slug
        return f"{friendly} (smoothed)"

    async def _async_attach(self) -> None:
        """Restore the last state (ADR-021 §6), subscribe to the "push unknown after
        recalculation" channel (see _on_updated) and register the published
        descriptor (ADR-021 §5). The restored value is provisional (ADR-016)."""
        value, unit, _attrs = await _async_restore_measurement(self)
        if value is not None:
            self._attr_native_value = value
            if unit is not None:
                self._attr_native_unit_of_measurement = unit
        self._release_on_removal(
            self._coordinator.subscribe_updates(self.entity_id, self._on_updated)
        )
        self._release_on_removal(
            self._coordinator.register_published(
                _source_descriptor(
                    self._entry,
                    self._coordinator,
                    self.entity_id,
                    EFFY_SERIES_SMOOTHED,
                    self._source_entity_id,
                )
            )
        )

    @callback  # type: ignore[untyped-decorator]
    def _on_updated(self, value: float | None, unit: str | None) -> None:
        """Push the last-written slot's value as this entity's live state (ADR-016).

        See EffySensor._on_updated for the full rationale and the
        "right value, provisionally wrong slot" tradeoff this accepts.
        """
        self._attr_native_value = round(value, 3) if value is not None else None
        if unit is not None:
            self._attr_native_unit_of_measurement = unit
        self.async_write_ha_state()


class EffyNoiseDeductedSensor(EffyEntity, RestoreEntity):  # type: ignore[misc]
    """The noise-deducted series of one PV input (ADR-030 decision 7, TASK-0055).

    The input's raw readings, each gated by its noise level gate (at or below it counts as 0) and
    deducted by its noise level offset (above it), aggregated per 5-minute slot, time-weighted,
    by Effy itself from the PV sensor's raw states: the recorder's late compilation does not
    matter (``history.async_update_noise_deducted``). An input with no levels yet has its source
    reading. It exists whatever the noise switch says, and with the switch off no other Effy
    entity changes. Its live state is the source's current reading gated and deducted, on every
    change of the source (not the last slot's mean, which Home Assistant records through the
    5-minute series); a slot push or a new set of levels recalculates it from the source's
    current state. It restores its last state and is published (series ``noise_deducted``,
    ADR-029); Home Assistant records it, so its statistics exist.
    """

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_translation_key = NOISE_DEDUCTED_TRANSLATION_KEY

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: EffyCoordinator,
        source_entity_id: str,
    ) -> None:
        super().__init__()
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._source_entity_id = source_entity_id
        self._slug = slugify(source_entity_id.split(".")[-1])
        self._attr_unique_id = f"{entry.entry_id}_{self._slug}{NOISE_DEDUCTED_SUFFIX}"
        self._attr_native_value: float | None = None
        self._attr_native_unit_of_measurement: str | None = None
        self._fixed_entity_id = f"sensor.effy_{self._slug}{NOISE_DEDUCTED_SUFFIX}"

    @property
    def translation_placeholders(self) -> dict[str, str]:
        """The source's name, like the other per-source sensors."""
        state = self._hass.states.get(self._source_entity_id)
        friendly = state.attributes.get("friendly_name", self._slug) if state else self._slug
        return {"source_name": str(friendly)}

    async def _async_attach(self) -> None:
        """Restore the last state (ADR-021 §6; provisional, ADR-016), subscribe to the push after
        a recalculation and register the published descriptor (ADR-021 §5)."""
        value, unit, _attrs = await _async_restore_measurement(self)
        if value is not None:
            self._attr_native_value = value
            if unit is not None:
                self._attr_native_unit_of_measurement = unit
        self._release_on_removal(
            self._coordinator.subscribe_updates(self.entity_id, self._on_updated)
        )
        self._release_on_removal(
            async_track_state_change_event(
                self._hass, [self._source_entity_id], self._on_source_changed
            )
        )
        self._refresh_live()
        self._release_on_removal(
            self._coordinator.register_published(
                _source_descriptor(
                    self._entry,
                    self._coordinator,
                    self.entity_id,
                    EFFY_SERIES_NOISE_DEDUCTED,
                    self._source_entity_id,
                )
            )
        )

    def _refresh_live(self) -> bool:
        """Set the live value from the source's current state; False when nothing changed.

        The source's reading, gated and deducted with the levels held (the source reading itself
        while the input has none). A source with no number as state (``unavailable``,
        ``unknown``) makes the value unknown; the unit is the source's. A source with no state
        yet changes nothing, so a restored value stays.
        """
        state = self._hass.states.get(self._source_entity_id)
        if state is None:
            return False
        unit: str | None = state.attributes.get("unit_of_measurement")
        reading = parse_reading(state.state)
        levels = self._coordinator.noise_levels.get(self._source_entity_id)
        value = None if reading is None else round(noise_deducted(reading, levels), 3)
        changed = value != self._attr_native_value
        self._attr_native_value = value
        if unit is not None and unit != self._attr_native_unit_of_measurement:
            self._attr_native_unit_of_measurement = unit
            changed = True
        return changed

    @callback  # type: ignore[untyped-decorator]
    def _on_source_changed(self, _event: Any) -> None:
        """Every change of the source is a new live value (ADR-030 decision 7)."""
        if self._refresh_live():
            self.async_write_ha_state()

    @callback  # type: ignore[untyped-decorator]
    def _on_updated(self, _value: float | None, _unit: str | None) -> None:
        """A slot was written or the levels may have changed: recalculate the live value.

        The pushed value is the last slot's mean, which is not the live state; the live value
        comes from the source's current reading (ADR-016 is kept for the other series).
        """
        if self._refresh_live():
            self.async_write_ha_state()


class EffyPushSensor(EffyEntity, RestoreEntity):  # type: ignore[misc]
    """A sensor that only mirrors the last slot of a series the history code writes:
    it restores its state, takes the value the coordinator pushes and publishes the series."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT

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
        self._attr_native_value: float | None = None
        self._attr_unique_id = self._unique_id_of(entry)
        self._fixed_entity_id = self._entity_id_of_series()

    @abstractmethod
    def _unique_id_of(self, entry: ConfigEntry) -> str: ...

    @abstractmethod
    def _entity_id_of_series(self) -> str: ...

    @abstractmethod
    def _describe(self) -> EffyDescriptor:
        """The published description of the series."""

    async def _async_attach(self) -> None:
        """Restore the last state, then subscribe to the push after a recalculation.

        The restored value is provisional like the live state ADR-016 pushes; the first
        ``_on_updated`` replaces it. Restoring comes first, so a push is never overwritten.
        """
        value, _unit, _attrs = await _async_restore_measurement(self)
        if value is not None:
            self._attr_native_value = value
        self._release_on_removal(
            self._coordinator.subscribe_updates(self.entity_id, self._on_updated)
        )
        self._release_on_removal(self._coordinator.register_published(self._describe()))

    @callback  # type: ignore[untyped-decorator]
    def _on_updated(self, value: float | None, unit: str | None) -> None:
        """Push the last-written slot's value as the live state (ADR-016)."""
        self._attr_native_value = round(value, 3) if value is not None else None
        self.async_write_ha_state()


class EffyPvSumSensor(EffyPushSensor):
    """Effective PV Sum now: the effective values of all PV inputs added up (ADR-027).

    The series itself (``history._compute_effective_slots``, statistic ID
    ``const.PV_SUM_ENTITY_ID``) is written by history.py like any effective series; this
    entity only gives it a place to attach to and a live state. After every recalculation
    that wrote it, the coordinator pushes the last slot's value in W (ADR-016, see
    ``EffySensor._on_updated`` for the tradeoff), and the last state is restored after a
    restart (ADR-021 section 6). Always W: the series adds the effective values in W
    whatever the units of the PV inputs are. Published as the PV sum: scope ``combined`` (ADR-029).
    """

    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = "W"
    _attr_translation_key = PV_SUM_TRANSLATION_KEY

    def _describe(self) -> EffyDescriptor:
        return describe_pv_sum(self.entity_id)

    def _unique_id_of(self, entry: ConfigEntry) -> str:
        return pv_sum_unique_id(entry)

    def _entity_id_of_series(self) -> str:
        return PV_SUM_ENTITY_ID


class EffyHouseholdConsumptionSensor(EffyPushSensor):
    """Household consumption now: the power the household used in the last completed slot.

    ``max(0, hi - he + system export + EPS output - system import)`` in W (ADR-029 decision 3),
    from the series before the loss, never the effective values; the EPS input is not subtracted.
    The series itself (``history._compute_effective_slots``, statistic ID
    ``const.HOUSEHOLD_CONSUMPTION_ENTITY_ID``) is written by history.py like the PV sum; this
    entity only gives it a place to attach to and a live state. After every recalculation that
    wrote it, the coordinator pushes the last slot's value in W (ADR-016, see
    ``EffySensor._on_updated`` for the tradeoff), and the last state is restored after a restart
    (ADR-021 section 6). Always W: the formula adds the readings in W whatever their units are.
    Published (TASK-0045f, ADR-029).
    """

    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = "W"
    _attr_translation_key = HOUSEHOLD_CONSUMPTION_TRANSLATION_KEY

    def _describe(self) -> EffyDescriptor:
        return describe_household_consumption(self.entity_id, EFFY_QUANTITY_POWER, EFFY_SPAN_SLOT)

    def _unique_id_of(self, entry: ConfigEntry) -> str:
        return household_consumption_unique_id(entry)

    def _entity_id_of_series(self) -> str:
        return HOUSEHOLD_CONSUMPTION_ENTITY_ID


class EffyPvShareSensor(EffyPushSensor):
    """PV share now: the share of the effective inputs that PV and the EPS input make up.

    ``100 x (effective PV + EPS input) / all effective inputs`` of the last completed slot, in
    percent (ADR-027 amendment 2026-11-09); 0 when nothing fed an output. The series itself
    (``history._compute_effective_slots``, statistic ID ``const.PV_SHARE_ENTITY_ID``, hourly
    row energy-weighted) is written by history.py like any effective series; this entity only
    gives it a place to attach to and a live state. After every recalculation that wrote it,
    the coordinator pushes the last slot's value (ADR-016, see ``EffySensor._on_updated`` for
    the tradeoff), and the last state is restored after a restart (ADR-021 section 6). It
    counts the battery's discharge on the other side, so PV that charged the battery and is
    discharged later is a discharge in the later slot: the share is slot-local.
    Published (TASK-0045f, ADR-029).
    """

    _attr_native_unit_of_measurement = "%"
    _attr_translation_key = PV_SHARE_TRANSLATION_KEY

    def _describe(self) -> EffyDescriptor:
        return describe_pv_share(self.entity_id)

    def _unique_id_of(self, entry: ConfigEntry) -> str:
        return pv_share_unique_id(entry)

    def _entity_id_of_series(self) -> str:
        return PV_SHARE_ENTITY_ID
