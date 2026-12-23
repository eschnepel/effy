"""Config flow for Effy integration."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CONF_ADDITIONAL_SENSORS,
    CONF_CHARGE_SENSOR,
    CONF_DEBUG_EXPORT,
    CONF_DISCHARGE_SENSOR,
    CONF_EPS_SENSOR,
    CONF_GRID_EXPORT_SENSOR,
    CONF_GRID_IMPORT_SENSOR,
    CONF_HOUSEHOLD_EXPORT_SENSOR,
    CONF_HOUSEHOLD_IMPORT_SENSOR,
    CONF_MAX_HISTORY_DAYS,
    CONF_INSTALLED_CAPACITY_SENSOR,
    CONF_MAX_SOC_SENSOR,
    CONF_MIN_SOC_SENSOR,
    CONF_NOISE_OFFSET_PERCENTILE,
    CONF_NOISE_OFFSET_SCORE,
    CONF_NOISE_OFFSET_SEARCH,
    CONF_PV_INPUT_SENSORS,
    CONF_PV_NOISE_DEDUCTION,
    CONF_SOC_SENSOR,
    DEFAULT_MAX_HISTORY_DAYS,
    DEFAULT_NOISE_OFFSET_PERCENTILE,
    DEFAULT_NOISE_OFFSET_SCORE,
    DEFAULT_NOISE_OFFSET_SEARCH,
    NOISE_OFFSET_SCORE_CHOICES,
    NOISE_OFFSET_SEARCH_CHOICES,
    DEFAULT_PV_NOISE_DEDUCTION,
    DOMAIN,
    EPS_UNITS,
    HOUSEHOLD_UNITS,
)
from .inputs import (
    noise_offset_percentile,
    noise_offset_score,
    noise_offset_search,
    pv_noise_deduction_on,
)

# The four BMS counters, one optional picker each (ADR-023 decision 1), in the
# order they are validated. The two outputs must have a device class (power or
# energy): see ADR-002/ADR-008, unit normalisation and cross-unit comparability
# rely on knowing whether a sensor represents power or energy, and device_class
# is the authoritative signal for that, not just the raw unit string.
_COUNTER_KEYS = (
    CONF_GRID_IMPORT_SENSOR,
    CONF_DISCHARGE_SENSOR,
    CONF_CHARGE_SENSOR,
    CONF_GRID_EXPORT_SENSOR,
)
_OUTPUT_KEYS = (CONF_CHARGE_SENSOR, CONF_GRID_EXPORT_SENSOR)
# The battery efficiency's entity (ADR-023 decision 1): the SoC sensor. Like the counters it is an
# optional single picker, and no entity may have two roles.
_BATTERY_KEYS = (CONF_SOC_SENSOR,)
# The BMS's minimum and maximum state of charge: optional pickers that limit the SoC bands the
# global battery efficiency counts; they need the SoC sensor.
_SOC_LIMIT_KEYS = (CONF_MIN_SOC_SENSOR, CONF_MAX_SOC_SENSOR)
# The BMS's installed capacity: a sensor of the battery like the limits (decision 15).
_BATTERY_EXTRA_KEYS = (CONF_INSTALLED_CAPACITY_SENSOR,)
# The EPS sensor is signed, so only a power sensor can be one: an energy counter cannot be negative
# (ADR-026 decision 1).
_EPS_DEVICE_CLASSES = ["power"]
# The household meter (ADR-029 decision 1): the import first, then the export. Two optional single
# pickers of any sensor, no device class filter; the export needs the import.
_HOUSEHOLD_KEYS = (CONF_HOUSEHOLD_IMPORT_SENSOR, CONF_HOUSEHOLD_EXPORT_SENSOR)
# The offset percentile d is a whole number from 0 to 100 (ADR-030 decision 2).
_PERCENTILE_MIN = 0
_PERCENTILE_MAX = 100


def _picker(
    key: str,
    suggested: str | None,
    *,
    device_class: bool | list[str],
    domains: list[str] | None = None,
) -> tuple[Any, Any]:
    """One optional single-entity picker, with a *suggested* (never a default) value.

    A default would bring a cleared picker back (the frontend omits an emptied
    optional field), and every role must be clearable. ``device_class`` is ``True`` for the
    outputs (power or energy), or the list of the classes the picker offers (the EPS sensor:
    power only).
    """
    config: dict[str, Any] = {"domain": domains or ["sensor"]}
    if device_class:
        # Restricting the picker is the first line of defense;
        # _outputs_missing_device_class below re-checks at submit time, since an
        # already-configured sensor's device_class can change or be removed later.
        config["device_class"] = ["power", "energy"] if device_class is True else device_class
    description = {"suggested_value": suggested} if suggested else None
    return vol.Optional(key, description=description), selector.selector({"entity": config})


def _build_schema(
    pv_input_sensors: list[str] | None = None,
    grid_import_sensor: str | None = None,
    discharge_sensor: str | None = None,
    charge_sensor: str | None = None,
    grid_export_sensor: str | None = None,
    eps_sensor: str | None = None,
    additional_sensors: list[str] | None = None,
    soc_sensor: str | None = None,
    min_soc_sensor: str | None = None,
    max_soc_sensor: str | None = None,
    installed_capacity_sensor: str | None = None,
    max_history_days: int = DEFAULT_MAX_HISTORY_DAYS,
    debug_export: bool = False,
    household_import_sensor: str | None = None,
    household_export_sensor: str | None = None,
    pv_noise_deduction: bool = DEFAULT_PV_NOISE_DEDUCTION,
    noise_offset_percentile: int = DEFAULT_NOISE_OFFSET_PERCENTILE,
    noise_offset_search: str = DEFAULT_NOISE_OFFSET_SEARCH,
    noise_offset_score: str = DEFAULT_NOISE_OFFSET_SCORE,
) -> vol.Schema:
    # The PV list is an optional key with a *suggested* value: a PV-less system
    # must be able to clear it. "At least one input in total" and "at least one
    # output" are checked in _validate_user_input.
    schema: dict[Any, Any] = {
        vol.Optional(
            CONF_PV_INPUT_SENSORS,
            description={"suggested_value": pv_input_sensors or []},
        ): selector.selector({"entity": {"multiple": True, "domain": ["sensor"]}}),
    }
    for key, value, device_class in (
        (CONF_GRID_IMPORT_SENSOR, grid_import_sensor, False),
        (CONF_DISCHARGE_SENSOR, discharge_sensor, False),
        (CONF_CHARGE_SENSOR, charge_sensor, True),
        (CONF_GRID_EXPORT_SENSOR, grid_export_sensor, True),
    ):
        marker, picker = _picker(key, value, device_class=device_class)
        schema[marker] = picker
    marker, picker = _picker(CONF_EPS_SENSOR, eps_sensor, device_class=_EPS_DEVICE_CLASSES)
    schema[marker] = picker
    # The additional sensors (ADR-028): any sensor, no device or state class filter, optional like
    # the PV list: a suggested value, never a default, so that the list can be emptied.
    schema[
        vol.Optional(
            CONF_ADDITIONAL_SENSORS, description={"suggested_value": additional_sensors or []}
        )
    ] = selector.selector({"entity": {"multiple": True, "domain": ["sensor"]}})
    # The household meter (ADR-029): two optional single pickers, any sensor, suggested values
    # only (a cleared picker must stay cleared).
    for key, value in (
        (CONF_HOUSEHOLD_IMPORT_SENSOR, household_import_sensor),
        (CONF_HOUSEHOLD_EXPORT_SENSOR, household_export_sensor),
    ):
        marker, picker = _picker(key, value, device_class=False)
        schema[marker] = picker
    marker, picker = _picker(CONF_SOC_SENSOR, soc_sensor, device_class=False)
    schema[marker] = picker
    # The BMS's limits are often number entities, so those domains are offered too.
    for key, value in (
        (CONF_MIN_SOC_SENSOR, min_soc_sensor),
        (CONF_MAX_SOC_SENSOR, max_soc_sensor),
        (CONF_INSTALLED_CAPACITY_SENSOR, installed_capacity_sensor),
    ):
        marker, picker = _picker(
            key, value, device_class=False, domains=["sensor", "number", "input_number"]
        )
        schema[marker] = picker
    schema[vol.Optional(CONF_MAX_HISTORY_DAYS, default=max_history_days)] = selector.selector(
        {
            "number": {
                "min": 1,
                "max": 365,
                "step": 1,
                "mode": "box",
                "unit_of_measurement": "days",
            }
        }
    )
    schema[vol.Optional(CONF_PV_NOISE_DEDUCTION, default=pv_noise_deduction)] = selector.selector(
        {"boolean": {}}
    )
    schema[vol.Optional(CONF_NOISE_OFFSET_PERCENTILE, default=noise_offset_percentile)] = (
        selector.selector(
            {
                "number": {
                    "min": _PERCENTILE_MIN,
                    "max": _PERCENTILE_MAX,
                    "step": 1,
                    "mode": "box",
                    "unit_of_measurement": "%",
                }
            }
        )
    )
    schema[vol.Optional(CONF_NOISE_OFFSET_SEARCH, default=noise_offset_search)] = selector.selector(
        {
            "select": {
                "options": list(NOISE_OFFSET_SEARCH_CHOICES),
                "mode": "dropdown",
                "translation_key": CONF_NOISE_OFFSET_SEARCH,
            }
        }
    )
    schema[vol.Optional(CONF_NOISE_OFFSET_SCORE, default=noise_offset_score)] = selector.selector(
        {
            "select": {
                "options": list(NOISE_OFFSET_SCORE_CHOICES),
                "mode": "dropdown",
                "translation_key": CONF_NOISE_OFFSET_SCORE,
            }
        }
    )
    schema[vol.Optional(CONF_DEBUG_EXPORT, default=debug_export)] = selector.selector(
        {"boolean": {}}
    )
    return vol.Schema(schema)


def _outputs_missing_device_class(hass: Any, output_ids: list[str]) -> bool:
    """True if any selected output sensor currently lacks a device_class.

    The entity selector already filters candidates by device_class, but
    that only guards new selections made through the picker. An
    already-configured output sensor can lose its device_class later (the
    underlying integration is reconfigured, the entity is replaced, etc.),
    so this is re-checked at submit time on every save, not just enforced
    once at selection time.
    """
    for entity_id in output_ids:
        state = hass.states.get(entity_id)
        if state is None or not state.attributes.get("device_class"):
            return True
    return False


def _entity_attribute(hass: Any, entity_id: str, attribute: str) -> Any:
    """One attribute of an entity's current state, or ``None`` (no state, or no such attribute)."""
    state = hass.states.get(entity_id)
    return None if state is None else state.attributes.get(attribute)


def _validate_battery_options(hass: Any, user_input: dict[str, Any]) -> dict[str, str]:
    """The checks of the battery efficiency's SoC sensor and its limits (ADR-023 decision 1).

    The SoC sensor needs state class ``measurement`` (a SoC is a level, not a counter; an entity
    without a state has none to show); the minimum and maximum SoC sensors need the SoC sensor.
    """
    soc = user_input.get(CONF_SOC_SENSOR) or None
    if soc and _entity_attribute(hass, soc, "state_class") != "measurement":
        return {CONF_SOC_SENSOR: "soc_needs_measurement"}
    for key in _SOC_LIMIT_KEYS:
        if user_input.get(key) and not soc:
            return {key: "soc_limit_needs_soc"}
    if user_input.get(CONF_INSTALLED_CAPACITY_SENSOR) and not soc:
        return {CONF_INSTALLED_CAPACITY_SENSOR: "installed_capacity_needs_soc"}
    return {}


def _validate_eps_option(hass: Any, user_input: dict[str, Any]) -> dict[str, str]:
    """The checks of the EPS/UPS sensor (ADR-026 decision 1).

    It must be a power sensor (the device class is re-checked here like the outputs', since an
    already-configured sensor's can change; an entity without a state has none to show), it
    needs state class ``measurement`` (a signed power is a level, not a counter), and a unit,
    if it reports one, must be W or kW. A sensor without a unit cannot be judged here and is
    accepted. An unset EPS sensor is no error: the option is optional.
    """
    eps = user_input.get(CONF_EPS_SENSOR) or None
    if eps is None:
        return {}
    if _entity_attribute(hass, eps, "device_class") not in _EPS_DEVICE_CLASSES:
        return {CONF_EPS_SENSOR: "eps_needs_power_class"}
    if _entity_attribute(hass, eps, "state_class") != "measurement":
        return {CONF_EPS_SENSOR: "eps_needs_measurement"}
    unit = _entity_attribute(hass, eps, "unit_of_measurement")
    if unit is not None and unit not in EPS_UNITS:
        return {CONF_EPS_SENSOR: "eps_unit_not_power"}
    return {}


def _validate_household_option(hass: Any, user_input: dict[str, Any]) -> dict[str, str]:
    """The checks of the household meter sensors (ADR-029 decision 1, ADR-002).

    A household export needs a household import (the error sits on the export picker). A sensor
    that reports a unit must report W, kW, Wh or kWh: Effy turns it into a power in W. A sensor
    without a unit, or without a state yet, cannot be judged here and is accepted. That a
    sensor has one role is checked by ``_validate_user_input``.
    """
    household_import = user_input.get(CONF_HOUSEHOLD_IMPORT_SENSOR) or None
    household_export = user_input.get(CONF_HOUSEHOLD_EXPORT_SENSOR) or None
    if household_export and not household_import:
        return {CONF_HOUSEHOLD_EXPORT_SENSOR: "household_export_needs_import"}
    for key in _HOUSEHOLD_KEYS:
        entity_id = user_input.get(key) or None
        if entity_id is None:
            continue
        unit = _entity_attribute(hass, entity_id, "unit_of_measurement")
        if unit is not None and unit not in HOUSEHOLD_UNITS:
            return {key: "household_unit_not_supported"}
    return {}


def _validate_noise_option(user_input: dict[str, Any]) -> dict[str, str]:
    """The offset percentile ``d`` must be a whole number from 0 to 100 (ADR-030 decision 2) and
    the search of its candidates and the slots they are scored on one of the choices (decision 6,
    Amendments 2026-12-18 and 2026-12-19).

    The number selector enforces the range in the frontend; this re-checks it at submit time. An
    unset value is no error: the default applies (20, wider gap).
    """
    value = user_input.get(CONF_NOISE_OFFSET_PERCENTILE)
    if value is not None and (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or value != int(value)
        or not _PERCENTILE_MIN <= value <= _PERCENTILE_MAX
    ):
        return {CONF_NOISE_OFFSET_PERCENTILE: "noise_offset_percentile_out_of_range"}
    search = user_input.get(CONF_NOISE_OFFSET_SEARCH)
    if search is not None and search not in NOISE_OFFSET_SEARCH_CHOICES:
        return {CONF_NOISE_OFFSET_SEARCH: "noise_offset_search_unknown"}
    score = user_input.get(CONF_NOISE_OFFSET_SCORE)
    if score is not None and score not in NOISE_OFFSET_SCORE_CHOICES:
        return {CONF_NOISE_OFFSET_SCORE: "noise_offset_score_unknown"}
    return {}


def _validate_user_input(hass: Any, user_input: dict[str, Any]) -> dict[str, str]:
    """Validate one submit of the config or the options flow (ADR-019, ADR-023).

    Returns translatable error keys (resolved via translations/*.json), never
    raw text — ADR-000 §8. The first failing check wins, in this order: at
    least one input in total (the PV list, grid import or discharge); no entity
    in two roles (the PV list, the four counters, the SoC sensor and its two limit sensors,
    the EPS sensor, the additional sensors and the two household sensors; the error sits
    on the later field, so a sensor in the additional list that is also chosen as household import
    is refused on the household picker, and the household export is the last); at least one
    output (charge or grid export); every output has a device class; then the battery options
    (``_validate_battery_options``), the EPS sensor (``_validate_eps_option``) and the household
    meter (``_validate_household_option``: an export needs an import, the unit). The additional
    sensors have no unit check: any unit is accepted (ADR-028 amendment 2026-12-09). Each
    picker alone is optional. The EPS sensor counts for neither minimum: only the PV list and
    the grid import and discharge counters are inputs here, only charge and grid export
    outputs (ADR-026 decision 1).
    """
    pv = list(user_input.get(CONF_PV_INPUT_SENSORS) or [])
    counters = {key: user_input.get(key) or None for key in _COUNTER_KEYS}
    errors: dict[str, str] = {}
    if (
        len(pv) + sum(1 for k in (CONF_GRID_IMPORT_SENSOR, CONF_DISCHARGE_SENSOR) if counters[k])
        < 1
    ):
        errors[CONF_PV_INPUT_SENSORS] = "at_least_one_input"
        return errors
    seen = set(pv)
    if len(seen) != len(pv):
        errors[CONF_PV_INPUT_SENSORS] = "sensor_in_two_roles"
        return errors
    for key in (
        *_COUNTER_KEYS,
        *_BATTERY_KEYS,
        *_SOC_LIMIT_KEYS,
        *_BATTERY_EXTRA_KEYS,
        CONF_EPS_SENSOR,
    ):
        entity_id = user_input.get(key) or None
        if entity_id is None:
            continue
        if entity_id in seen:
            errors[key] = "sensor_in_two_roles"
            return errors
        seen.add(entity_id)
    for entity_id in user_input.get(CONF_ADDITIONAL_SENSORS) or []:
        if entity_id in seen:
            errors[CONF_ADDITIONAL_SENSORS] = "sensor_in_two_roles"
            return errors
        seen.add(entity_id)
    for key in _HOUSEHOLD_KEYS:
        entity_id = user_input.get(key) or None
        if entity_id is None:
            continue
        if entity_id in seen:
            errors[key] = "sensor_in_two_roles"
            return errors
        seen.add(entity_id)
    outputs = [(k, entity) for k in _OUTPUT_KEYS if (entity := counters[k])]
    if not outputs:
        errors[CONF_CHARGE_SENSOR] = "at_least_one_output"
        return errors
    for key, entity_id in outputs:
        if _outputs_missing_device_class(hass, [entity_id]):
            errors[key] = "output_needs_device_class"
            return errors
    errors = _validate_battery_options(hass, user_input)
    if errors:
        return errors
    errors = _validate_eps_option(hass, user_input)
    if errors:
        return errors
    errors = _validate_household_option(hass, user_input)
    if errors:
        return errors
    return _validate_noise_option(user_input)


def _normalised(user_input: dict[str, Any]) -> dict[str, Any]:
    """The submitted options: the PV list always present (possibly empty), a counter, the SoC
    sensor, its limit sensors, the EPS sensor, the household sensors and the additional list
    only if set; everything else (the history days) as submitted."""
    optional = (
        *_COUNTER_KEYS,
        *_BATTERY_KEYS,
        *_SOC_LIMIT_KEYS,
        *_BATTERY_EXTRA_KEYS,
        CONF_EPS_SENSOR,
        *_HOUSEHOLD_KEYS,
    )
    result = {
        key: value
        for key, value in user_input.items()
        if key not in (*optional, CONF_ADDITIONAL_SENSORS)
    }
    if user_input.get(CONF_ADDITIONAL_SENSORS):
        result[CONF_ADDITIONAL_SENSORS] = list(user_input[CONF_ADDITIONAL_SENSORS])
    result[CONF_PV_INPUT_SENSORS] = list(user_input.get(CONF_PV_INPUT_SENSORS) or [])
    for key in optional:
        if user_input.get(key):
            result[key] = user_input[key]
    if result.get(CONF_NOISE_OFFSET_PERCENTILE) is not None:
        result[CONF_NOISE_OFFSET_PERCENTILE] = int(result[CONF_NOISE_OFFSET_PERCENTILE])
    return result


class EffyConfigFlow(
    config_entries.ConfigFlow,  # type: ignore[misc]
    domain=DOMAIN,
):
    """Handle a config flow for Effy."""

    VERSION = 1

    async def async_step_user(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> config_entries.FlowResult:
        """Handle the initial step.

        Validation failures return translatable error keys (resolved via
        translations/*.json), never raw text — see ADR-000 §8.
        """
        errors: dict[str, str] = {}

        if user_input is not None:
            errors = _validate_user_input(self.hass, user_input)
            if not errors:
                return self.async_create_entry(
                    title="Effy",
                    data={},
                    options=_normalised(user_input),
                )

        return self.async_show_form(
            step_id="user",
            data_schema=_build_schema(),
            errors=errors,
        )

    @staticmethod
    @callback  # type: ignore
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> EffyOptionsFlow:
        """Return the options flow handler."""
        return EffyOptionsFlow(config_entry)


class EffyOptionsFlow(config_entries.OptionsFlowWithReload):  # type: ignore[misc]
    """Handle options for Effy.

    ``OptionsFlowWithReload`` reloads the entry when the options change. Effy has no
    update listener of its own, which Home Assistant forbids alongside it, and which
    could not reload an entry whose setup failed anyway: Home Assistant removes an
    entry's listeners when its setup fails, and an entry without a charge or a grid
    export counter refuses to set up (ADR-023 decision 1).
    """

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._config_entry = config_entry

    async def async_step_init(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> config_entries.FlowResult:
        """Manage the options."""
        errors: dict[str, str] = {}

        if user_input is not None:
            errors = _validate_user_input(self.hass, user_input)
            if not errors:
                return self.async_create_entry(title="", data=_normalised(user_input))

        current = self._config_entry.options
        return self.async_show_form(
            step_id="init",
            data_schema=_build_schema(
                pv_input_sensors=current.get(CONF_PV_INPUT_SENSORS, []),
                grid_import_sensor=current.get(CONF_GRID_IMPORT_SENSOR),
                discharge_sensor=current.get(CONF_DISCHARGE_SENSOR),
                charge_sensor=current.get(CONF_CHARGE_SENSOR),
                grid_export_sensor=current.get(CONF_GRID_EXPORT_SENSOR),
                eps_sensor=current.get(CONF_EPS_SENSOR),
                additional_sensors=current.get(CONF_ADDITIONAL_SENSORS, []),
                soc_sensor=current.get(CONF_SOC_SENSOR),
                min_soc_sensor=current.get(CONF_MIN_SOC_SENSOR),
                max_soc_sensor=current.get(CONF_MAX_SOC_SENSOR),
                installed_capacity_sensor=current.get(CONF_INSTALLED_CAPACITY_SENSOR),
                max_history_days=current.get(CONF_MAX_HISTORY_DAYS, DEFAULT_MAX_HISTORY_DAYS),
                debug_export=bool(current.get(CONF_DEBUG_EXPORT, False)),
                household_import_sensor=current.get(CONF_HOUSEHOLD_IMPORT_SENSOR),
                household_export_sensor=current.get(CONF_HOUSEHOLD_EXPORT_SENSOR),
                pv_noise_deduction=pv_noise_deduction_on(current),
                noise_offset_percentile=noise_offset_percentile(current),
                noise_offset_search=noise_offset_search(current),
                noise_offset_score=noise_offset_score(current),
            ),
            errors=errors,
        )
