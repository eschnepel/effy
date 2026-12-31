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

from typing import Any
from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import slugify
from ..const import (
    ADDITIONAL_UNIQUE_ID_MARKER,
    HOUSEHOLD_CONSUMPTION_TODAY_UNIQUE_ID_SUFFIX,
    HOUSEHOLD_CONSUMPTION_TOTAL_UNIQUE_ID_SUFFIX,
    HOUSEHOLD_UNIQUE_ID_MARKER,
    DOMAIN,
    NOISE_DEDUCTED_SUFFIX,
    PV_DELTA_INTEGRAL_TODAY_SUFFIX,
    PV_DELTA_TODAY_UNIQUE_ID_SUFFIX,
    PV_DELTA_TOTAL_UNIQUE_ID_SUFFIX,
)
from ..coordinator import EffyCoordinator
from ..delta_integrals import TODAY, TOTAL
from ..inputs import all_input_ids
from ..inputs import output_ids as configured_output_ids
from ..sensor_utils import get_sensor_meta, is_energy_family
from ..calculation import DrainState
from ..catalog import describe_source_series
from ..const import PV_SHARE_ENTITY_ID
from .base import (
    EffyEntity,
    EffyExtraData,
    _NO_STATE,
    _async_restore_measurement,
    _device_info,
    _max_history_days,
    _series_device_class,
    _source_descriptor,
    household_consumption_unique_id,
    pv_share_unique_id,
    pv_sum_unique_id,
    standby_unique_id,
)
from .series import (
    EffyDerivedPowerSensor,
    EffyHouseholdConsumptionSensor,
    EffyNoiseDeductedSensor,
    EffyPushSensor,
    EffyPvShareSensor,
    EffyPvSumSensor,
    EffySensor,
    EffySmoothedSensor,
    _EFFECTIVE_ATTRIBUTE_KEYS,
)
from .integrals import (
    EffyDeltaIntegralSensor,
    EffyPvDeltaIntegralSensor,
    _DELTA_UNITS,
    _parse_last_reset,
)
from .estimates import (
    EffyBatteryCapacitySensor,
    EffyBatteryEfficiencySensor,
    EffyEfficiencySensor,
    EffyRoundtripEfficiencySensor,
    EffyStandbyPowerSensor,
    _EFFICIENCY_KINDS,
    _battery_capacity_unique_id,
    _battery_efficiency_unique_id,
    _efficiency_unique_id,
    _roundtrip_efficiency_unique_id,
)
from .diagnostics import (
    EffyLossFitSensor,
    EffyRecalculatedFromSensor,
    _loss_fit_unique_id,
    _utcnow,
)

__all__ = [
    "PV_SHARE_ENTITY_ID",
    "DrainState",
    "describe_source_series",
    "EffyBatteryCapacitySensor",
    "EffyBatteryEfficiencySensor",
    "EffyDeltaIntegralSensor",
    "EffyDerivedPowerSensor",
    "EffyEfficiencySensor",
    "EffyEntity",
    "EffyExtraData",
    "EffyHouseholdConsumptionSensor",
    "EffyLossFitSensor",
    "EffyNoiseDeductedSensor",
    "EffyPushSensor",
    "EffyPvDeltaIntegralSensor",
    "EffyPvShareSensor",
    "EffyPvSumSensor",
    "EffyRecalculatedFromSensor",
    "EffyRoundtripEfficiencySensor",
    "EffySensor",
    "EffySmoothedSensor",
    "EffyStandbyPowerSensor",
    "_DELTA_UNITS",
    "_EFFECTIVE_ATTRIBUTE_KEYS",
    "_EFFICIENCY_KINDS",
    "_NO_STATE",
    "_add_late_derived_entities",
    "_async_restore_measurement",
    "_battery_capacity_unique_id",
    "_battery_efficiency_entities",
    "_battery_efficiency_unique_id",
    "_build_derived_entities",
    "_device_info",
    "_efficiency_entities",
    "_efficiency_unique_id",
    "_household_consumption_entities",
    "_household_consumption_integral_entities",
    "_loss_fit_entities",
    "_loss_fit_unique_id",
    "_max_history_days",
    "_noise_deducted_entities",
    "_parse_last_reset",
    "_pv_delta_entities",
    "_pv_share_entities",
    "_pv_sum_entities",
    "_remove_dropped_additional_entities",
    "_remove_dropped_household_entities",
    "_remove_dropped_marked_entities",
    "_roundtrip_efficiency_unique_id",
    "_series_device_class",
    "_source_descriptor",
    "_standby_entities",
    "_utcnow",
    "async_setup_entry",
    "household_consumption_unique_id",
    "pv_share_unique_id",
    "pv_sum_unique_id",
    "standby_unique_id",
]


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
