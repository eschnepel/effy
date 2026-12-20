"""Input sensors by role (PV / BMS) and the silent migration of the old key.

ADR-019 splits Effy's one mixed list of input sensors into PV inputs and BMS
inputs; ADR-023 decision 1 replaces the BMS list and the output list by one
optional sensor per BMS counter (grid import, discharge, charge, grid export).
The calculation does not change: the waterfall (ADR-001) sees one mixed pool of
inputs and the outputs, so every consumer that only needs "all inputs" uses
``all_input_ids``; the roles are exposed separately for the standby power sensor
(ADR-018) and the efficiency sensors (ADR-023).

Pure functions over the entry's options mapping; only ``const`` is imported, so
the module is testable without Home Assistant.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .const import (
    CONF_ADDITIONAL_SENSORS,
    CONF_CHARGE_SENSOR,
    CONF_DISCHARGE_SENSOR,
    CONF_EPS_SENSOR,
    CONF_GRID_EXPORT_SENSOR,
    CONF_GRID_IMPORT_SENSOR,
    CONF_HOUSEHOLD_EXPORT_SENSOR,
    CONF_HOUSEHOLD_IMPORT_SENSOR,
    CONF_INSTALLED_CAPACITY_SENSOR,
    CONF_MAX_SOC_SENSOR,
    CONF_MIN_SOC_SENSOR,
    CONF_NOISE_OFFSET_PERCENTILE,
    CONF_NOISE_OFFSET_SCORE,
    CONF_NOISE_OFFSET_SEARCH,
    CONF_PV_INPUT_SENSORS,
    CONF_PV_NOISE_DEDUCTION,
    CONF_SOC_SENSOR,
    DEFAULT_NOISE_OFFSET_PERCENTILE,
    DEFAULT_NOISE_OFFSET_SCORE,
    DEFAULT_NOISE_OFFSET_SEARCH,
    NOISE_OFFSET_SCORE_CHOICES,
    NOISE_OFFSET_SEARCH_CHOICES,
    DEFAULT_PV_NOISE_DEDUCTION,
)

# The single input list of every entry created before ADR-019. Read only by
# the migration below; nothing else may use it.
LEGACY_CONF_INPUT_SENSORS = "input_sensors"


def pv_input_ids(options: Mapping[str, Any]) -> list[str]:
    """Source entity IDs of the PV inputs (a copy; empty when unset)."""
    return list(options.get(CONF_PV_INPUT_SENSORS, []))


def _role_id(options: Mapping[str, Any], key: str) -> str | None:
    """The entity ID assigned to one role, or ``None`` when unset (or emptied)."""
    value = options.get(key)
    return str(value) if value else None


def grid_import_id(options: Mapping[str, Any]) -> str | None:
    """The grid import counter (a BMS input), or ``None``."""
    return _role_id(options, CONF_GRID_IMPORT_SENSOR)


def discharge_id(options: Mapping[str, Any]) -> str | None:
    """The discharge counter (a BMS input), or ``None``."""
    return _role_id(options, CONF_DISCHARGE_SENSOR)


def charge_id(options: Mapping[str, Any]) -> str | None:
    """The charge counter (a BMS output), or ``None``."""
    return _role_id(options, CONF_CHARGE_SENSOR)


def grid_export_id(options: Mapping[str, Any]) -> str | None:
    """The grid export counter (a BMS output), or ``None``."""
    return _role_id(options, CONF_GRID_EXPORT_SENSOR)


def soc_id(options: Mapping[str, Any]) -> str | None:
    """The state-of-charge sensor of the battery efficiency (ADR-023), or ``None``."""
    return _role_id(options, CONF_SOC_SENSOR)


def min_soc_id(options: Mapping[str, Any]) -> str | None:
    """The BMS's minimum-state-of-charge sensor, or ``None``."""
    return _role_id(options, CONF_MIN_SOC_SENSOR)


def installed_capacity_id(options: Mapping[str, Any]) -> str | None:
    """The BMS's installed-capacity sensor (ADR-023 decision 15), or ``None``."""
    return _role_id(options, CONF_INSTALLED_CAPACITY_SENSOR)


def max_soc_id(options: Mapping[str, Any]) -> str | None:
    """The BMS's maximum-state-of-charge sensor, or ``None``."""
    return _role_id(options, CONF_MAX_SOC_SENSOR)


def eps_id(options: Mapping[str, Any]) -> str | None:
    """The EPS/UPS sensor (ADR-026), a signed power sensor, or ``None``.

    Neither a PV input nor a BMS counter: it is in none of ``pv_input_ids``,
    ``bms_input_ids`` and ``output_ids``. It is the last member of ``all_input_ids``; the slot
    loop splits its signed value into an EPS input and an EPS output.
    """
    return _role_id(options, CONF_EPS_SENSOR)


def _roles_other_than_household(options: Mapping[str, Any]) -> set[str]:
    """Every sensor that has a role of its own: PV inputs, BMS counters, EPS, SoC, min/max SoC."""
    return {
        *pv_input_ids(options),
        *bms_input_ids(options),
        *output_ids(options),
        *(
            i
            for i in (
                eps_id(options),
                soc_id(options),
                min_soc_id(options),
                max_soc_id(options),
                installed_capacity_id(options),
            )
            if i
        ),
    }


def household_import_id(options: Mapping[str, Any]) -> str | None:
    """The household import sensor (ADR-029), or ``None``.

    The household meter's import reading. A sensor that also has another role (a PV input, a BMS
    counter, the EPS sensor, the state of charge or its limits) is *not* a household sensor:
    the options flow refuses it, and a hand-edited entry must not give two Effy series one
    statistic ID (ADR-019 amendment 2026-11-13: a sensor has one role).
    """
    entity_id = _role_id(options, CONF_HOUSEHOLD_IMPORT_SENSOR)
    if entity_id is None or entity_id in _roles_other_than_household(options):
        return None
    return entity_id


def household_export_id(options: Mapping[str, Any]) -> str | None:
    """The household export sensor (ADR-029), or ``None``.

    Without a household import there is no household sensor at all (decision 1), so a household
    export beside none is ``None``; so is one that has another role or is the household import
    itself (a hand-edited entry; the options flow refuses all three).
    """
    entity_id = _role_id(options, CONF_HOUSEHOLD_EXPORT_SENSOR)
    household_import = household_import_id(options)
    if (
        entity_id is None
        or household_import is None
        or entity_id == household_import
        or entity_id in _roles_other_than_household(options)
    ):
        return None
    return entity_id


def household_ids(options: Mapping[str, Any]) -> list[str]:
    """The household sensors: the import first, then the export (set ones only)."""
    return [i for i in (household_import_id(options), household_export_id(options)) if i]


def household_import_is_signed(options: Mapping[str, Any]) -> bool:
    """True when a power-family household import series is signed (ADR-029 decision 2).

    With a household import and no household export sensor, a negative part of the import
    reading is the household export, so the *smoothed* series of the import sensor is kept
    signed (not clamped) and TASK-0049 splits it. With a household export sensor each sensor is
    taken as it is and a negative reading counts as 0 where the series is used. The series
    Effy writes is the measured one in both cases: the rule only says how it is read. It
    concerns the smoothed series of a power-family sensor; an energy counter has no sign.
    """
    return household_import_id(options) is not None and household_export_id(options) is None


def additional_ids(options: Mapping[str, Any]) -> list[str]:
    """The additional sensors (ADR-028), in the saved order, each once; empty when unset.

    A sensor in the list gets the series of an input (a derived power or a smoothed series) and
    is in no formula. A sensor that also has a role (a PV input, a BMS counter, the EPS sensor,
    the state of charge, its limits or, since ADR-029, a household sensor) is *not* an
    additional one: the options flow refuses it, and a hand-edited entry must not give two Effy
    entities one unique ID (decision 3).
    """
    roles = {*_roles_other_than_household(options), *household_ids(options)}
    result: list[str] = []
    for entity_id in options.get(CONF_ADDITIONAL_SENSORS) or []:
        if entity_id and entity_id not in roles and entity_id not in result:
            result.append(str(entity_id))
    return result


def series_only_ids(options: Mapping[str, Any]) -> list[str]:
    """Every sensor that gets the series of an input and is in no formula (ADR-028, ADR-029).

    The additional sensors first, then the household sensors. History reads, converts and
    smooths them with the inputs and keeps them out of the waterfall's slot union.
    """
    return [*additional_ids(options), *household_ids(options)]


def bms_input_ids(options: Mapping[str, Any]) -> list[str]:
    """Source entity IDs of the BMS inputs: grid import first, then discharge (set ones only)."""
    return [i for i in (grid_import_id(options), discharge_id(options)) if i]


def output_ids(options: Mapping[str, Any]) -> list[str]:
    """Source entity IDs of the BMS outputs: charge first, then grid export (set ones only)."""
    return [i for i in (charge_id(options), grid_export_id(options)) if i]


def all_input_ids(options: Mapping[str, Any]) -> list[str]:
    """Every input, PV first, the EPS sensor last: the mixed pool the waterfall works on.

    The result of the calculation does not depend on this order (equal values
    get equal shares, ADR-001); it only fixes the order entities are created in. The EPS
    sensor (ADR-026) is a member because it is an input half of the time and must be fetched,
    smoothed and published like any power-family input; it is *not* in ``output_ids``, since
    the slot loop turns its signed value into the two halves (``split_eps_readings``).
    """
    eps = eps_id(options)
    return pv_input_ids(options) + bms_input_ids(options) + ([eps] if eps else [])


def pv_noise_deduction_on(options: Mapping[str, Any]) -> bool:
    """The noise switch (ADR-030 decision 8): ``False`` for an entry that never saved it."""
    return bool(options.get(CONF_PV_NOISE_DEDUCTION, DEFAULT_PV_NOISE_DEDUCTION))


def noise_offset_percentile(options: Mapping[str, Any]) -> int:
    """The noise level offset percentile ``d`` (ADR-030 decision 2): 20 for an entry without it."""
    return int(options.get(CONF_NOISE_OFFSET_PERCENTILE, DEFAULT_NOISE_OFFSET_PERCENTILE))


def noise_offset_search(options: Mapping[str, Any]) -> str:
    """The search of the offset percentile candidates (ADR-030 decision 6, Amendment
    2026-12-18): ``wider_gap`` for an entry without it or with a value that is none of the
    choices."""
    value = options.get(CONF_NOISE_OFFSET_SEARCH, DEFAULT_NOISE_OFFSET_SEARCH)
    return value if value in NOISE_OFFSET_SEARCH_CHOICES else DEFAULT_NOISE_OFFSET_SEARCH


def noise_offset_score(options: Mapping[str, Any]) -> str:
    """The slots the offset percentile candidates are scored on (ADR-030 decision 6, Amendment
    2026-12-19): ``pv_slots`` for an entry without it or with a value that is none of the
    choices."""
    value = options.get(CONF_NOISE_OFFSET_SCORE, DEFAULT_NOISE_OFFSET_SCORE)
    return value if value in NOISE_OFFSET_SCORE_CHOICES else DEFAULT_NOISE_OFFSET_SCORE


def formula_signature(options: Mapping[str, Any]) -> dict[str, Any]:
    """The sensors that make up the formula (ADR-027 decision 6): what a recalculation depends on.

    The PV inputs (a sorted list: their order does not matter), grid import, discharge, charge,
    grid export and the EPS sensor, ``None`` where a role is unset, the additional sensors
    (ADR-028, a sorted list, empty when there are none) and the household import and export
    (ADR-029 decision 6, ``None`` when unset); keyed by the option each comes from. A
    change of any of them changes what the history is, so Effy recalculates it by itself at
    setup; a change of anything else (history days, SoC, its limits, debug
    export, the noise switch and its offset percentile: the levels freeze at the switch and the
    history changes only on Re-calculate History, ADR-030 decision 3) does not. JSON-safe: it is
    kept in the entry's data and compared after a round trip
    through the store.
    """
    return {
        CONF_PV_INPUT_SENSORS: sorted(set(pv_input_ids(options))),
        CONF_GRID_IMPORT_SENSOR: grid_import_id(options),
        CONF_DISCHARGE_SENSOR: discharge_id(options),
        CONF_CHARGE_SENSOR: charge_id(options),
        CONF_GRID_EXPORT_SENSOR: grid_export_id(options),
        CONF_EPS_SENSOR: eps_id(options),
        CONF_ADDITIONAL_SENSORS: sorted(additional_ids(options)),
        CONF_HOUSEHOLD_IMPORT_SENSOR: household_import_id(options),
        CONF_HOUSEHOLD_EXPORT_SENSOR: household_export_id(options),
    }


def signature_pv_inputs(signature: Mapping[str, Any] | None) -> list[str] | None:
    """The PV inputs a stored signature was made for; ``None`` when it does not say.

    ``None`` is *unknown*, not *no PV inputs* (which is ``[]``): an entry that never stored a
    signature has none, and so does anything that is not a signature.
    """
    if not isinstance(signature, Mapping):
        return None
    pv = signature.get(CONF_PV_INPUT_SENSORS)
    if not isinstance(pv, list):
        return None
    return [str(entity_id) for entity_id in pv]


def consumption_inputs(options: Mapping[str, Any]) -> tuple[str | None, ...]:
    """The sensors the household consumption depends on, as ``inputs`` reads them (ADR-029).

    The household import and export, the system's grid import and grid export counters and the
    EPS sensor, ``None`` where one is unset. A change of any of them changes the consumption
    series over the whole history, so the consumption energy sensors are derived again
    (TASK-0050); the PV inputs, the discharge and the charge counter are not in the formula.
    """
    return (
        household_import_id(options),
        household_export_id(options),
        grid_import_id(options),
        grid_export_id(options),
        eps_id(options),
    )


def signature_consumption_inputs(
    signature: Mapping[str, Any] | None,
) -> tuple[str | None, ...] | None:
    """The consumption inputs a stored signature was made for; ``None`` when it does not say.

    ``None`` is *unknown*: an entry that never stored a signature, or one stored before the
    household sensors existed (no household key), has no consumption energy sensor either.
    Otherwise the five values of ``consumption_inputs`` in the same order.
    """
    if not isinstance(signature, Mapping) or CONF_HOUSEHOLD_IMPORT_SENSOR not in signature:
        return None
    keys = (
        CONF_HOUSEHOLD_IMPORT_SENSOR,
        CONF_HOUSEHOLD_EXPORT_SENSOR,
        CONF_GRID_IMPORT_SENSOR,
        CONF_GRID_EXPORT_SENSOR,
        CONF_EPS_SENSOR,
    )
    return tuple(None if signature.get(key) is None else str(signature.get(key)) for key in keys)


def legacy_inputs_were_moved(options: Mapping[str, Any]) -> bool:
    """True when ``migrate_legacy_input_options`` moves the old list into the PV list.

    False when there is no old key, or when a new key (the PV list or one of the
    four counters) is already present (the new keys win and the old key is only
    dropped). The ADR-019 keys ``bms_input_sensors`` and ``output_sensors`` are not
    new keys: they are ignored (ADR-023 decision 1).
    """
    return LEGACY_CONF_INPUT_SENSORS in options and not any(
        key in options
        for key in (
            CONF_PV_INPUT_SENSORS,
            CONF_GRID_IMPORT_SENSOR,
            CONF_DISCHARGE_SENSOR,
            CONF_CHARGE_SENSOR,
            CONF_GRID_EXPORT_SENSOR,
        )
    )


def migrate_legacy_input_options(options: Mapping[str, Any]) -> dict[str, Any] | None:
    """The options of an entry with the old ``input_sensors`` key, migrated (ADR-019 D4).

    Returns ``None`` when the entry has no old key (nothing to write). Otherwise
    a new dict without the old key: if no new key is present, the old list
    becomes ``pv_input_sensors`` — the human assigns the four BMS counters in the
    options flow, and until then the entry refuses to set up (ADR-023 decision 1);
    if a new key is already present, the new keys win and the old list is dropped
    unread. The given mapping is never mutated.
    """
    if LEGACY_CONF_INPUT_SENSORS not in options:
        return None
    migrated = {key: value for key, value in options.items() if key != LEGACY_CONF_INPUT_SENSORS}
    if legacy_inputs_were_moved(options):
        migrated[CONF_PV_INPUT_SENSORS] = list(options[LEGACY_CONF_INPUT_SENSORS])
    return migrated
