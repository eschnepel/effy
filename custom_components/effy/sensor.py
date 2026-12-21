"""Sensor platform for Effy – one effective sensor per input sensor.

Sensors hold no listeners of their own; they subscribe to the shared
EffyCoordinator and receive computed results via push (ADR-006 Option C).
Live-path disabled (2026-07-09, disabled/README.md): their statistics are
still populated directly by history.py (ADR-011, ADR-012), not by live
event accumulation. But EffySensor/EffyDerivedPowerSensor/EffySmoothedSensor
each do receive a live state push right after every recalculation that
touches them (EffyCoordinator.notify_updated): the ``(value, unit)`` of
the last (most recent) slot just written for that entity (ADR-016) — so a
dashboard shows a real number instead of "unknown" between
recalculations, and a state_changed event fires either way for dashboard
cards that only refresh on that event — see EffySensor._on_updated.
This value is provisionally attributed to whichever slot is open *now*,
not the slot it was actually computed for — see ADR-016 for why that's
an acceptable tradeoff (the next recalculation of that slot corrects it).
EffyRecalculatedFromSensor is the one sensor whose live value has always
reflected a real timestamp even with the live path off: it subscribes to
the coordinator's separate recalculated-from channel.
EffyPvSumSensor (TASK-0045a, ADR-027 decision 1) is the effective series' sibling for the
PV combined series: the effective values of all PV inputs added up, in W. Like the
effective sensors it only receives the live push after a recalculation and restores its state;
it exists only while a PV input is configured.
EffyHouseholdConsumptionSensor (TASK-0049, ADR-029 decision 3) is the PV sum's sibling for the
household consumption: the power the household used in the last completed slot, in W. It only
receives the live push after a recalculation and restores its state; it exists only while a
household import sensor is configured, and is published (TASK-0045f, ADR-029).
EffyNoiseDeductedSensor (TASK-0055, ADR-030 decision 7) is the smoothed sensor's sibling for a PV
input: its readings gated by the noise level gate and deducted by the noise level offset, per slot,
written by Effy itself whatever the noise switch says; it gets the live push of its last slot.
EffyDeltaIntegralSensor (TASK-0045d, ADR-027 decision 3; TASK-0050, ADR-029 decision 5) is the
delta integral: for PV, per PV input and combined (its subclass EffyPvDeltaIntegralSensor, the
name CAP-13 knows); for the household consumption, its *today* and *total* energy sensors.
The PV delta integral: per PV
input, and combined *today* and *total*. Its state is the coordinator's live integral (booked
after every write, reset at local midnight, started from the base the derivation wrote);
Home Assistant compiles its statistics. Published as an energy sensor (TASK-0045f, ADR-029).
EffyStandbyPowerSensor (TASK-0005 Stage 2, ADR-018) is the one sensor with a real
live state of its own: the battery system's standby power, estimated by the
coordinator's standby machine after every slot job. It exists only when at
least one BMS input is configured.
"""

from __future__ import annotations

from collections.abc import Callable
import math
from datetime import UTC, datetime
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity
from homeassistant.util import slugify

from .calculation import (
    DrainState,
    EffEstimate,
    EfficiencyReading,
    EFF_BASIS_LOSS_FIT,
    LossDistribution,
    LossPublished,
    RunState,
    BatteryState,
    band_fit,
    band_label,
    drain_restore_data,
    effective_in_original_unit,
    noise_deducted,
    run_restore_data,
    battery_restore_data,
)
from .catalog import (
    EffyDescriptor,
    base_attributes,
    describe_capacity,
    describe_efficiency,
    describe_household_consumption,
    describe_loss_fit,
    describe_pv_energy,
    describe_pv_share,
    describe_pv_sum,
    describe_source_series,
    describe_standby,
    published_attributes,
)
from .const import (
    ADDITIONAL_UNIQUE_ID_MARKER,
    BATTERY_CAPACITY_KEY,
    BATTERY_EFFICIENCY_KEY,
    CHARGE_EFFICIENCY_KEY,
    DISCHARGE_EFFICIENCY_KEY,
    ROUNDTRIP_EFFICIENCY_KEY,
    HOUSEHOLD_CONSUMPTION_ENTITY_ID,
    HOUSEHOLD_CONSUMPTION_TODAY_ENTITY_ID,
    HOUSEHOLD_CONSUMPTION_TODAY_TRANSLATION_KEY,
    HOUSEHOLD_CONSUMPTION_TODAY_UNIQUE_ID_SUFFIX,
    HOUSEHOLD_CONSUMPTION_TOTAL_ENTITY_ID,
    HOUSEHOLD_CONSUMPTION_TOTAL_TRANSLATION_KEY,
    HOUSEHOLD_CONSUMPTION_TOTAL_UNIQUE_ID_SUFFIX,
    HOUSEHOLD_CONSUMPTION_TRANSLATION_KEY,
    HOUSEHOLD_CONSUMPTION_UNIQUE_ID_SUFFIX,
    HOUSEHOLD_UNIQUE_ID_MARKER,
    CONF_MAX_HISTORY_DAYS,
    DEFAULT_MAX_HISTORY_DAYS,
    DOMAIN,
    LOSS_FIT_KEY,
    NOISE_DEDUCTED_SUFFIX,
    NOISE_DEDUCTED_TRANSLATION_KEY,
    PV_DELTA_INPUT_TRANSLATION_KEY,
    PV_DELTA_INTEGRAL_TODAY_SUFFIX,
    PV_DELTA_TODAY_ENTITY_ID,
    PV_DELTA_TODAY_TRANSLATION_KEY,
    PV_DELTA_TODAY_UNIQUE_ID_SUFFIX,
    PV_DELTA_TOTAL_ENTITY_ID,
    PV_DELTA_TOTAL_TRANSLATION_KEY,
    PV_DELTA_TOTAL_UNIQUE_ID_SUFFIX,
    PV_SHARE_ENTITY_ID,
    PV_SHARE_TRANSLATION_KEY,
    PV_SHARE_UNIQUE_ID_SUFFIX,
    PV_SUM_ENTITY_ID,
    PV_SUM_TRANSLATION_KEY,
    PV_SUM_UNIQUE_ID_SUFFIX,
    POWER_FAMILY_UNITS,
)
from .coordinator import EffyCoordinator
from .delta_integrals import TODAY, TOTAL, DeltaIntegral, Kind
from .effy_exports import (
    EFFY_ATTR_MAX_HISTORY_DAYS,
    EFFY_ATTR_RESTORED_AS_OF,
    EFFY_ATTR_RESTORED_AT,
    EFFY_ATTR_SCHEMA_VERSION,
    EFFY_ATTR_SENSORS,
    EFFY_ATTR_SOURCES,
    EFFY_BATTERY_CAPACITY_ENTITY_ID,
    EFFY_BATTERY_EFFICIENCY_ENTITY_ID,
    EFFY_CHARGE_EFFICIENCY_ENTITY_ID,
    EFFY_DISCHARGE_EFFICIENCY_ENTITY_ID,
    EFFY_LOSS_FIT_ENTITY_ID,
    EFFY_QUANTITY_ENERGY,
    EFFY_QUANTITY_POWER,
    EFFY_RECALCULATED_FROM_ENTITY_ID,
    EFFY_ROUNDTRIP_EFFICIENCY_ENTITY_ID,
    EFFY_SERIES_BATTERY,
    EFFY_SERIES_CHARGE,
    EFFY_SERIES_DERIVED,
    EFFY_SERIES_DISCHARGE,
    EFFY_SERIES_EFFECTIVE,
    EFFY_SERIES_NOISE_DEDUCTED,
    EFFY_SERIES_ROUNDTRIP,
    EFFY_SERIES_SMOOTHED,
    EFFY_SPAN_SLOT,
    EFFY_SPAN_TODAY,
    EFFY_SPAN_TOTAL,
    EFFY_STANDBY_POWER_ENTITY_ID,
    EffySeries,
    EffySpan,
)
from .inputs import all_input_ids, household_import_is_signed
from .inputs import output_ids as configured_output_ids
from .sensor_utils import effective_unit_for, get_sensor_meta, is_energy_family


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

# The only extra attributes an EffySensor carries (``_on_distribution``).
_EFFECTIVE_ATTRIBUTE_KEYS = ("source_entity", "total_loss_w", "loss_share_w")


def _utcnow() -> datetime:
    """The restoration time; a module function so a test can fix it."""
    return datetime.now(UTC)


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


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Effy sensor entities."""
    coordinator: EffyCoordinator = hass.data[DOMAIN][entry.entry_id]
    input_ids: list[str] = all_input_ids(entry.options)
    output_ids: list[str] = configured_output_ids(entry.options)

    entities: list[SensorEntity] = [
        EffySensor(hass, entry, coordinator, entity_id) for entity_id in input_ids
    ]

    # Derived-power sensors (ADR-012, energy-family, inputs AND outputs)
    # and smoothed sensors (gap-interpolation feature, power-family INPUT
    # only) both need the source entity's live state_class/unit to decide
    # which one (if any) applies — see _build_derived_entities below.
    # That state only exists once the *source's own* integration has
    # finished loading and reported a first state. Effy cannot declare a
    # static after_dependencies on that integration (manifest.json only
    # knows about `recorder` — the actual source is an arbitrary,
    # user-chosen entity picked at config time), so at HA startup this
    # platform's own setup frequently runs before that state exists.
    # Entities with no state yet are deferred to _add_late_derived_entities
    # below instead of being silently skipped — otherwise the derived
    # entity for a perfectly valid source sensor simply never gets created
    # for the rest of that HA session (the bug this fixes: the entity is
    # entirely missing from the integration page, not just lacking data).
    # The additional sensors (ADR-028) get the derived entity of an input, and no effective one,
    # so they are "inputs" for the choice between a derived power and a smoothed sensor.
    # The household meter sensors (ADR-029) are treated the same way, with a marker of their own.
    additional = coordinator.additional_ids
    additional_set = set(additional)
    household = coordinator.household_ids
    household_set = set(household)
    input_id_set = set(input_ids) | additional_set | household_set
    pending_ids: list[str] = []
    for entity_id in input_ids + output_ids + additional + household:
        state = hass.states.get(entity_id)
        if state is None:
            pending_ids.append(entity_id)
            continue
        entities.extend(
            _build_derived_entities(
                hass,
                entry,
                coordinator,
                entity_id,
                entity_id in input_id_set,
                additional_set,
                household_set,
            )
        )
    _remove_dropped_additional_entities(hass, entry, additional)
    _remove_dropped_household_entities(hass, entry, household)

    entities.append(EffyRecalculatedFromSensor(hass, entry, coordinator))
    entities.extend(_pv_sum_entities(hass, entry, coordinator))
    entities.extend(_pv_share_entities(hass, entry, coordinator))
    entities.extend(_household_consumption_entities(hass, entry, coordinator))
    entities.extend(_pv_delta_entities(hass, entry, coordinator))
    entities.extend(_noise_deducted_entities(hass, entry, coordinator))
    entities.extend(_household_consumption_integral_entities(hass, entry, coordinator))
    entities.extend(_standby_entities(hass, entry, coordinator))
    entities.extend(_efficiency_entities(hass, entry, coordinator))
    entities.extend(_battery_efficiency_entities(hass, entry, coordinator))
    entities.extend(_loss_fit_entities(hass, entry, coordinator))

    async_add_entities(entities, update_before_add=False)

    if pending_ids:
        _add_late_derived_entities(
            hass,
            entry,
            coordinator,
            pending_ids,
            input_id_set,
            async_add_entities,
            additional_set,
            household_set,
        )

    # Trigger one immediate recalculation so sensors have values on first load
    coordinator.force_refresh()


def _pv_sum_entities(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: EffyCoordinator
) -> list[SensorEntity]:
    """The Effective PV Sum now sensor, only with a PV input (ADR-027 decision 1).

    Without one an entity registered earlier (the PV inputs were removed in the options)
    is removed from the registry, so the sensor does not linger as an orphan; its
    statistics stay.
    """
    if coordinator.pv_input_ids:
        return [EffyPvSumSensor(hass, entry, coordinator)]
    registry = er.async_get(hass)
    stale = registry.async_get_entity_id("sensor", DOMAIN, pv_sum_unique_id(entry))
    if stale is not None:
        registry.async_remove(stale)
    return []


def _pv_share_entities(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: EffyCoordinator
) -> list[SensorEntity]:
    """The PV share now sensor, with a PV input or an EPS sensor (ADR-027 amendment 2026-11-09).

    The EPS input counts on the PV side, so an entry with only an EPS sensor has it too. Without
    either, an entity registered earlier is removed from the registry, so the sensor does not
    linger as an orphan; its statistics stay.
    """
    if coordinator.pv_input_ids or coordinator.eps_id is not None:
        return [EffyPvShareSensor(hass, entry, coordinator)]
    registry = er.async_get(hass)
    stale = registry.async_get_entity_id("sensor", DOMAIN, pv_share_unique_id(entry))
    if stale is not None:
        registry.async_remove(stale)
    return []


def _household_consumption_entities(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: EffyCoordinator
) -> list[SensorEntity]:
    """The Household consumption now sensor, only with a household import (ADR-029 decision 5).

    Without one (the household meter was removed in the options, or only an export was left,
    which is no household sensor) an entity registered earlier is removed from the registry, so
    the sensor does not linger as an orphan; its statistics stay.
    """
    if coordinator.household_import_id is not None:
        return [EffyHouseholdConsumptionSensor(hass, entry, coordinator)]
    registry = er.async_get(hass)
    stale = registry.async_get_entity_id("sensor", DOMAIN, household_consumption_unique_id(entry))
    if stale is not None:
        registry.async_remove(stale)
    return []


def _noise_deducted_entities(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: EffyCoordinator
) -> list[SensorEntity]:
    """The noise-deducted series of each PV input (ADR-030 decision 7), whatever the switch says.

    A PV input is a power-family sensor; one whose state says it is an energy counter has none.
    Every such entity in the registry whose input is gone (or is an energy counter) is removed
    from the registry; the statistics stay.
    """
    entities: list[SensorEntity] = []
    for source in coordinator.pv_input_ids:
        meta = get_sensor_meta(hass, source)
        if meta and is_energy_family(meta.get("state_class"), meta.get("unit", "W")):
            continue
        entities.append(EffyNoiseDeductedSensor(hass, entry, coordinator, source))
    wanted = {str(entity.unique_id) for entity in entities}
    registry = er.async_get(hass)
    for registered in list(er.async_entries_for_config_entry(registry, entry.entry_id)):
        unique_id = registered.unique_id
        is_series = unique_id.startswith(f"{entry.entry_id}_") and unique_id.endswith(
            NOISE_DEDUCTED_SUFFIX
        )
        if registered.domain == "sensor" and is_series and unique_id not in wanted:
            registry.async_remove(registered.entity_id)
    return entities


def _pv_delta_entities(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: EffyCoordinator
) -> list[SensorEntity]:
    """The PV delta integrals, only with a PV input (ADR-027 decision 3).

    One *today* integral per PV input and the combined *today* and *total* ones. Every such
    entity that is in the registry but not wanted any more (the PV inputs were removed in the
    options, or one of them) is removed from the registry with its input; the statistics stay.
    """
    entities: list[SensorEntity] = []
    if coordinator.pv_input_ids:
        entities.extend(
            EffyPvDeltaIntegralSensor(hass, entry, coordinator, TODAY, source)
            for source in coordinator.pv_input_ids
        )
        entities.append(EffyPvDeltaIntegralSensor(hass, entry, coordinator, TODAY))
        entities.append(EffyPvDeltaIntegralSensor(hass, entry, coordinator, TOTAL))
    wanted = {str(entity.unique_id) for entity in entities}
    combined = {
        f"{entry.entry_id}_{PV_DELTA_TODAY_UNIQUE_ID_SUFFIX}",
        f"{entry.entry_id}_{PV_DELTA_TOTAL_UNIQUE_ID_SUFFIX}",
    }
    registry = er.async_get(hass)
    for registered in list(er.async_entries_for_config_entry(registry, entry.entry_id)):
        unique_id = registered.unique_id
        is_delta = unique_id in combined or (
            unique_id.startswith(f"{entry.entry_id}_")
            and unique_id.endswith(PV_DELTA_INTEGRAL_TODAY_SUFFIX)
        )
        if registered.domain == "sensor" and is_delta and unique_id not in wanted:
            registry.async_remove(registered.entity_id)
    return entities


def _household_consumption_integral_entities(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: EffyCoordinator
) -> list[SensorEntity]:
    """The household consumption energy sensors, only with a household import (ADR-029).

    *Today* and *total*, the delta mechanism of ADR-027 on the consumption power series. Without
    a household import (it was removed in the options, or only an export was left, which is no
    household sensor) an entity registered earlier is removed from the registry, so the
    sensors do not linger as orphans; their statistics stay.
    """
    if coordinator.household_import_id is not None:
        return [
            EffyDeltaIntegralSensor(hass, entry, coordinator, TODAY, household=True),
            EffyDeltaIntegralSensor(hass, entry, coordinator, TOTAL, household=True),
        ]
    registry = er.async_get(hass)
    for suffix in (
        HOUSEHOLD_CONSUMPTION_TODAY_UNIQUE_ID_SUFFIX,
        HOUSEHOLD_CONSUMPTION_TOTAL_UNIQUE_ID_SUFFIX,
    ):
        stale = registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_{suffix}")
        if stale is not None:
            registry.async_remove(stale)
    return []


def _standby_entities(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: EffyCoordinator
) -> list[SensorEntity]:
    """The standby power sensor, only with a BMS input (ADR-018 D4, ADR-019).

    Without one an entity registered earlier (the BMS inputs were removed in the
    options) is removed from the registry, so the sensor does not linger as an
    orphan: it exists only if at least one BMS input is configured.
    """
    if coordinator.standby_enabled:
        return [EffyStandbyPowerSensor(hass, entry, coordinator)]
    registry = er.async_get(hass)
    stale = registry.async_get_entity_id("sensor", DOMAIN, standby_unique_id(entry))
    if stale is not None:
        registry.async_remove(stale)
    return []


def _efficiency_entities(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: EffyCoordinator
) -> list[SensorEntity]:
    """The charge and discharge efficiency sensors, each only with its pair (ADR-023).

    Charge efficiency needs the grid import and the charge counter, discharge
    efficiency the discharge and the grid export counter. A sensor registered earlier
    whose pair is no longer configured is removed from the registry, so it does not
    linger as an orphan (like the standby sensor).
    """
    wanted = {
        "charging": bool(coordinator.grid_import_id and coordinator.charge_id),
        "discharging": bool(coordinator.discharge_id and coordinator.grid_export_id),
    }
    registry = er.async_get(hass)
    entities: list[SensorEntity] = []
    for kind, enabled in wanted.items():
        if enabled:
            entities.append(EffyEfficiencySensor(hass, entry, coordinator, kind))
            continue
        stale = registry.async_get_entity_id("sensor", DOMAIN, _efficiency_unique_id(entry, kind))
        if stale is not None:
            registry.async_remove(stale)
    return entities


def _battery_efficiency_entities(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: EffyCoordinator
) -> list[SensorEntity]:
    """Create the battery sensor and, when all three inputs exist, roundtrip."""
    battery_enabled = coordinator.battery_enabled
    roundtrip_enabled = bool(
        battery_enabled
        and coordinator.grid_import_id
        and coordinator.charge_id
        and coordinator.discharge_id
        and coordinator.grid_export_id
    )
    registry = er.async_get(hass)
    entities: list[SensorEntity] = []
    if battery_enabled:
        entities.append(EffyBatteryEfficiencySensor(hass, entry, coordinator))
        entities.append(EffyBatteryCapacitySensor(hass, entry, coordinator))
    else:
        for unique_id in (_battery_efficiency_unique_id(entry), _battery_capacity_unique_id(entry)):
            stale = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
            if stale is not None:
                registry.async_remove(stale)
    if roundtrip_enabled:
        entities.append(EffyRoundtripEfficiencySensor(hass, entry, coordinator))
    else:
        stale = registry.async_get_entity_id(
            "sensor", DOMAIN, _roundtrip_efficiency_unique_id(entry)
        )
        if stale is not None:
            registry.async_remove(stale)
    return entities


def _loss_fit_unique_id(entry: ConfigEntry) -> str:
    return f"{entry.entry_id}_{LOSS_FIT_KEY}"


def _loss_fit_entities(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: EffyCoordinator
) -> list[SensorEntity]:
    """The loss fit diagnostic sensor, only with a BMS input (ADR-030 decision 5): the fit has
    the standby of ADR-018 as its virtual output, which exists only then. Without one an
    entity registered earlier is removed from the registry, so it does not linger as an orphan.
    """
    if coordinator.standby_enabled:
        return [EffyLossFitSensor(hass, entry, coordinator)]
    registry = er.async_get(hass)
    stale = registry.async_get_entity_id("sensor", DOMAIN, _loss_fit_unique_id(entry))
    if stale is not None:
        registry.async_remove(stale)
    return []


def _remove_dropped_marked_entities(
    hass: HomeAssistant, entry: ConfigEntry, marker: str, sources: list[str]
) -> None:
    """Remove the Effy entities whose unique ID holds ``marker`` and whose source is gone.

    The marker (``additional-``, ``household-``) cannot be part of a slug, so only the entities
    of that role are looked at: an input's entity, or another role's, is never touched. A sensor
    still among ``sources`` keeps both of its possible entities even when only one exists, for
    one that has no state yet is built late. The statistics of a removed entity stay.
    """
    prefix = f"{entry.entry_id}_{marker}"
    kept = {
        f"{prefix}{slugify(entity_id.split('.')[-1])}{suffix}"
        for entity_id in sources
        for suffix in ("_power", "_smoothed")
    }
    registry = er.async_get(hass)
    for registered in list(er.async_entries_for_config_entry(registry, entry.entry_id)):
        if (
            registered.domain == "sensor"
            and registered.unique_id.startswith(prefix)
            and registered.unique_id not in kept
        ):
            registry.async_remove(registered.entity_id)


def _remove_dropped_additional_entities(
    hass: HomeAssistant, entry: ConfigEntry, additional: list[str]
) -> None:
    """Remove the Effy entities of an additional sensor that is no longer in the list.

    An additional sensor's unique ID holds ``ADDITIONAL_UNIQUE_ID_MARKER`` (no slug can), so
    only those entities are looked at (ADR-028); see ``_remove_dropped_marked_entities``.
    """
    _remove_dropped_marked_entities(hass, entry, ADDITIONAL_UNIQUE_ID_MARKER, additional)


def _remove_dropped_household_entities(
    hass: HomeAssistant, entry: ConfigEntry, household: list[str]
) -> None:
    """Remove the Effy entities of a household sensor that is no longer configured.

    A household sensor's unique ID holds ``HOUSEHOLD_UNIQUE_ID_MARKER`` (ADR-029 decision 4,
    TASK-0048), so removing the household import or export from the options removes exactly
    their entities, never an input's or an additional sensor's; the statistics stay.
    """
    _remove_dropped_marked_entities(hass, entry, HOUSEHOLD_UNIQUE_ID_MARKER, household)


def _build_derived_entities(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: EffyCoordinator,
    entity_id: str,
    is_input: bool,
    additional: frozenset[str] | set[str] = frozenset(),
    household: frozenset[str] | set[str] = frozenset(),
) -> list[SensorEntity]:
    """Return whichever derived entity applies to one source sensor, given
    its now-known state_class/unit.

    Energy-family (TOTAL_INCREASING / TOTAL-as-energy) sensors get an
    EffyDerivedPowerSensor, input or output alike (ADR-012). Power-family
    (MEASUREMENT / TOTAL-as-power) *input* sensors get an
    EffySmoothedSensor instead (gap-interpolation feature) — output
    sensors and non-input power-family sensors get neither. Shared by the
    initial setup pass and the late-binding listener below so the two
    paths can't silently diverge. An additional sensor (ADR-028, in ``additional``) or a
    household meter sensor (ADR-029, in ``household``) is treated as an input here and its
    entity is marked as such (the unique ID marker); neither has an effective entity.
    """
    meta = get_sensor_meta(hass, entity_id)
    state_class = meta.get("state_class")
    unit = meta.get("unit", "W")
    is_additional = entity_id in additional
    is_household = entity_id in household
    if is_energy_family(state_class, unit):
        return [
            EffyDerivedPowerSensor(
                hass,
                entry,
                coordinator,
                entity_id,
                additional=is_additional,
                household=is_household,
            )
        ]
    if is_input:
        return [
            EffySmoothedSensor(
                hass,
                entry,
                coordinator,
                entity_id,
                additional=is_additional,
                household=is_household,
            )
        ]
    return []


def _add_late_derived_entities(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: EffyCoordinator,
    pending_ids: list[str],
    input_id_set: set[str],
    async_add_entities: AddEntitiesCallback,
    additional: set[str] | None = None,
    household: set[str] | None = None,
) -> None:
    """Create derived entities whose classification couldn't be resolved
    at initial setup because the source entity had no state yet (see
    async_setup_entry above for why this race is unavoidable via
    manifest.json alone).

    Listens for each pending entity's first state report and calls
    _build_derived_entities() at that point instead — one-shot per
    entity_id; once every pending id has been resolved, the listener
    removes itself.
    """
    remaining: set[str] = set(pending_ids)

    @callback  # type: ignore[untyped-decorator]
    def _on_state_changed(event: Any) -> None:
        entity_id: str = event.data["entity_id"]
        new_state = event.data.get("new_state")
        if new_state is None or entity_id not in remaining:
            # Still no state (e.g. entity_id went unavailable->unavailable)
            # or already resolved — nothing to do yet.
            return
        remaining.discard(entity_id)

        new_entities = _build_derived_entities(
            hass,
            entry,
            coordinator,
            entity_id,
            entity_id in input_id_set,
            additional or set(),
            household or set(),
        )
        if new_entities:
            async_add_entities(new_entities)

        if not remaining:
            unsub()

    tracker_unsub = async_track_state_change_event(hass, pending_ids, _on_state_changed)
    removed = False

    def unsub() -> None:
        """Remove the listener once. It is called when the last pending source has
        resolved and again on unload; Home Assistant's tracker raises on a second
        removal, which made the unload (and so every options-change reload) fail."""
        nonlocal removed
        if removed:
            return
        removed = True
        tracker_unsub()

    entry.async_on_unload(unsub)


class EffySensor(RestoreEntity, SensorEntity):  # type: ignore[misc]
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

        self._unsub_coordinator: Callable[[], None] | None = None
        self._unsub_updates: Callable[[], None] | None = None
        self._unregister_published: Callable[[], None] | None = None

    @property
    def unique_id(self) -> str:
        return self._attr_unique_id or ""

    @property
    def name(self) -> str:
        state = self._hass.states.get(self._source_entity_id)
        friendly = state.attributes.get("friendly_name", self._slug) if state else self._slug
        return f"{friendly} (effective)"

    @property
    def entity_id(self) -> str:
        return f"sensor.effy_{self._slug}"

    @entity_id.setter
    def entity_id(self, value: str) -> None:
        pass

    @property
    def device_info(self) -> DeviceInfo:
        return _device_info(self._entry)

    async def async_added_to_hass(self) -> None:
        """Restore the last state (ADR-021 §6), then subscribe to coordinator updates
        (ADR-006 Option C) and the "push unknown after recalculation" channel (see
        _on_updated), and register the published descriptor (ADR-021 §5).

        The restored value is provisional like the live state ADR-016 pushes; the
        first ``_on_updated`` replaces it. Restoring comes before subscribing, so a
        push can never be overwritten by it."""
        await super().async_added_to_hass()
        value, unit, attrs = await _async_restore_measurement(self)
        if value is not None:
            self._attr_native_value = value
            if unit is not None:
                self._attr_native_unit_of_measurement = unit
                self._source_unit = unit
            kept = {k: attrs[k] for k in _EFFECTIVE_ATTRIBUTE_KEYS if k in attrs}
            if kept:
                self._attr_extra_state_attributes = kept
        self._unsub_coordinator = self._coordinator.subscribe(
            self._source_entity_id, self._on_distribution
        )
        self._unsub_updates = self._coordinator.subscribe_updates(self.entity_id, self._on_updated)
        self._unregister_published = self._coordinator.register_published(
            _source_descriptor(
                self._entry,
                self._coordinator,
                self.entity_id,
                EFFY_SERIES_EFFECTIVE,
                self._source_entity_id,
            )
        )

    async def async_will_remove_from_hass(self) -> None:
        """Unsubscribe from coordinator."""
        if self._unsub_coordinator is not None:
            self._unsub_coordinator()
            self._unsub_coordinator = None
        if self._unsub_updates is not None:
            self._unsub_updates()
            self._unsub_updates = None
        if self._unregister_published is not None:
            self._unregister_published()
            self._unregister_published = None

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


class EffyDerivedPowerSensor(RestoreEntity, SensorEntity):  # type: ignore[misc]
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
        self._unsub_updates: Callable[[], None] | None = None
        self._unregister_published: Callable[[], None] | None = None

    @property
    def unique_id(self) -> str:
        return self._attr_unique_id or ""

    @property
    def name(self) -> str:
        state = self._hass.states.get(self._source_entity_id)
        friendly = state.attributes.get("friendly_name", self._slug) if state else self._slug
        return f"{friendly} (derived power)"

    @property
    def entity_id(self) -> str:
        return f"sensor.effy_{self._slug}_power"

    @entity_id.setter
    def entity_id(self, value: str) -> None:
        pass

    @property
    def device_info(self) -> DeviceInfo:
        return _device_info(self._entry)

    async def async_added_to_hass(self) -> None:
        """Restore the last state (ADR-021 §6), subscribe to the "push unknown after
        recalculation" channel (see _on_updated) and register the published
        descriptor (ADR-021 §5). The restored value is provisional (ADR-016)."""
        await super().async_added_to_hass()
        value, unit, _attrs = await _async_restore_measurement(self)
        if value is not None:
            self._attr_native_value = value
            if unit is not None:
                self._attr_native_unit_of_measurement = unit
        self._unsub_updates = self._coordinator.subscribe_updates(self.entity_id, self._on_updated)
        self._unregister_published = self._coordinator.register_published(
            _source_descriptor(
                self._entry,
                self._coordinator,
                self.entity_id,
                EFFY_SERIES_DERIVED,
                self._source_entity_id,
            )
        )

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub_updates is not None:
            self._unsub_updates()
            self._unsub_updates = None
        if self._unregister_published is not None:
            self._unregister_published()
            self._unregister_published = None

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


class EffySmoothedSensor(RestoreEntity, SensorEntity):  # type: ignore[misc]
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
        self._unsub_updates: Callable[[], None] | None = None
        self._unregister_published: Callable[[], None] | None = None

    @property
    def unique_id(self) -> str:
        return self._attr_unique_id or ""

    @property
    def name(self) -> str:
        state = self._hass.states.get(self._source_entity_id)
        friendly = state.attributes.get("friendly_name", self._slug) if state else self._slug
        return f"{friendly} (smoothed)"

    @property
    def entity_id(self) -> str:
        return f"sensor.effy_{self._slug}_smoothed"

    @entity_id.setter
    def entity_id(self, value: str) -> None:
        pass

    @property
    def device_info(self) -> DeviceInfo:
        return _device_info(self._entry)

    async def async_added_to_hass(self) -> None:
        """Restore the last state (ADR-021 §6), subscribe to the "push unknown after
        recalculation" channel (see _on_updated) and register the published
        descriptor (ADR-021 §5). The restored value is provisional (ADR-016)."""
        await super().async_added_to_hass()
        value, unit, _attrs = await _async_restore_measurement(self)
        if value is not None:
            self._attr_native_value = value
            if unit is not None:
                self._attr_native_unit_of_measurement = unit
        self._unsub_updates = self._coordinator.subscribe_updates(self.entity_id, self._on_updated)
        self._unregister_published = self._coordinator.register_published(
            _source_descriptor(
                self._entry,
                self._coordinator,
                self.entity_id,
                EFFY_SERIES_SMOOTHED,
                self._source_entity_id,
            )
        )

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub_updates is not None:
            self._unsub_updates()
            self._unsub_updates = None
        if self._unregister_published is not None:
            self._unregister_published()
            self._unregister_published = None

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


class EffyNoiseDeductedSensor(RestoreEntity, SensorEntity):  # type: ignore[misc]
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
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._source_entity_id = source_entity_id
        self._slug = slugify(source_entity_id.split(".")[-1])
        self._attr_unique_id = f"{entry.entry_id}_{self._slug}{NOISE_DEDUCTED_SUFFIX}"
        self._attr_native_value: float | None = None
        self._attr_native_unit_of_measurement: str | None = None
        self._unsub_updates: Callable[[], None] | None = None
        self._unsub_source: Callable[[], None] | None = None
        self._unregister_published: Callable[[], None] | None = None

    @property
    def unique_id(self) -> str:
        return self._attr_unique_id or ""

    @property
    def entity_id(self) -> str:
        return f"sensor.effy_{self._slug}{NOISE_DEDUCTED_SUFFIX}"

    @entity_id.setter
    def entity_id(self, value: str) -> None:
        pass

    @property
    def device_info(self) -> DeviceInfo:
        return _device_info(self._entry)

    @property
    def translation_placeholders(self) -> dict[str, str]:
        """The source's name, like the other per-source sensors."""
        state = self._hass.states.get(self._source_entity_id)
        friendly = state.attributes.get("friendly_name", self._slug) if state else self._slug
        return {"source_name": str(friendly)}

    async def async_added_to_hass(self) -> None:
        """Restore the last state (ADR-021 §6; provisional, ADR-016), subscribe to the push after
        a recalculation and register the published descriptor (ADR-021 §5)."""
        await super().async_added_to_hass()
        value, unit, _attrs = await _async_restore_measurement(self)
        if value is not None:
            self._attr_native_value = value
            if unit is not None:
                self._attr_native_unit_of_measurement = unit
        self._unsub_updates = self._coordinator.subscribe_updates(self.entity_id, self._on_updated)
        self._unsub_source = async_track_state_change_event(
            self._hass, [self._source_entity_id], self._on_source_changed
        )
        self._refresh_live()
        self._unregister_published = self._coordinator.register_published(
            _source_descriptor(
                self._entry,
                self._coordinator,
                self.entity_id,
                EFFY_SERIES_NOISE_DEDUCTED,
                self._source_entity_id,
            )
        )

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub_updates is not None:
            self._unsub_updates()
            self._unsub_updates = None
        if self._unsub_source is not None:
            self._unsub_source()
            self._unsub_source = None
        if self._unregister_published is not None:
            self._unregister_published()
            self._unregister_published = None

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
        reading: float | None
        try:
            reading = float(state.state)
        except (TypeError, ValueError):
            reading = None
        if reading is not None and not math.isfinite(reading):
            reading = None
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


class EffyPvSumSensor(RestoreEntity, SensorEntity):  # type: ignore[misc]
    """Effective PV Sum now: the effective values of all PV inputs added up (ADR-027).

    The series itself (``history._compute_effective_slots``, statistic ID
    ``const.PV_SUM_ENTITY_ID``) is written by history.py like any effective series; this
    entity only gives it a place to attach to and a live state. After every recalculation
    that wrote it, the coordinator pushes the last slot's value in W (ADR-016, see
    ``EffySensor._on_updated`` for the tradeoff), and the last state is restored after a
    restart (ADR-021 section 6). Always W: the series adds the effective values in W
    whatever the units of the PV inputs are. Published as the PV sum: scope ``combined`` (ADR-029).
    """

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "W"
    _attr_translation_key = PV_SUM_TRANSLATION_KEY

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: EffyCoordinator,
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._attr_native_value: float | None = None
        self._unsub_updates: Callable[[], None] | None = None
        self._unregister_published: Callable[[], None] | None = None

    @property
    def unique_id(self) -> str:
        return pv_sum_unique_id(self._entry)

    @property
    def entity_id(self) -> str:
        return PV_SUM_ENTITY_ID

    @entity_id.setter
    def entity_id(self, value: str) -> None:
        pass

    @property
    def device_info(self) -> DeviceInfo:
        return _device_info(self._entry)

    async def async_added_to_hass(self) -> None:
        """Restore the last state, then subscribe to the push after a recalculation.

        The restored value is provisional like the live state ADR-016 pushes; the first
        ``_on_updated`` replaces it. Restoring comes first, so a push is never overwritten.
        """
        await super().async_added_to_hass()
        value, _unit, _attrs = await _async_restore_measurement(self)
        if value is not None:
            self._attr_native_value = value
        self._unsub_updates = self._coordinator.subscribe_updates(self.entity_id, self._on_updated)
        self._unregister_published = self._coordinator.register_published(
            describe_pv_sum(self.entity_id)
        )

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub_updates is not None:
            self._unsub_updates()
            self._unsub_updates = None
        if self._unregister_published is not None:
            self._unregister_published()
            self._unregister_published = None

    @callback  # type: ignore[untyped-decorator]
    def _on_updated(self, value: float | None, unit: str | None) -> None:
        """Push the last-written slot's value as the live state (ADR-016)."""
        self._attr_native_value = round(value, 3) if value is not None else None
        self.async_write_ha_state()


class EffyHouseholdConsumptionSensor(RestoreEntity, SensorEntity):  # type: ignore[misc]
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

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "W"
    _attr_translation_key = HOUSEHOLD_CONSUMPTION_TRANSLATION_KEY

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: EffyCoordinator,
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._attr_native_value: float | None = None
        self._unsub_updates: Callable[[], None] | None = None
        self._unregister_published: Callable[[], None] | None = None

    @property
    def unique_id(self) -> str:
        return household_consumption_unique_id(self._entry)

    @property
    def entity_id(self) -> str:
        return HOUSEHOLD_CONSUMPTION_ENTITY_ID

    @entity_id.setter
    def entity_id(self, value: str) -> None:
        pass

    @property
    def device_info(self) -> DeviceInfo:
        return _device_info(self._entry)

    async def async_added_to_hass(self) -> None:
        """Restore the last state, then subscribe to the push after a recalculation.

        The restored value is provisional like the live state ADR-016 pushes; the first
        ``_on_updated`` replaces it. Restoring comes first, so a push is never overwritten.
        """
        await super().async_added_to_hass()
        value, _unit, _attrs = await _async_restore_measurement(self)
        if value is not None:
            self._attr_native_value = value
        self._unsub_updates = self._coordinator.subscribe_updates(self.entity_id, self._on_updated)
        self._unregister_published = self._coordinator.register_published(
            describe_household_consumption(self.entity_id, EFFY_QUANTITY_POWER, EFFY_SPAN_SLOT)
        )

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub_updates is not None:
            self._unsub_updates()
            self._unsub_updates = None
        if self._unregister_published is not None:
            self._unregister_published()
            self._unregister_published = None

    @callback  # type: ignore[untyped-decorator]
    def _on_updated(self, value: float | None, unit: str | None) -> None:
        """Push the last-written slot's value as the live state (ADR-016)."""
        self._attr_native_value = round(value, 3) if value is not None else None
        self.async_write_ha_state()


class EffyPvShareSensor(RestoreEntity, SensorEntity):  # type: ignore[misc]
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

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "%"
    _attr_translation_key = PV_SHARE_TRANSLATION_KEY

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: EffyCoordinator,
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._attr_native_value: float | None = None
        self._unsub_updates: Callable[[], None] | None = None
        self._unregister_published: Callable[[], None] | None = None

    @property
    def unique_id(self) -> str:
        return pv_share_unique_id(self._entry)

    @property
    def entity_id(self) -> str:
        return PV_SHARE_ENTITY_ID

    @entity_id.setter
    def entity_id(self, value: str) -> None:
        pass

    @property
    def device_info(self) -> DeviceInfo:
        return _device_info(self._entry)

    async def async_added_to_hass(self) -> None:
        """Restore the last state, then subscribe to the push after a recalculation.

        The restored value is provisional like the live state ADR-016 pushes; the first
        ``_on_updated`` replaces it. Restoring comes first, so a push is never overwritten.
        """
        await super().async_added_to_hass()
        value, _unit, _attrs = await _async_restore_measurement(self)
        if value is not None:
            self._attr_native_value = value
        self._unsub_updates = self._coordinator.subscribe_updates(self.entity_id, self._on_updated)
        self._unregister_published = self._coordinator.register_published(
            describe_pv_share(self.entity_id)
        )

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub_updates is not None:
            self._unsub_updates()
            self._unsub_updates = None
        if self._unregister_published is not None:
            self._unregister_published()
            self._unregister_published = None

    @callback  # type: ignore[untyped-decorator]
    def _on_updated(self, value: float | None, unit: str | None) -> None:
        """Push the last-written slot's value as the live state (ADR-016)."""
        self._attr_native_value = round(value, 3) if value is not None else None
        self.async_write_ha_state()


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


class EffyDeltaIntegralSensor(RestoreEntity, SensorEntity):  # type: ignore[misc]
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
        self._unsub_integral: Callable[[], None] | None = None
        self._unregister_published: Callable[[], None] | None = None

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
    def entity_id(self) -> str:
        return self._entity_id

    @entity_id.setter
    def entity_id(self, value: str) -> None:
        pass

    @property
    def device_info(self) -> DeviceInfo:
        return _device_info(self._entry)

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

    async def async_added_to_hass(self) -> None:
        """Restore the last state, give it to the coordinator and subscribe (ADR-027 decision 5).

        The coordinator keeps the live integral; it resets a *today* state of an earlier day
        and starts the sensor unavailable if nothing was restored. Restoring comes first, so
        a push is never overwritten by it.
        """
        await super().async_added_to_hass()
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
        self._unsub_integral = self._coordinator.subscribe_delta_integral(
            self.entity_id, self._on_integral
        )
        self._unregister_published = self._coordinator.register_published(self._descriptor())

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub_integral is not None:
            self._unsub_integral()
            self._unsub_integral = None
        if self._unregister_published is not None:
            self._unregister_published()
            self._unregister_published = None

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


class EffyRecalculatedFromSensor(RestoreEntity, SensorEntity):  # type: ignore[misc]
    """Global timestamp of the earliest slot touched by the most recent
    recalculation (ADR-012), and the place where Effy publishes its
    configuration for other integrations (ADR-021).

    Unlike EffySensor/EffyDerivedPowerSensor, this one *is* live-updated
    even with the live path off: it subscribes to the coordinator's
    ``subscribe_recalculated_from`` channel, which both recalculation entry
    points (the slot job and the manual history rewrite) push to as their
    **closing step**, after their statistics and states are final. One per
    config entry — not tied to any single source sensor.

    Attributes (ADR-021): ``schema_version``, ``max_history_days`` and the
    ``sensors`` list of the registered Effy sensors, refreshed only in the
    closing step. ``force_update`` makes every closing step fire a
    ``state_changed`` event, even for an equal timestamp and equal attributes.
    After a reboot the state and the attributes come back as they were, marked
    by ``restored_as_of`` and ``restored_at`` until the next closing step.
    """

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_force_update = True
    _attr_name = "Recalculated from"

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: EffyCoordinator,
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._attr_unique_id = f"{entry.entry_id}_recalculated_from"
        self._attr_native_value: datetime | None = None
        # Until the first closing step (or a restore) ``sensors`` is absent: a
        # consumer reads that as "not ready yet" (ADR-021 §6).
        self._attrs: dict[str, Any] = base_attributes(_max_history_days(entry))
        self._unsub_coordinator: Callable[[], None] | None = None

    @property
    def unique_id(self) -> str:
        return self._attr_unique_id or ""

    @property
    def entity_id(self) -> str:
        return EFFY_RECALCULATED_FROM_ENTITY_ID

    @entity_id.setter
    def entity_id(self, value: str) -> None:
        pass

    @property
    def device_info(self) -> DeviceInfo:
        return _device_info(self._entry)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self._attrs

    async def async_added_to_hass(self) -> None:
        """Restore the last state, then subscribe to the closing-step channel.

        Restoring comes first, so a push can never be overwritten by it. If a
        recalculation already finished before this entity was added (shortly
        after a restart, while platform setup is still in progress), only the
        timestamp is taken over: the descriptors of the other sensors may not be
        registered yet, so the restored attributes stay until the next closing
        step writes the complete list.
        """
        await super().async_added_to_hass()
        await self._async_restore()
        self._unsub_coordinator = self._coordinator.subscribe_recalculated_from(
            self._on_recalculated_from
        )
        if self._coordinator.recalculated_from is not None:
            self._attr_native_value = self._coordinator.recalculated_from

    async def _async_restore(self) -> None:
        """Take over the previous state and attributes, marked as restored (ADR-021 §6).

        Everything is restored as it was, ``sensors`` included. A previous state
        without usable attributes (the first start after the upgrade) keeps the
        current scalars and has no ``sensors``. ``restored_as_of`` is the previous
        state's own ``restored_as_of`` if it carried one, else its ``last_updated``.
        No usable previous state (``unknown``, ``unavailable``, absent, not a
        timestamp) restores nothing.
        """
        last = await self.async_get_last_state()
        if last is None or last.state in _NO_STATE:
            return
        try:
            restored = datetime.fromisoformat(last.state)
        except ValueError:
            return
        attrs = self._attrs
        schema_version = last.attributes.get(EFFY_ATTR_SCHEMA_VERSION)
        if isinstance(schema_version, int) and not isinstance(schema_version, bool):
            attrs[EFFY_ATTR_SCHEMA_VERSION] = schema_version
        max_history_days = last.attributes.get(EFFY_ATTR_MAX_HISTORY_DAYS)
        if isinstance(max_history_days, int) and not isinstance(max_history_days, bool):
            attrs[EFFY_ATTR_MAX_HISTORY_DAYS] = max_history_days
        # A set stored before version 2 comes back as it was (its flat list of sensors, no
        # ``sources``); the next closing step writes the version 2 shapes (ADR-021 section 6).
        sensors = last.attributes.get(EFFY_ATTR_SENSORS)
        if isinstance(sensors, list) and all(isinstance(s, dict) for s in sensors):
            attrs[EFFY_ATTR_SENSORS] = [dict(s) for s in sensors]
        sources = last.attributes.get(EFFY_ATTR_SOURCES)
        if isinstance(sources, dict) and all(
            isinstance(k, str) and isinstance(v, list) and all(isinstance(i, str) for i in v)
            for k, v in sources.items()
        ):
            attrs[EFFY_ATTR_SOURCES] = {k: list(v) for k, v in sources.items()}
        # The data age: a state restored twice (a second reboot before any closing step)
        # still says when the data was last written for real, not when it was restored.
        as_of = last.attributes.get(EFFY_ATTR_RESTORED_AS_OF)
        attrs[EFFY_ATTR_RESTORED_AS_OF] = (
            as_of if isinstance(as_of, str) else last.last_updated.isoformat()
        )
        attrs[EFFY_ATTR_RESTORED_AT] = _utcnow().isoformat()
        self._attr_native_value = restored

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub_coordinator is not None:
            self._unsub_coordinator()
            self._unsub_coordinator = None

    @callback  # type: ignore[untyped-decorator]
    def _on_recalculated_from(self, ts: datetime) -> None:
        """The closing step of a recalculation: new state, fresh attributes, no
        ``restored_*`` (ADR-021 §4)."""
        self._attr_native_value = ts
        self._attrs = published_attributes(
            self._coordinator.published_descriptors(), _max_history_days(self._entry)
        )
        self.async_write_ha_state()


class _StandbyExtraData(ExtraStoredData):  # type: ignore[misc]
    """What the standby sensor stores beside its state: the exact estimate and the
    machine's aggregates (``calculation.drain_restore_data``), not the rounded state."""

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def as_dict(self) -> dict[str, Any]:
        return dict(self._data)


class EffyStandbyPowerSensor(RestoreEntity, SensorEntity):  # type: ignore[misc]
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
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._attr_unique_id = standby_unique_id(entry)
        self._drain: DrainState | None = None
        self._unsub_coordinator: Callable[[], None] | None = None
        self._unregister_published: Callable[[], None] | None = None

    @property
    def unique_id(self) -> str:
        return self._attr_unique_id or ""

    @property
    def entity_id(self) -> str:
        return EFFY_STANDBY_POWER_ENTITY_ID

    @entity_id.setter
    def entity_id(self, value: str) -> None:
        pass

    @property
    def device_info(self) -> DeviceInfo:
        return _device_info(self._entry)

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
    def extra_restore_state_data(self) -> _StandbyExtraData | None:
        if self._drain is None:
            return None
        return _StandbyExtraData(drain_restore_data(self._drain))

    async def async_added_to_hass(self) -> None:
        """Restore, then hand the coordinator the restored aggregates and subscribe.

        The coordinator feeds its machine only after this ran, so the first
        replay starts from the restored estimate instead of counting twice. The
        replay itself happens later inside a slot job: nothing here waits for the
        recorder, so Home Assistant's startup is never blocked (ADR-018 §6).
        """
        await super().async_added_to_hass()
        last = await self.async_get_last_extra_data()
        self._drain = self._coordinator.restore_standby(last.as_dict() if last else None)
        self._unsub_coordinator = self._coordinator.subscribe_standby(self._on_standby)
        self._unregister_published = self._coordinator.register_published(
            describe_standby(self.entity_id)
        )

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub_coordinator is not None:
            self._unsub_coordinator()
            self._unsub_coordinator = None
        if self._unregister_published is not None:
            self._unregister_published()
            self._unregister_published = None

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


class _EfficiencyExtraData(ExtraStoredData):  # type: ignore[misc]
    """What an efficiency sensor stores beside its state: the machine's whole state
    (``calculation.run_restore_data``) with the exact sums, not the rounded state."""

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def as_dict(self) -> dict[str, Any]:
        return dict(self._data)


class EffyEfficiencySensor(RestoreEntity, SensorEntity):  # type: ignore[misc]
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
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._kind = kind
        self._entity_id, _key, self._series, self._attr_name = _EFFICIENCY_KINDS[kind]
        self._attr_unique_id = _efficiency_unique_id(entry, kind)
        self._machine: RunState | None = None
        self._unsub_coordinator: Callable[[], None] | None = None
        self._unsub_standby: Callable[[], None] | None = None
        self._unregister_published: Callable[[], None] | None = None

    @property
    def unique_id(self) -> str:
        return self._attr_unique_id or ""

    @property
    def entity_id(self) -> str:
        return self._entity_id

    @entity_id.setter
    def entity_id(self, value: str) -> None:
        pass

    @property
    def device_info(self) -> DeviceInfo:
        return _device_info(self._entry)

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
    def extra_restore_state_data(self) -> _EfficiencyExtraData | None:
        if self._machine is None:
            return None
        return _EfficiencyExtraData(run_restore_data(self._machine))

    async def async_added_to_hass(self) -> None:
        """Restore, hand the coordinator the restored machine, subscribe and publish.

        The coordinator feeds its machine only after this ran, so the first catch-up
        starts from the restored state instead of counting twice. The catch-up itself
        happens later inside a slot job: nothing here waits for the recorder, so Home
        Assistant's startup is never blocked.
        """
        await super().async_added_to_hass()
        last = await self.async_get_last_extra_data()
        self._machine = self._coordinator.restore_efficiency(last.as_dict() if last else None)
        self._unsub_coordinator = self._coordinator.subscribe_efficiency(self._on_machine)
        # The standby sensor's first value makes this one available (ADR-023 §2).
        self._unsub_standby = self._coordinator.subscribe_standby(self._on_standby)
        self._unregister_published = self._coordinator.register_published(
            describe_efficiency(self.entity_id, self._series)
        )

    async def async_will_remove_from_hass(self) -> None:
        for attribute in ("_unsub_coordinator", "_unsub_standby", "_unregister_published"):
            undo = getattr(self, attribute)
            if undo is not None:
                undo()
                setattr(self, attribute, None)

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


class _BatteryEfficiencyExtraData(ExtraStoredData):  # type: ignore[misc]
    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def as_dict(self) -> dict[str, Any]:
        return dict(self._data)


class EffyBatteryEfficiencySensor(RestoreEntity, SensorEntity):  # type: ignore[misc]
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
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._machine: BatteryState | None = coordinator.battery_state
        self._unsub_coordinator: Callable[[], None] | None = None
        self._unsub_limits: Callable[[], None] | None = None
        self._unregister_published: Callable[[], None] | None = None

    @property
    def unique_id(self) -> str:
        return _battery_efficiency_unique_id(self._entry)

    @property
    def entity_id(self) -> str:
        return EFFY_BATTERY_EFFICIENCY_ENTITY_ID

    @entity_id.setter
    def entity_id(self, value: str) -> None:
        pass

    @property
    def device_info(self) -> DeviceInfo:
        return _device_info(self._entry)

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
    def extra_restore_state_data(self) -> _BatteryEfficiencyExtraData | None:
        if self._machine is None:
            return None
        return _BatteryEfficiencyExtraData(
            {**battery_restore_data(self._machine), **self._coordinator.soc_limits_restore_data()}
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_extra_data()
        self._machine = self._coordinator.restore_battery(last.as_dict() if last else None)
        self._unsub_coordinator = self._coordinator.subscribe_battery(self._on_battery)
        self._unsub_limits = self._coordinator.subscribe_soc_limits(self._on_soc_limits)
        self._unregister_published = self._coordinator.register_published(
            describe_efficiency(self.entity_id, EFFY_SERIES_BATTERY)
        )

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub_limits is not None:
            self._unsub_limits()
            self._unsub_limits = None
        if self._unsub_coordinator is not None:
            self._unsub_coordinator()
            self._unsub_coordinator = None
        if self._unregister_published is not None:
            self._unregister_published()
            self._unregister_published = None

    @callback  # type: ignore[untyped-decorator]
    def _on_soc_limits(self) -> None:
        """The BMS's min or max SoC changed: the bands that count changed with it."""
        self.async_write_ha_state()

    @callback  # type: ignore[untyped-decorator]
    def _on_battery(self, state: BatteryState) -> None:
        self._machine = state
        self.async_write_ha_state()


class EffyBatteryCapacitySensor(RestoreEntity, SensorEntity):  # type: ignore[misc]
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
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._machine: BatteryState | None = coordinator.battery_state
        self._unsub_coordinator: Callable[[], None] | None = None
        self._unsub_limits: Callable[[], None] | None = None
        self._unregister_published: Callable[[], None] | None = None

    @property
    def unique_id(self) -> str:
        return _battery_capacity_unique_id(self._entry)

    @property
    def entity_id(self) -> str:
        return EFFY_BATTERY_CAPACITY_ENTITY_ID

    @entity_id.setter
    def entity_id(self, value: str) -> None:
        pass

    @property
    def device_info(self) -> DeviceInfo:
        return _device_info(self._entry)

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
    def extra_restore_state_data(self) -> _BatteryEfficiencyExtraData | None:
        if self._machine is None:
            return None
        return _BatteryEfficiencyExtraData(
            {**battery_restore_data(self._machine), **self._coordinator.soc_limits_restore_data()}
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_extra_data()
        self._machine = self._coordinator.restore_battery(last.as_dict() if last else None)
        self._unsub_coordinator = self._coordinator.subscribe_battery(self._on_battery)
        self._unsub_limits = self._coordinator.subscribe_soc_limits(self._on_soc_limits)
        self._unregister_published = self._coordinator.register_published(
            describe_capacity(self.entity_id)
        )

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub_limits is not None:
            self._unsub_limits()
            self._unsub_limits = None
        if self._unsub_coordinator is not None:
            self._unsub_coordinator()
            self._unsub_coordinator = None
        if self._unregister_published is not None:
            self._unregister_published()
            self._unregister_published = None

    @callback  # type: ignore[untyped-decorator]
    def _on_soc_limits(self) -> None:
        """The BMS's min or max SoC changed: the bands that count changed with it."""
        self.async_write_ha_state()

    @callback  # type: ignore[untyped-decorator]
    def _on_battery(self, state: BatteryState) -> None:
        self._machine = state
        self.async_write_ha_state()


class _RoundtripExtraData(ExtraStoredData):  # type: ignore[misc]
    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def as_dict(self) -> dict[str, Any]:
        return dict(self._data)


class EffyRoundtripEfficiencySensor(RestoreEntity, SensorEntity):  # type: ignore[misc]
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
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._run_machine: RunState | None = coordinator.efficiency_state
        self._battery_machine: BatteryState | None = coordinator.battery_state
        self._standby = coordinator.standby_state
        self._unsubscribers: list[Callable[[], None]] = []
        self._unregister_published: Callable[[], None] | None = None

    @property
    def unique_id(self) -> str:
        return _roundtrip_efficiency_unique_id(self._entry)

    @property
    def entity_id(self) -> str:
        return EFFY_ROUNDTRIP_EFFICIENCY_ENTITY_ID

    @entity_id.setter
    def entity_id(self, value: str) -> None:
        pass

    @property
    def device_info(self) -> DeviceInfo:
        return _device_info(self._entry)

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
    def extra_restore_state_data(self) -> _RoundtripExtraData | None:
        if self._run_machine is None or self._battery_machine is None:
            return None
        return _RoundtripExtraData(
            {
                "efficiency": run_restore_data(self._run_machine),
                "battery": {
                    **battery_restore_data(self._battery_machine),
                    **self._coordinator.soc_limits_restore_data(),
                },
            }
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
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
        self._unsubscribers = [
            self._coordinator.subscribe_efficiency(self._on_efficiency),
            self._coordinator.subscribe_battery(self._on_battery),
            self._coordinator.subscribe_standby(self._on_standby),
            self._coordinator.subscribe_soc_limits(self._on_soc_limits),
        ]
        self._unregister_published = self._coordinator.register_published(
            describe_efficiency(self.entity_id, EFFY_SERIES_ROUNDTRIP)
        )

    async def async_will_remove_from_hass(self) -> None:
        for unsubscribe in self._unsubscribers:
            unsubscribe()
        self._unsubscribers.clear()
        if self._unregister_published is not None:
            self._unregister_published()
            self._unregister_published = None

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


class EffyLossFitSensor(SensorEntity):  # type: ignore[misc]
    """The loss fit diagnostic sensor (ADR-030 decision 5, TASK-0062).

    The state is the number of elements (inputs and outputs) with a fit; the attributes hold,
    per input, ``a``, ``c``, the slots it rests on, the interval of each and whether it sits at
    its bound, per output the same for ``a``, and for a PV string its noise level gate and
    offset and the histogram the gate was read from. The coordinator computes it, on the
    schedule of the noise levels (decision 3); the sensor only shows the last publication,
    which it takes from the coordinator when it is added. The fit is never applied to a value.
    It is unavailable until the first publication, and recorded like the other Effy sensors.
    """

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_translation_key = LOSS_FIT_KEY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: EffyCoordinator,
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._published: LossPublished | None = None
        self._unsub_coordinator: Callable[[], None] | None = None
        self._unregister_published: Callable[[], None] | None = None

    @property
    def unique_id(self) -> str:
        return _loss_fit_unique_id(self._entry)

    @property
    def entity_id(self) -> str:
        return EFFY_LOSS_FIT_ENTITY_ID

    @entity_id.setter
    def entity_id(self, value: str) -> None:
        pass

    @property
    def device_info(self) -> DeviceInfo:
        return _device_info(self._entry)

    @property
    def available(self) -> bool:
        return self._published is not None

    @property
    def native_value(self) -> int | None:
        return None if self._published is None else self._published.count

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        return None if self._published is None else dict(self._published.attributes)

    async def async_added_to_hass(self) -> None:
        self._published = self._coordinator.loss_published
        self._unsub_coordinator = self._coordinator.subscribe_loss(self._on_loss)
        self._unregister_published = self._coordinator.register_published(
            describe_loss_fit(self.entity_id)
        )

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub_coordinator is not None:
            self._unsub_coordinator()
            self._unsub_coordinator = None
        if self._unregister_published is not None:
            self._unregister_published()
            self._unregister_published = None

    @callback  # type: ignore[untyped-decorator]
    def _on_loss(self, published: LossPublished) -> None:
        self._published = published
        self.async_write_ha_state()
