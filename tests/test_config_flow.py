"""
Unit tests for the Effy config flow's output-sensor device_class validation.

Covers:
  - _outputs_missing_device_class

Uses the same importlib-by-file-path + HA-module-stubbing pattern as
test_coordinator_slot.py (ADR-000 §6). Neither homeassistant nor voluptuous
need to be installed to run these tests.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from effy.config_flow import _outputs_missing_device_class as _outputs_missing_device_class

# ---------------------------------------------------------------------------
# 1. HA / voluptuous stubs – registered before config_flow.py is loaded
# ---------------------------------------------------------------------------


def _stub(name: str, **attrs: Any) -> ModuleType:
    m = ModuleType(name)
    for k, v in attrs.items():
        setattr(m, k, v)
    sys.modules[name] = m
    return m


class _FlowHandlerBase:
    """Minimal stand-in for HA's FlowHandler/ConfigFlow/OptionsFlow.

    Supports being subclassed with a `domain=` kwarg and records what a step
    returns: ``async_show_form`` / ``async_create_entry`` return their keyword
    arguments as a plain dict, so tests can inspect the schema, the errors and
    the created data (TASK-0008).
    """

    hass: Any = None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__()

    def async_show_form(self, **kwargs: Any) -> dict[str, Any]:
        return {"type": "form", **kwargs}

    def async_create_entry(self, **kwargs: Any) -> dict[str, Any]:
        return {"type": "create_entry", **kwargs}


_MISSING = object()


class _OptionsFlowWithReload(_FlowHandlerBase):
    """Stand-in for HA's OptionsFlowWithReload (reloads the entry when options change)."""

    automatic_reload = True


class _Marker:
    """voluptuous Required/Optional stand-in: remembers key, default, description."""

    required = False

    def __init__(self, schema: str, default: Any = _MISSING, description: Any = None) -> None:
        self.schema = schema
        self.default = default
        self.description = description


class _Required(_Marker):
    required = True


class _Optional(_Marker):
    required = False


class _Schema:
    def __init__(self, schema: dict[Any, Any]) -> None:
        self.schema = schema


_stub("voluptuous", Schema=_Schema, Required=_Required, Optional=_Optional)
_stub(
    "homeassistant.config_entries",
    ConfigFlow=_FlowHandlerBase,
    OptionsFlow=_FlowHandlerBase,
    OptionsFlowWithReload=_OptionsFlowWithReload,
    ConfigEntry=object,
    FlowResult=object,
)
_stub("homeassistant")
_stub("homeassistant.core", callback=lambda f: f)
_stub("homeassistant.helpers")
_stub("homeassistant.helpers.selector", selector=lambda cfg: cfg)

# ---------------------------------------------------------------------------
# 2. Load config_flow.py by file path
# ---------------------------------------------------------------------------

_base = Path(__file__).resolve().parent.parent / "custom_components" / "effy"

_effy_pkg = ModuleType("effy")
_effy_pkg.__path__ = [str(_base)]
_effy_pkg.__package__ = "effy"
sys.modules["effy"] = _effy_pkg


def _load(reg_name: str, filename: str) -> ModuleType:
    path = _base / filename
    spec = importlib.util.spec_from_file_location(reg_name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    mod.__package__ = "effy"
    sys.modules[reg_name] = mod
    spec.loader.exec_module(mod)
    return mod


_unused_const = _load("effy.const", "const.py")
_config_flow = _load("effy.config_flow", "config_flow.py")

_outputs_missing_device_class = _config_flow._outputs_missing_device_class
_const = sys.modules["effy.const"]
PV = _const.CONF_PV_INPUT_SENSORS
GRID_IMPORT = _const.CONF_GRID_IMPORT_SENSOR
DISCHARGE = _const.CONF_DISCHARGE_SENSOR
CHARGE = _const.CONF_CHARGE_SENSOR
GRID_EXPORT = _const.CONF_GRID_EXPORT_SENSOR
COUNTERS = (GRID_IMPORT, DISCHARGE, CHARGE, GRID_EXPORT)
SOC = _const.CONF_SOC_SENSOR
MIN_SOC = _const.CONF_MIN_SOC_SENSOR
MAX_SOC = _const.CONF_MAX_SOC_SENSOR
INSTALLED = _const.CONF_INSTALLED_CAPACITY_SENSOR
EPS = _const.CONF_EPS_SENSOR


# ---------------------------------------------------------------------------
# 3. Test doubles
# ---------------------------------------------------------------------------


class _FakeState:
    def __init__(self, device_class: str | None, **attributes: Any) -> None:
        self.attributes: dict[str, Any] = {"device_class": device_class} if device_class else {}
        self.attributes.update(attributes)


class _FakeStates:
    def __init__(self, states: dict[str, _FakeState]) -> None:
        self._states = states

    def get(self, entity_id: str) -> _FakeState | None:
        return self._states.get(entity_id)


class _FakeHass:
    def __init__(self, states: dict[str, _FakeState]) -> None:
        self.states = _FakeStates(states)


def _hass_with_outputs() -> _FakeHass:
    return _FakeHass(
        {
            "sensor.export": _FakeState("energy"),
            "sensor.charge": _FakeState("energy"),
            "sensor.bare": _FakeState(None),
            # TASK-0023: the battery options
            "sensor.soc": _FakeState("battery", state_class="measurement", unit_of_measurement="%"),
            "sensor.soc_total": _FakeState("battery", state_class="total_increasing"),
            "sensor.soc_no_class": _FakeState("battery", unit_of_measurement="%"),
            # TASK-0040: the EPS/UPS sensor
            "sensor.eps": _FakeState("power", state_class="measurement", unit_of_measurement="W"),
            "sensor.eps_kw": _FakeState(
                "power", state_class="measurement", unit_of_measurement="kW"
            ),
            "sensor.eps_no_unit": _FakeState("power", state_class="measurement"),
            "sensor.eps_energy": _FakeState(
                "energy", state_class="measurement", unit_of_measurement="kWh"
            ),
            "sensor.eps_no_class": _FakeState(None, state_class="measurement"),
            "sensor.eps_total": _FakeState("power", state_class="total", unit_of_measurement="W"),
            "sensor.eps_no_state_class": _FakeState("power", unit_of_measurement="W"),
            "sensor.eps_percent": _FakeState(
                "power", state_class="measurement", unit_of_measurement="%"
            ),
        }
    )


def _keys(form: dict[str, Any]) -> dict[str, _Marker]:
    return {marker.schema: marker for marker in form["data_schema"].schema}


# ---------------------------------------------------------------------------
# 4. Tests
# ---------------------------------------------------------------------------


class TestOutputsMissingDeviceClass:
    def test_all_have_device_class_returns_false(self) -> None:
        hass = _FakeHass(
            {
                "sensor.grid_export": _FakeState("energy"),
                "sensor.battery_export": _FakeState("power"),
            }
        )
        assert (
            _outputs_missing_device_class(hass, ["sensor.grid_export", "sensor.battery_export"])
            is False
        )

    def test_one_missing_device_class_returns_true(self) -> None:
        hass = _FakeHass(
            {
                "sensor.grid_export": _FakeState("energy"),
                "sensor.battery_export": _FakeState(None),
            }
        )
        assert (
            _outputs_missing_device_class(hass, ["sensor.grid_export", "sensor.battery_export"])
            is True
        )

    def test_missing_entity_state_counts_as_missing(self) -> None:
        """An entity_id with no known state (e.g. unavailable) can't be
        confirmed to have a device_class, so it's treated as missing.
        """
        hass = _FakeHass({})
        assert _outputs_missing_device_class(hass, ["sensor.does_not_exist"]) is True

    def test_empty_output_list_returns_false(self) -> None:
        hass = _FakeHass({})
        assert _outputs_missing_device_class(hass, []) is False

    def test_empty_string_device_class_counts_as_missing(self) -> None:
        """An explicit empty-string device_class is falsy and must not pass."""
        hass = _FakeHass({"sensor.x": _FakeState("")})
        assert _outputs_missing_device_class(hass, ["sensor.x"]) is True


# ---------------------------------------------------------------------------
# TASK-0008 / ADR-019: input sensors split by role
# ---------------------------------------------------------------------------


class TestSchemaHasTheFourCounterPickers:
    def _form(self, flow_step: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        flow = _config_flow.EffyConfigFlow()
        flow.hass = _hass_with_outputs()
        if flow_step == "user":
            return asyncio.run(flow.async_step_user())
        entry = type(
            "Entry",
            (),
            {
                "options": options
                if options is not None
                else {PV: ["sensor.pv"], GRID_IMPORT: "sensor.g"}
            },
        )()
        options_flow = _config_flow.EffyOptionsFlow(entry)
        options_flow.hass = flow.hass
        return asyncio.run(options_flow.async_step_init())

    def test_both_flows_show_the_pv_list_and_the_four_single_pickers(self) -> None:
        for step in ("user", "init"):
            keys = _keys(self._form(step))
            assert PV in keys and all(c in keys for c in COUNTERS)
        schema = self._form("user")["data_schema"].schema
        for marker, selector_cfg in schema.items():
            if marker.schema == PV:
                assert selector_cfg["entity"]["multiple"] is True
            if marker.schema in COUNTERS:
                assert "multiple" not in selector_cfg["entity"]  # one sensor per role
                assert selector_cfg["entity"]["domain"] == ["sensor"]

    def test_the_old_keys_are_in_neither_form(self) -> None:
        for step in ("user", "init"):
            keys = _keys(self._form(step))
            for old in ("input_sensors", "bms_input_sensors", "output_sensors"):
                assert old not in keys

    def test_every_picker_is_optional(self) -> None:
        keys = _keys(self._form("user"))
        for key in (PV, *COUNTERS):
            assert keys[key].required is False

    def test_the_outputs_are_restricted_to_a_device_class_and_the_inputs_are_not(self) -> None:
        schema = self._form("user")["data_schema"].schema
        by_key = {marker.schema: cfg for marker, cfg in schema.items()}
        for key in (CHARGE, GRID_EXPORT):
            assert by_key[key]["entity"]["device_class"] == ["power", "energy"]
        for key in (GRID_IMPORT, DISCHARGE):
            assert "device_class" not in by_key[key]["entity"]

    def test_the_options_flow_prefills_every_assigned_role_as_a_suggestion(self) -> None:
        options = {
            PV: ["sensor.pv"],
            GRID_IMPORT: "sensor.g",
            DISCHARGE: "sensor.d",
            CHARGE: "sensor.c",
            GRID_EXPORT: "sensor.e",
        }
        keys = _keys(self._form("init", options))
        assert keys[PV].description == {"suggested_value": ["sensor.pv"]}
        assert keys[GRID_IMPORT].description == {"suggested_value": "sensor.g"}
        assert keys[DISCHARGE].description == {"suggested_value": "sensor.d"}
        assert keys[CHARGE].description == {"suggested_value": "sensor.c"}
        assert keys[GRID_EXPORT].description == {"suggested_value": "sensor.e"}

    def test_an_unassigned_role_has_no_suggestion_and_no_default(self) -> None:
        keys = _keys(self._form("init", {PV: ["sensor.a"]}))  # an entry that still has the old keys
        for key in COUNTERS:
            assert keys[key].description is None
            assert keys[key].default is _MISSING


class TestOptionsFlowHook:
    """The entry point Home Assistant calls to open the options dialog (TASK-0028)."""

    def test_the_hook_returns_the_options_flow_of_the_entry_it_is_given(self) -> None:
        def entry(pv: str) -> Any:
            return type("Entry", (), {"options": {PV: [pv]}})()

        first = _config_flow.EffyConfigFlow.async_get_options_flow(entry("sensor.first"))
        second = _config_flow.EffyConfigFlow.async_get_options_flow(entry("sensor.second"))

        assert isinstance(first, _config_flow.EffyOptionsFlow)
        assert first is not second  # one flow per call, not a shared instance
        for flow, expected in ((first, "sensor.first"), (second, "sensor.second")):
            flow.hass = _hass_with_outputs()
            form = asyncio.run(flow.async_step_init())
            assert _keys(form)[PV].description == {"suggested_value": [expected]}

    def test_the_options_flow_reloads_the_entry_itself(self) -> None:
        # ADR-023 decision 1, from the source of Home Assistant 2026.10.4:
        # saving reloads the entry, also one whose setup failed (it has no listeners left);
        # Effy therefore has no update listener (HA forbids both together).
        assert issubclass(_config_flow.EffyOptionsFlow, _OptionsFlowWithReload)
        assert _config_flow.EffyOptionsFlow.automatic_reload is True


class TestInputValidation:
    def _submit(self, user_input: dict[str, Any]) -> dict[str, Any]:
        flow = _config_flow.EffyConfigFlow()
        flow.hass = _hass_with_outputs()
        return asyncio.run(flow.async_step_user(user_input))

    def test_no_input_at_all_is_at_least_one_input(self) -> None:
        result = self._submit({PV: [], CHARGE: "sensor.charge"})
        assert result["type"] == "form"
        assert result["errors"] == {PV: "at_least_one_input"}

    def test_every_key_missing_but_an_output_is_at_least_one_input(self) -> None:
        assert self._submit({GRID_EXPORT: "sensor.export"})["errors"] == {PV: "at_least_one_input"}

    def test_an_output_alone_is_not_an_input(self) -> None:
        both = self._submit({CHARGE: "sensor.charge", GRID_EXPORT: "sensor.export"})
        assert both["errors"] == {PV: "at_least_one_input"}

    def test_no_output_at_all_is_at_least_one_output(self) -> None:
        result = self._submit({PV: ["sensor.pv"], GRID_IMPORT: "sensor.g"})
        assert result["errors"] == {CHARGE: "at_least_one_output"}

    def test_an_emptied_picker_counts_as_unset(self) -> None:
        result = self._submit({PV: ["sensor.pv"], CHARGE: "", GRID_EXPORT: None})
        assert result["errors"] == {CHARGE: "at_least_one_output"}

    def test_a_sensor_in_two_roles_is_an_error_on_the_later_field(self) -> None:
        cases = [
            ({PV: ["sensor.x"], GRID_IMPORT: "sensor.x", CHARGE: "sensor.charge"}, GRID_IMPORT),
            ({PV: ["sensor.pv"], GRID_IMPORT: "sensor.x", DISCHARGE: "sensor.x",
              CHARGE: "sensor.charge"}, DISCHARGE),
            ({PV: ["sensor.pv"], GRID_IMPORT: "sensor.g", CHARGE: "sensor.charge",
              GRID_EXPORT: "sensor.charge"}, GRID_EXPORT),
            ({PV: ["sensor.pv", "sensor.pv"], CHARGE: "sensor.charge"}, PV),
        ]  # fmt: skip
        for user_input, field in cases:
            result = self._submit(user_input)
            assert result["type"] == "form"
            assert result["errors"] == {field: "sensor_in_two_roles"}, user_input

    def test_each_picker_alone_is_optional(self) -> None:
        for inputs in ({PV: ["sensor.pv"]}, {GRID_IMPORT: "sensor.g"}, {DISCHARGE: "sensor.d"}):
            for output in ({CHARGE: "sensor.charge"}, {GRID_EXPORT: "sensor.export"}):
                assert self._submit({**inputs, **output})["type"] == "create_entry", (
                    inputs,
                    output,
                )

    def test_a_charge_or_export_sensor_without_a_device_class_is_rejected(self) -> None:
        assert self._submit({PV: ["sensor.pv"], CHARGE: "sensor.bare"})["errors"] == {
            CHARGE: "output_needs_device_class"
        }
        assert self._submit({PV: ["sensor.pv"], GRID_EXPORT: "sensor.bare"})["errors"] == {
            GRID_EXPORT: "output_needs_device_class"
        }
        mixed = self._submit(
            {PV: ["sensor.pv"], CHARGE: "sensor.charge", GRID_EXPORT: "sensor.bare"}
        )
        assert mixed["errors"] == {GRID_EXPORT: "output_needs_device_class"}

    def test_a_device_class_is_not_required_of_the_inputs(self) -> None:
        result = self._submit(
            {GRID_IMPORT: "sensor.bare", DISCHARGE: "sensor.x", CHARGE: "sensor.charge"}
        )
        assert result["type"] == "create_entry"

    def test_the_saved_options_hold_the_new_keys_and_neither_old_one(self) -> None:
        result = self._submit(
            {
                PV: ["sensor.pv"],
                GRID_IMPORT: "sensor.a",
                DISCHARGE: "sensor.b",
                CHARGE: "sensor.charge",
                GRID_EXPORT: "sensor.export",
            }
        )
        options = result["options"]
        assert options[PV] == ["sensor.pv"]
        assert [options[k] for k in COUNTERS] == [
            "sensor.a",
            "sensor.b",
            "sensor.charge",
            "sensor.export",
        ]
        assert "bms_input_sensors" not in options and "output_sensors" not in options

    def test_unset_pickers_are_not_saved_and_the_pv_list_always_is(self) -> None:
        options = self._submit({GRID_IMPORT: "sensor.g", CHARGE: "sensor.charge", DISCHARGE: ""})[
            "options"
        ]
        assert options[PV] == []
        assert set(options) >= {PV, GRID_IMPORT, CHARGE} and DISCHARGE not in options

    def test_the_options_flow_validates_the_same_way(self) -> None:
        entry = type("Entry", (), {"options": {PV: ["sensor.pv"]}})()
        flow = _config_flow.EffyOptionsFlow(entry)
        flow.hass = _hass_with_outputs()
        both = asyncio.run(
            flow.async_step_init({PV: ["sensor.x"], DISCHARGE: "sensor.x", CHARGE: "sensor.charge"})
        )
        assert both["errors"] == {DISCHARGE: "sensor_in_two_roles"}
        empty = asyncio.run(flow.async_step_init({PV: [], CHARGE: "sensor.charge"}))
        assert empty["errors"] == {PV: "at_least_one_input"}
        none = asyncio.run(flow.async_step_init({PV: ["sensor.pv"]}))
        assert none["errors"] == {CHARGE: "at_least_one_output"}
        saved = asyncio.run(flow.async_step_init({PV: ["sensor.pv"], CHARGE: "sensor.charge"}))
        assert saved["type"] == "create_entry"
        assert saved["data"] == {PV: ["sensor.pv"], CHARGE: "sensor.charge"}

    def test_the_config_flow_version_is_not_bumped(self) -> None:
        assert _config_flow.EffyConfigFlow.VERSION == 1


class TestBatteryOptionsInTheForm:
    """TASK-0023: the SoC sensor and its min/max limit sensors (ADR-023 D1)."""

    def _form(self, step: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        return TestSchemaHasTheFourCounterPickers()._form(step, options)

    def _by_key(self, form: dict[str, Any]) -> dict[str, Any]:
        return {marker.schema: cfg for marker, cfg in form["data_schema"].schema.items()}

    def test_both_flows_offer_the_three_pickers_and_all_are_optional(self) -> None:
        for step in ("user", "init"):
            keys = _keys(self._form(step))
            for key in (SOC, MIN_SOC, MAX_SOC):
                assert key in keys, (step, key)
                assert keys[key].required is False

    def test_the_capacity_and_hysteresis_fields_are_gone(self) -> None:
        for step in ("user", "init"):
            keys = _keys(self._form(step))
            assert "capacity_entity" not in keys and "valley_hysteresis" not in keys

    def test_each_picker_is_one_entity(self) -> None:
        by_key = self._by_key(self._form("user"))
        assert by_key[SOC]["entity"]["domain"] == ["sensor"]
        for key in (MIN_SOC, MAX_SOC):
            # the BMS's limits are often number entities
            assert by_key[key]["entity"]["domain"] == ["sensor", "number", "input_number"], key
        for key in (SOC, MIN_SOC, MAX_SOC):
            assert "multiple" not in by_key[key]["entity"], key

    def test_the_options_flow_suggests_the_saved_sensors(self) -> None:
        options = {
            GRID_IMPORT: "sensor.g",
            CHARGE: "sensor.c",
            SOC: "sensor.soc",
            MIN_SOC: "sensor.min_soc",
            MAX_SOC: "sensor.max_soc",
        }
        keys = _keys(self._form("init", options))
        assert keys[SOC].description == {"suggested_value": "sensor.soc"}
        assert keys[MIN_SOC].description == {"suggested_value": "sensor.min_soc"}
        assert keys[MAX_SOC].description == {"suggested_value": "sensor.max_soc"}

    def test_an_entry_without_the_options_gets_no_suggestion_and_no_default(self) -> None:
        keys = _keys(self._form("init", {PV: ["sensor.pv"], CHARGE: "sensor.c"}))
        for key in (SOC, MIN_SOC, MAX_SOC):
            assert keys[key].description is None
            assert keys[key].default is _MISSING  # a default would bring a cleared picker back


class TestBatteryOptionsValidation:
    BASE: dict[str, Any] = {GRID_IMPORT: "sensor.g", CHARGE: "sensor.charge"}

    def _submit(self, extra: dict[str, Any], step: str = "user") -> dict[str, Any]:
        user_input = {**self.BASE, **extra}
        if step == "user":
            flow = _config_flow.EffyConfigFlow()
            flow.hass = _hass_with_outputs()
            return asyncio.run(flow.async_step_user(user_input))
        entry = type("Entry", (), {"options": {}})()
        options_flow = _config_flow.EffyOptionsFlow(entry)
        options_flow.hass = _hass_with_outputs()
        return asyncio.run(options_flow.async_step_init(user_input))

    def _errors(self, extra: dict[str, Any]) -> dict[str, str]:
        result = self._submit(extra)
        return dict(result.get("errors", {})) if result["type"] == "form" else {}

    def test_a_soc_sensor_alone_is_saved(self) -> None:
        result = self._submit({SOC: "sensor.soc"})
        assert result["type"] == "create_entry"
        assert result["options"][SOC] == "sensor.soc"

    def test_an_emptied_picker_counts_as_unset(self) -> None:
        assert self._errors({SOC: "", MIN_SOC: None, MAX_SOC: ""}) == {}

    def test_the_limits_are_saved_with_the_soc_sensor(self) -> None:
        result = self._submit({SOC: "sensor.soc", MIN_SOC: "sensor.min_soc"})
        assert result["type"] == "create_entry"
        assert result["options"][MIN_SOC] == "sensor.min_soc"
        assert MAX_SOC not in result["options"]
        both = self._submit({SOC: "sensor.soc", MIN_SOC: "sensor.min", MAX_SOC: "sensor.max"})
        assert both["options"][MIN_SOC] == "sensor.min"
        assert both["options"][MAX_SOC] == "sensor.max"

    def test_a_limit_without_the_soc_sensor_is_rejected_on_the_limit_field(self) -> None:
        assert self._errors({MIN_SOC: "sensor.min"}) == {MIN_SOC: "soc_limit_needs_soc"}
        assert self._errors({MAX_SOC: "sensor.max"}) == {MAX_SOC: "soc_limit_needs_soc"}
        assert self._errors({SOC: "", MAX_SOC: "sensor.max"}) == {MAX_SOC: "soc_limit_needs_soc"}

    def test_a_soc_sensor_must_have_state_class_measurement(self) -> None:
        for bad in ("sensor.soc_total", "sensor.soc_no_class"):
            assert self._errors({SOC: bad}) == {SOC: "soc_needs_measurement"}, bad

    def test_a_soc_sensor_without_a_state_counts_as_without_state_class(self) -> None:
        assert self._errors({SOC: "sensor.unknown"}) == {SOC: "soc_needs_measurement"}

    def test_the_limit_sensors_need_no_state_class(self) -> None:
        assert self._errors({SOC: "sensor.soc", MIN_SOC: "sensor.unknown"}) == {}

    def test_the_soc_sensor_and_its_limits_take_part_in_the_one_role_per_sensor_rule(self) -> None:
        # the error sits on the later field, as for the counters
        assert self._errors({SOC: "sensor.g"}) == {SOC: "sensor_in_two_roles"}
        assert self._errors({PV: ["sensor.soc"], SOC: "sensor.soc"}) == {SOC: "sensor_in_two_roles"}
        assert self._errors({SOC: "sensor.soc", MIN_SOC: "sensor.soc"}) == {
            MIN_SOC: "sensor_in_two_roles"
        }
        assert self._errors({SOC: "sensor.soc", MIN_SOC: "sensor.charge"}) == {
            MIN_SOC: "sensor_in_two_roles"
        }
        assert self._errors({SOC: "sensor.soc", MIN_SOC: "sensor.x", MAX_SOC: "sensor.x"}) == {
            MAX_SOC: "sensor_in_two_roles"
        }
        assert self._errors({PV: ["sensor.max"], SOC: "sensor.soc", MAX_SOC: "sensor.max"}) == {
            MAX_SOC: "sensor_in_two_roles"
        }
        # even without the SoC sensor the role check comes first
        assert self._errors({MAX_SOC: "sensor.g"}) == {MAX_SOC: "sensor_in_two_roles"}

    def test_the_first_failing_check_wins(self) -> None:
        # a missing output beats a battery error; the state class check beats nothing after it
        no_output = {GRID_IMPORT: "sensor.g", SOC: "sensor.soc_total"}
        flow = _config_flow.EffyConfigFlow()
        flow.hass = _hass_with_outputs()
        assert asyncio.run(flow.async_step_user(no_output))["errors"] == {
            CHARGE: "at_least_one_output"
        }
        assert self._errors({SOC: "sensor.soc_total", MIN_SOC: "sensor.min"}) == {
            SOC: "soc_needs_measurement"
        }

    def test_the_options_flow_validates_the_battery_options_the_same_way(self) -> None:
        bad = self._submit({MAX_SOC: "sensor.max"}, step="init")
        assert bad["errors"] == {MAX_SOC: "soc_limit_needs_soc"}
        ok = self._submit({SOC: "sensor.soc", MAX_SOC: "sensor.max"}, step="init")
        assert ok["type"] == "create_entry"
        assert ok["data"][MAX_SOC] == "sensor.max"

    def test_the_installed_capacity_sensor_is_saved_with_the_soc_sensor(self) -> None:
        # ADR-023 decision 15: the BMS's installed capacity, any unit, any sensor
        result = self._submit({SOC: "sensor.soc", INSTALLED: "sensor.installed"})
        assert result["type"] == "create_entry"
        assert result["options"][INSTALLED] == "sensor.installed"

    def test_the_installed_capacity_sensor_needs_the_soc_sensor(self) -> None:
        assert self._errors({INSTALLED: "sensor.installed"}) == {
            INSTALLED: "installed_capacity_needs_soc"
        }
        assert self._errors({SOC: "", INSTALLED: "sensor.installed"}) == {
            INSTALLED: "installed_capacity_needs_soc"
        }
        bad = self._submit({INSTALLED: "sensor.installed"}, step="init")
        assert bad["errors"] == {INSTALLED: "installed_capacity_needs_soc"}

    def test_the_installed_capacity_sensor_needs_no_state_class_and_may_be_a_number(self) -> None:
        assert self._errors({SOC: "sensor.soc", INSTALLED: "sensor.unknown"}) == {}
        assert self._errors({SOC: "sensor.soc", INSTALLED: "number.installed_capacity"}) == {}

    def test_the_installed_capacity_sensor_has_one_role_like_every_sensor(self) -> None:
        assert self._errors({SOC: "sensor.soc", INSTALLED: "sensor.soc"}) == {
            INSTALLED: "sensor_in_two_roles"
        }
        assert self._errors({SOC: "sensor.soc", MIN_SOC: "sensor.x", INSTALLED: "sensor.x"}) == {
            INSTALLED: "sensor_in_two_roles"
        }
        assert self._errors({PV: ["sensor.i"], SOC: "sensor.soc", INSTALLED: "sensor.i"}) == {
            INSTALLED: "sensor_in_two_roles"
        }

    def test_the_options_flow_saves_the_installed_capacity_sensor(self) -> None:
        ok = self._submit({SOC: "sensor.soc", INSTALLED: "sensor.installed"}, step="init")
        assert ok["type"] == "create_entry" and ok["data"][INSTALLED] == "sensor.installed"

    def test_unset_battery_options_are_not_saved(self) -> None:
        # an entry without them is unchanged: nothing is invented for the battery options
        options = self._submit({SOC: "", MIN_SOC: None, MAX_SOC: ""})["options"]
        assert SOC not in options and MIN_SOC not in options and MAX_SOC not in options
        assert INSTALLED not in self._submit({SOC: "", INSTALLED: ""})["options"]
        plain = self._submit({})["options"]
        assert options == plain


class TestEpsOptionInTheForm:
    """TASK-0040: the optional EPS/UPS sensor picker (ADR-026 decision 1)."""

    def _form(self, step: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        return TestSchemaHasTheFourCounterPickers()._form(step, options)

    def _by_key(self, form: dict[str, Any]) -> dict[str, Any]:
        return {marker.schema: cfg for marker, cfg in form["data_schema"].schema.items()}

    def test_both_flows_offer_it_and_it_is_optional(self) -> None:
        for step in ("user", "init"):
            keys = _keys(self._form(step))
            assert EPS in keys, step
            assert keys[EPS].required is False

    def test_it_is_one_sensor_restricted_to_the_power_device_class(self) -> None:
        by_key = self._by_key(self._form("user"))
        assert "multiple" not in by_key[EPS]["entity"]
        assert by_key[EPS]["entity"]["domain"] == ["sensor"]
        assert by_key[EPS]["entity"]["device_class"] == ["power"]
        # the outputs keep power and energy
        for key in (CHARGE, GRID_EXPORT):
            assert by_key[key]["entity"]["device_class"] == ["power", "energy"]

    def test_the_options_flow_suggests_the_saved_sensor(self) -> None:
        options = {PV: ["sensor.pv"], GRID_IMPORT: "sensor.g", EPS: "sensor.eps"}
        keys = _keys(self._form("init", options))
        assert keys[EPS].description == {"suggested_value": "sensor.eps"}
        assert keys[EPS].default is _MISSING  # a default would bring a cleared picker back

    def test_an_unassigned_picker_has_no_suggestion_and_no_default(self) -> None:
        for step in ("user", "init"):
            keys = _keys(self._form(step, {PV: ["sensor.pv"]} if step == "init" else None))
            assert keys[EPS].description is None
            assert keys[EPS].default is _MISSING


class TestEpsOptionValidation:
    BASE: dict[str, Any] = {GRID_IMPORT: "sensor.g", CHARGE: "sensor.charge"}

    def _submit(
        self, extra: dict[str, Any], step: str = "user", base: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        user_input = {**(self.BASE if base is None else base), **extra}
        if step == "user":
            flow = _config_flow.EffyConfigFlow()
            flow.hass = _hass_with_outputs()
            return asyncio.run(flow.async_step_user(user_input))
        entry = type("Entry", (), {"options": {}})()
        options_flow = _config_flow.EffyOptionsFlow(entry)
        options_flow.hass = _hass_with_outputs()
        return asyncio.run(options_flow.async_step_init(user_input))

    def _errors(self, extra: dict[str, Any], base: dict[str, Any] | None = None) -> dict[str, str]:
        result = self._submit(extra, base=base)
        return dict(result.get("errors", {})) if result["type"] == "form" else {}

    def test_a_power_sensor_with_state_class_measurement_is_saved(self) -> None:
        for eps in ("sensor.eps", "sensor.eps_kw", "sensor.eps_no_unit"):
            result = self._submit({EPS: eps})
            assert result["type"] == "create_entry", eps
            assert result["options"][EPS] == eps

    def test_a_sensor_without_the_power_device_class_is_rejected(self) -> None:
        # an energy counter cannot be signed; a missing class and a missing state count too
        for bad in ("sensor.eps_energy", "sensor.eps_no_class", "sensor.unknown"):
            assert self._errors({EPS: bad}) == {EPS: "eps_needs_power_class"}, bad

    def test_a_sensor_without_state_class_measurement_is_rejected(self) -> None:
        for bad in ("sensor.eps_total", "sensor.eps_no_state_class"):
            assert self._errors({EPS: bad}) == {EPS: "eps_needs_measurement"}, bad

    def test_a_unit_other_than_w_or_kw_is_rejected_but_no_unit_is_accepted(self) -> None:
        assert self._errors({EPS: "sensor.eps_percent"}) == {EPS: "eps_unit_not_power"}
        assert self._errors({EPS: "sensor.eps_no_unit"}) == {}

    def test_an_emptied_picker_counts_as_unset(self) -> None:
        assert self._errors({EPS: ""}) == {}
        assert self._errors({EPS: None}) == {}

    def test_the_eps_sensor_takes_part_in_the_one_role_per_sensor_rule(self) -> None:
        # the error sits on the EPS field, the later one, as for the other pickers
        assert self._errors({PV: ["sensor.eps"], EPS: "sensor.eps"}) == {EPS: "sensor_in_two_roles"}
        assert self._errors({EPS: "sensor.charge"}) == {EPS: "sensor_in_two_roles"}
        assert self._errors({EPS: "sensor.g"}) == {EPS: "sensor_in_two_roles"}
        assert self._errors({SOC: "sensor.soc", EPS: "sensor.soc"}) == {EPS: "sensor_in_two_roles"}

    def test_the_eps_sensor_is_not_an_input_for_the_minimum(self) -> None:
        # only an output and the EPS sensor: still no input
        assert self._errors({EPS: "sensor.eps"}, base={CHARGE: "sensor.charge"}) == {
            PV: "at_least_one_input"
        }

    def test_the_eps_sensor_is_not_an_output_for_the_minimum(self) -> None:
        assert self._errors({EPS: "sensor.eps"}, base={GRID_IMPORT: "sensor.g"}) == {
            CHARGE: "at_least_one_output"
        }

    def test_an_eps_sensor_alone_is_no_input_and_no_output(self) -> None:
        assert self._errors({EPS: "sensor.eps"}, base={}) == {PV: "at_least_one_input"}

    def test_the_battery_options_are_checked_before_the_eps_sensor(self) -> None:
        errors = self._errors({SOC: "sensor.soc_total", EPS: "sensor.eps_total"})
        assert errors == {SOC: "soc_needs_measurement"}

    def test_the_options_flow_validates_it_the_same_way(self) -> None:
        bad = self._submit({EPS: "sensor.eps_total"}, step="init")
        assert bad["errors"] == {EPS: "eps_needs_measurement"}
        ok = self._submit({EPS: "sensor.eps"}, step="init")
        assert ok["type"] == "create_entry"
        assert ok["data"][EPS] == "sensor.eps"

    def test_an_unset_eps_sensor_is_not_saved_and_the_other_options_are_unchanged(self) -> None:
        without = self._submit({})["options"]
        emptied = self._submit({EPS: ""})["options"]
        assert EPS not in without and EPS not in emptied
        assert emptied == without
        with_eps = self._submit({EPS: "sensor.eps"})["options"]
        assert {k: v for k, v in with_eps.items() if k != EPS} == without


class TestTranslations:
    def _load(self, lang: str) -> dict[str, Any]:
        import json

        path = _base / "translations" / f"{lang}.json"
        return json.loads(path.read_text(encoding="utf-8"))  # type: ignore[no-any-return]

    def test_en_and_de_carry_every_picker_and_every_error_in_both_flows(self) -> None:
        for lang in ("en", "de"):
            data = self._load(lang)
            for section, step in (("config", "user"), ("options", "init")):
                fields = data[section]["step"][step]["data"]
                for key in (PV, *COUNTERS):
                    assert fields[key], (lang, section, key)
                for old in ("input_sensors", "bms_input_sensors", "output_sensors"):
                    assert old not in fields
                assert data[section]["step"][step]["description"], (lang, section)
                errors = data[section]["error"]
                for error in (
                    "at_least_one_input",
                    "sensor_in_two_roles",
                    "at_least_one_output",
                    "output_needs_device_class",
                ):
                    assert errors[error], (lang, section, error)
                assert "sensor_in_both_input_lists" not in errors

    def test_en_and_de_carry_the_battery_options_and_their_errors_in_both_flows(self) -> None:
        for lang in ("en", "de"):
            data = self._load(lang)
            for section, step in (("config", "user"), ("options", "init")):
                fields = data[section]["step"][step]["data"]
                for key in (SOC, MIN_SOC, MAX_SOC, INSTALLED):
                    assert fields[key], (lang, section, key)
                for old in ("capacity_entity", "valley_hysteresis"):
                    assert old not in fields, (lang, section, old)
                errors = data[section]["error"]
                for error in (
                    "soc_needs_measurement",
                    "soc_limit_needs_soc",
                    "installed_capacity_needs_soc",
                ):
                    assert errors[error], (lang, section, error)
                for old in ("soc_and_capacity_together", "capacity_unit_not_energy"):
                    assert old not in errors, (lang, section, old)


class TestEpsTranslations:
    def _load(self, lang: str) -> dict[str, Any]:
        import json

        path = _base / "translations" / f"{lang}.json"
        return json.loads(path.read_text(encoding="utf-8"))  # type: ignore[no-any-return]

    def test_en_and_de_name_the_picker_and_its_errors_in_both_flows(self) -> None:
        for lang in ("en", "de"):
            data = self._load(lang)
            for section, step in (("config", "user"), ("options", "init")):
                assert data[section]["step"][step]["data"][EPS], (lang, section)
                errors = data[section]["error"]
                for error in (
                    "eps_needs_power_class",
                    "eps_needs_measurement",
                    "eps_unit_not_power",
                ):
                    assert errors[error], (lang, section, error)

    def test_the_description_mentions_the_port_and_the_sign(self) -> None:
        for lang, words in (
            ("en", ("EPS", "positive", "negative")),
            ("de", ("EPS", "positiv", "negativ")),
        ):
            data = self._load(lang)
            for section, step in (("config", "user"), ("options", "init")):
                text = data[section]["step"][step]["description"]
                for word in words:
                    assert word in text, (lang, section, word)


class TestDebugExportOption:
    """TASK-0037: 'write a debug export with every history recalculation', default off."""

    def _form(self, step: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        return TestSchemaHasTheFourCounterPickers()._form(step, options)

    def test_both_flows_offer_a_switch_that_is_off_by_default(self) -> None:
        for step in ("user", "init"):
            marker = _keys(self._form(step))[_const.CONF_DEBUG_EXPORT]
            assert marker.required is False and marker.default is False, step
            by_key = {m.schema: cfg for m, cfg in self._form(step)["data_schema"].schema.items()}
            assert by_key[_const.CONF_DEBUG_EXPORT] == {"boolean": {}}

    def test_the_options_flow_shows_the_saved_value(self) -> None:
        options = {PV: ["sensor.pv"], CHARGE: "sensor.charge", _const.CONF_DEBUG_EXPORT: True}
        assert _keys(self._form("init", options))[_const.CONF_DEBUG_EXPORT].default is True

    def test_the_switch_is_saved_as_submitted(self) -> None:
        flow = _config_flow.EffyOptionsFlow(type("Entry", (), {"options": {}})())
        flow.hass = _hass_with_outputs()
        saved = asyncio.run(
            flow.async_step_init(
                {PV: ["sensor.pv"], CHARGE: "sensor.charge", _const.CONF_DEBUG_EXPORT: True}
            )
        )
        assert saved["type"] == "create_entry"
        assert saved["data"][_const.CONF_DEBUG_EXPORT] is True

    def test_en_and_de_name_it_in_both_flows(self) -> None:
        import json

        for lang in ("en", "de"):
            data = json.loads((_base / "translations" / f"{lang}.json").read_text("utf-8"))
            for section, step in (("config", "user"), ("options", "init")):
                assert data[section]["step"][step]["data"][_const.CONF_DEBUG_EXPORT], (lang, step)


ADDITIONAL = _const.CONF_ADDITIONAL_SENSORS


class TestAdditionalSensorsInTheForm:
    """TASK-0047: the optional list of additional sensors (ADR-028 decision 1)."""

    def _form(self, step: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        return TestSchemaHasTheFourCounterPickers()._form(step, options)

    def test_both_flows_offer_one_optional_multi_entity_picker_for_sensors(self) -> None:
        for step in ("user", "init"):
            form = self._form(step)
            assert not _keys(form)[ADDITIONAL].required
            cfg = {m.schema: c for m, c in form["data_schema"].schema.items()}[ADDITIONAL]
            # no device class or state class filter: any sensor entity
            assert cfg == {"entity": {"multiple": True, "domain": ["sensor"]}}

    def test_the_options_flow_suggests_the_saved_list_and_an_entry_without_one_gets_none(
        self,
    ) -> None:
        saved = self._form("init", {PV: ["sensor.pv"], ADDITIONAL: ["sensor.a", "sensor.b"]})
        assert _keys(saved)[ADDITIONAL].description == {"suggested_value": ["sensor.a", "sensor.b"]}
        bare = self._form("init", {PV: ["sensor.pv"]})
        assert _keys(bare)[ADDITIONAL].description == {"suggested_value": []}
        assert _keys(bare)[ADDITIONAL].default is _MISSING  # a default would revive a cleared list


class TestAdditionalSensorsValidation:
    BASE: dict[str, Any] = {PV: ["sensor.pv"], GRID_IMPORT: "sensor.g", CHARGE: "sensor.charge"}

    def _hass(self, **units: str | None) -> _FakeHass:
        states = dict(_hass_with_outputs().states._states)
        for entity_id, unit in units.items():
            attrs: dict[str, Any] = {} if unit is None else {"unit_of_measurement": unit}
            states[f"sensor.{entity_id}"] = _FakeState(None, **attrs)
        return _FakeHass(states)

    def _submit(
        self, extra: dict[str, Any], step: str = "user", hass: _FakeHass | None = None
    ) -> dict[str, Any]:
        user_input = {**self.BASE, **extra}
        hass = hass or self._hass()
        if step == "user":
            flow = _config_flow.EffyConfigFlow()
            flow.hass = hass
            return asyncio.run(flow.async_step_user(user_input))
        entry = type("Entry", (), {"options": {}})()
        options_flow = _config_flow.EffyOptionsFlow(entry)
        options_flow.hass = hass
        return asyncio.run(options_flow.async_step_init(user_input))

    def _errors(self, extra: dict[str, Any], hass: _FakeHass | None = None) -> dict[str, str]:
        result = self._submit(extra, hass=hass)
        return dict(result.get("errors", {})) if result["type"] == "form" else {}

    def test_a_list_of_free_sensors_is_saved_as_given(self) -> None:
        result = self._submit({ADDITIONAL: ["sensor.grid_in", "sensor.house"]})
        assert result["type"] == "create_entry"
        assert result["options"][ADDITIONAL] == ["sensor.grid_in", "sensor.house"]

    def test_without_the_list_or_with_it_emptied_nothing_is_saved_for_it(self) -> None:
        extras: tuple[dict[str, Any], ...] = ({}, {ADDITIONAL: []}, {ADDITIONAL: None})
        for extra in extras:
            assert ADDITIONAL not in self._submit(extra)["options"]

    @pytest.mark.parametrize(
        "role_input",
        [
            {PV: ["sensor.pv", "sensor.x"]},
            {GRID_IMPORT: "sensor.x"},
            {DISCHARGE: "sensor.x"},
            {CHARGE: "sensor.x"},
            {GRID_EXPORT: "sensor.x"},
            {EPS: "sensor.x"},
            {SOC: "sensor.x"},
            {SOC: "sensor.soc", MIN_SOC: "sensor.x"},
            {SOC: "sensor.soc", MAX_SOC: "sensor.x"},
        ],
    )
    def test_a_sensor_that_has_a_role_is_refused_on_the_additional_field(
        self, role_input: dict[str, Any]
    ) -> None:
        hass = _hass_with_outputs()
        for entity_id in ("sensor.x", "sensor.soc"):
            hass.states._states.setdefault(
                entity_id, _FakeState(None, state_class="measurement", unit_of_measurement="W")
            )
        errors = self._errors({**role_input, ADDITIONAL: ["sensor.x"]}, hass=hass)
        assert errors == {ADDITIONAL: "sensor_in_two_roles"}

    def test_the_same_sensor_listed_twice_is_refused(self) -> None:
        errors = self._errors({ADDITIONAL: ["sensor.a", "sensor.b", "sensor.a"]})
        assert errors == {ADDITIONAL: "sensor_in_two_roles"}

    @pytest.mark.parametrize("unit", ["W", "kW", "Wh", "kWh", "°C", "%", "V", "A", "MWh", None])
    def test_any_unit_or_no_unit_is_accepted(self, unit: str | None) -> None:
        assert self._errors({ADDITIONAL: ["sensor.a"]}, hass=self._hass(a=unit)) == {}

    def test_a_sensor_without_a_state_cannot_be_judged_and_is_accepted(self) -> None:
        assert self._errors({ADDITIONAL: ["sensor.nowhere"]}) == {}

    def test_a_role_conflict_is_reported_before_a_unit_problem(self) -> None:
        errors = self._errors(
            {ADDITIONAL: ["sensor.a", "sensor.pv"]}, hass=self._hass(a="°C", pv="W")
        )
        assert errors == {ADDITIONAL: "sensor_in_two_roles"}

    def test_the_options_flow_validates_and_saves_the_same_way(self) -> None:
        assert self._submit({ADDITIONAL: ["sensor.pv"]}, step="init")["errors"] == {
            ADDITIONAL: "sensor_in_two_roles"
        }
        ok = self._submit({ADDITIONAL: ["sensor.a"]}, step="init")
        assert ok["type"] == "create_entry" and ok["data"][ADDITIONAL] == ["sensor.a"]

    def test_the_additional_sensors_are_no_input_and_no_output(self) -> None:
        # an entry with only additional sensors still needs an input and an output
        errors = self._errors({PV: [], GRID_IMPORT: None, ADDITIONAL: ["sensor.a"]})
        assert errors == {PV: "at_least_one_input"}
        errors = self._errors({CHARGE: None, ADDITIONAL: ["sensor.a"]})
        assert errors == {CHARGE: "at_least_one_output"}


HOUSEHOLD_IMPORT = _const.CONF_HOUSEHOLD_IMPORT_SENSOR
HOUSEHOLD_EXPORT = _const.CONF_HOUSEHOLD_EXPORT_SENSOR


class TestHouseholdMeterInTheForm:
    """TASK-0048: the two optional household meter pickers (ADR-029 decision 1)."""

    def _form(self, step: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        return TestSchemaHasTheFourCounterPickers()._form(step, options)

    @pytest.mark.parametrize("key", [HOUSEHOLD_IMPORT, HOUSEHOLD_EXPORT])
    def test_both_flows_offer_an_optional_single_sensor_picker_without_a_class_filter(
        self, key: str
    ) -> None:
        assert key in ("household_import_sensor", "household_export_sensor")
        for step in ("user", "init"):
            form = self._form(step)
            assert not _keys(form)[key].required
            cfg = {m.schema: c for m, c in form["data_schema"].schema.items()}[key]
            # one sensor entity, no device class or state class filter
            assert cfg == {"entity": {"domain": ["sensor"]}}

    def test_the_options_flow_suggests_the_saved_sensors_and_never_defaults_them(self) -> None:
        saved = self._form(
            "init",
            {PV: ["sensor.pv"], HOUSEHOLD_IMPORT: "sensor.hi", HOUSEHOLD_EXPORT: "sensor.he"},
        )
        assert _keys(saved)[HOUSEHOLD_IMPORT].description == {"suggested_value": "sensor.hi"}
        assert _keys(saved)[HOUSEHOLD_EXPORT].description == {"suggested_value": "sensor.he"}
        bare = self._form("init", {PV: ["sensor.pv"]})
        for key in (HOUSEHOLD_IMPORT, HOUSEHOLD_EXPORT):
            assert _keys(bare)[key].description is None
            assert _keys(bare)[key].default is _MISSING  # a default would revive a cleared picker


class TestHouseholdMeterValidation:
    BASE: dict[str, Any] = {PV: ["sensor.pv"], GRID_IMPORT: "sensor.g", CHARGE: "sensor.charge"}

    def _hass(self, **units: str | None) -> _FakeHass:
        states = dict(_hass_with_outputs().states._states)
        for entity_id, unit in units.items():
            attrs: dict[str, Any] = {} if unit is None else {"unit_of_measurement": unit}
            states[f"sensor.{entity_id}"] = _FakeState(None, **attrs)
        return _FakeHass(states)

    def _submit(
        self, extra: dict[str, Any], step: str = "user", hass: _FakeHass | None = None
    ) -> dict[str, Any]:
        return TestAdditionalSensorsValidation()._submit(extra, step=step, hass=hass)

    def _errors(self, extra: dict[str, Any], hass: _FakeHass | None = None) -> dict[str, str]:
        result = self._submit(extra, hass=hass)
        return dict(result.get("errors", {})) if result["type"] == "form" else {}

    def test_an_import_alone_and_an_import_with_an_export_are_saved_as_given(self) -> None:
        only = self._submit({HOUSEHOLD_IMPORT: "sensor.hi"})
        assert only["type"] == "create_entry"
        assert only["options"][HOUSEHOLD_IMPORT] == "sensor.hi"
        assert HOUSEHOLD_EXPORT not in only["options"]
        both = self._submit({HOUSEHOLD_IMPORT: "sensor.hi", HOUSEHOLD_EXPORT: "sensor.he"})
        assert both["options"][HOUSEHOLD_IMPORT] == "sensor.hi"
        assert both["options"][HOUSEHOLD_EXPORT] == "sensor.he"

    def test_without_the_pickers_or_with_them_emptied_nothing_is_saved_for_them(self) -> None:
        extras: tuple[dict[str, Any], ...] = (
            {},
            {HOUSEHOLD_IMPORT: None, HOUSEHOLD_EXPORT: None},
            {HOUSEHOLD_IMPORT: "", HOUSEHOLD_EXPORT: ""},
        )
        for extra in extras:
            options = self._submit(extra)["options"]
            assert HOUSEHOLD_IMPORT not in options and HOUSEHOLD_EXPORT not in options

    def test_an_export_without_an_import_is_refused_on_the_export_picker(self) -> None:
        assert self._errors({HOUSEHOLD_EXPORT: "sensor.he"}) == {
            HOUSEHOLD_EXPORT: "household_export_needs_import"
        }

    @pytest.mark.parametrize("key", [HOUSEHOLD_IMPORT, HOUSEHOLD_EXPORT])
    @pytest.mark.parametrize(
        "role_input",
        [
            {PV: ["sensor.pv", "sensor.x"]},
            {GRID_IMPORT: "sensor.x"},
            {DISCHARGE: "sensor.x"},
            {CHARGE: "sensor.x"},
            {GRID_EXPORT: "sensor.x"},
            {EPS: "sensor.x"},
            {SOC: "sensor.x"},
            {SOC: "sensor.soc", MIN_SOC: "sensor.x"},
            {SOC: "sensor.soc", MAX_SOC: "sensor.x"},
            {ADDITIONAL: ["sensor.x"]},
        ],
    )
    def test_a_sensor_that_has_a_role_is_refused_on_the_household_field(
        self, key: str, role_input: dict[str, Any]
    ) -> None:
        hass = _hass_with_outputs()
        for entity_id in ("sensor.x", "sensor.soc"):
            hass.states._states.setdefault(
                entity_id, _FakeState(None, state_class="measurement", unit_of_measurement="W")
            )
        household = (
            {HOUSEHOLD_IMPORT: "sensor.x"}
            if key == HOUSEHOLD_IMPORT
            else {HOUSEHOLD_IMPORT: "sensor.hi", HOUSEHOLD_EXPORT: "sensor.x"}
        )
        errors = self._errors({**role_input, **household}, hass=hass)
        # the error sits on the later field: the household picker, also against the additional list
        assert errors == {key: "sensor_in_two_roles"}

    def test_the_same_sensor_as_import_and_export_is_refused_on_the_export_picker(self) -> None:
        errors = self._errors({HOUSEHOLD_IMPORT: "sensor.hi", HOUSEHOLD_EXPORT: "sensor.hi"})
        assert errors == {HOUSEHOLD_EXPORT: "sensor_in_two_roles"}

    @pytest.mark.parametrize("key", [HOUSEHOLD_IMPORT, HOUSEHOLD_EXPORT])
    @pytest.mark.parametrize("unit", ["W", "kW", "Wh", "kWh", None])
    def test_a_unit_of_power_or_energy_or_no_unit_is_accepted(
        self, key: str, unit: str | None
    ) -> None:
        extra = {HOUSEHOLD_IMPORT: "sensor.hi"}
        extra[key] = "sensor.m"
        if key == HOUSEHOLD_EXPORT:
            extra[HOUSEHOLD_IMPORT] = "sensor.hi"
        assert self._errors(extra, hass=self._hass(m=unit, hi="W")) == {}

    @pytest.mark.parametrize("key", [HOUSEHOLD_IMPORT, HOUSEHOLD_EXPORT])
    @pytest.mark.parametrize("unit", ["°C", "%", "V", "A", "MWh"])
    def test_another_unit_is_refused_on_that_picker(self, key: str, unit: str) -> None:
        extra = {HOUSEHOLD_IMPORT: "sensor.hi"}
        extra[key] = "sensor.m"
        errors = self._errors(extra, hass=self._hass(m=unit, hi="W"))
        assert errors == {key: "household_unit_not_supported"}

    def test_a_sensor_without_a_state_cannot_be_judged_and_is_accepted(self) -> None:
        assert self._errors({HOUSEHOLD_IMPORT: "sensor.nowhere"}) == {}

    def test_a_role_conflict_is_reported_before_the_export_and_the_unit_problems(self) -> None:
        errors = self._errors(
            {HOUSEHOLD_EXPORT: "sensor.pv"}, hass=self._hass(pv="°C")
        )  # no import, a role, a bad unit: the role wins
        assert errors == {HOUSEHOLD_EXPORT: "sensor_in_two_roles"}

    def test_the_household_sensors_are_no_input_and_no_output(self) -> None:
        errors = self._errors({PV: [], GRID_IMPORT: None, HOUSEHOLD_IMPORT: "sensor.hi"})
        assert errors == {PV: "at_least_one_input"}
        errors = self._errors({CHARGE: None, HOUSEHOLD_IMPORT: "sensor.hi"})
        assert errors == {CHARGE: "at_least_one_output"}

    def test_the_options_flow_validates_and_saves_the_same_way(self) -> None:
        assert self._submit({HOUSEHOLD_EXPORT: "sensor.he"}, step="init")["errors"] == {
            HOUSEHOLD_EXPORT: "household_export_needs_import"
        }
        assert self._submit({HOUSEHOLD_IMPORT: "sensor.pv"}, step="init")["errors"] == {
            HOUSEHOLD_IMPORT: "sensor_in_two_roles"
        }
        ok = self._submit({HOUSEHOLD_IMPORT: "sensor.hi", HOUSEHOLD_EXPORT: "sensor.he"}, "init")
        assert ok["type"] == "create_entry"
        assert ok["data"][HOUSEHOLD_IMPORT] == "sensor.hi"
        assert ok["data"][HOUSEHOLD_EXPORT] == "sensor.he"

    @pytest.mark.parametrize("lang", ["en", "de"])
    def test_the_labels_and_the_errors_are_translated_in_both_flows(self, lang: str) -> None:
        import json

        data = json.loads((_base / "translations" / f"{lang}.json").read_text("utf-8"))
        for section, step in (("config", "user"), ("options", "init")):
            labels = data[section]["step"][step]["data"]
            assert labels[HOUSEHOLD_IMPORT] and labels[HOUSEHOLD_EXPORT]
            description = data[section]["step"][step]["description"]
            assert ("household import" if lang == "en" else "Hausbezug") in description
            for error in ("household_export_needs_import", "household_unit_not_supported"):
                assert data[section]["error"][error], (lang, section, error)


class TestNoiseOptions:
    """TASK-0053: the noise switch (off) and the offset percentile d (20, 0 to 100)."""

    SWITCH = _const.CONF_PV_NOISE_DEDUCTION
    PERCENTILE = _const.CONF_NOISE_OFFSET_PERCENTILE

    def _form(self, step: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        return TestSchemaHasTheFourCounterPickers()._form(step, options)

    def _save(self, extra: dict[str, Any]) -> dict[str, Any]:
        flow = _config_flow.EffyOptionsFlow(type("Entry", (), {"options": {}})())
        flow.hass = _hass_with_outputs()
        result: dict[str, Any] = asyncio.run(
            flow.async_step_init({PV: ["sensor.pv"], CHARGE: "sensor.charge", **extra})
        )
        return result

    def test_both_flows_offer_the_switch_off_and_the_percentile_20(self) -> None:
        for step in ("user", "init"):
            form = self._form(step)
            keys = _keys(form)
            assert keys[self.SWITCH].required is False and keys[self.SWITCH].default is False
            assert keys[self.PERCENTILE].default == 20
            by_key = {m.schema: cfg for m, cfg in form["data_schema"].schema.items()}
            assert by_key[self.SWITCH] == {"boolean": {}}
            number = by_key[self.PERCENTILE]["number"]
            assert (number["min"], number["max"], number["step"]) == (0, 100, 1)

    def test_an_entry_saved_before_reads_the_defaults_in_the_form(self) -> None:
        keys = _keys(self._form("init", {PV: ["sensor.pv"], CHARGE: "sensor.charge"}))
        assert keys[self.SWITCH].default is False and keys[self.PERCENTILE].default == 20

    def test_the_options_flow_shows_the_saved_values(self) -> None:
        keys = _keys(self._form("init", {self.SWITCH: True, self.PERCENTILE: 35}))
        assert keys[self.SWITCH].default is True and keys[self.PERCENTILE].default == 35

    def test_the_values_are_saved_as_a_bool_and_a_whole_number(self) -> None:
        saved = self._save({self.SWITCH: True, self.PERCENTILE: 35.0})
        assert saved["type"] == "create_entry"
        assert saved["data"][self.SWITCH] is True
        assert saved["data"][self.PERCENTILE] == 35
        assert isinstance(saved["data"][self.PERCENTILE], int)

    @pytest.mark.parametrize("bad", [-1, 101, 20.5, 1000])
    def test_a_percentile_outside_0_to_100_or_not_whole_is_a_field_error(self, bad: Any) -> None:
        result = self._save({self.PERCENTILE: bad})
        assert result["type"] == "form"
        assert result["errors"] == {self.PERCENTILE: "noise_offset_percentile_out_of_range"}

    @pytest.mark.parametrize("good", [0, 20, 100, 100.0])
    def test_the_ends_of_the_range_are_accepted(self, good: Any) -> None:
        assert self._save({self.PERCENTILE: good})["type"] == "create_entry"

    SEARCH = _const.CONF_NOISE_OFFSET_SEARCH

    def test_both_flows_offer_the_search_as_a_dropdown_with_wider_gap_as_default(self) -> None:
        for step in ("user", "init"):
            form = self._form(step)
            assert _keys(form)[self.SEARCH].default == "wider_gap"
            by_key = {m.schema: cfg for m, cfg in form["data_schema"].schema.items()}
            select = by_key[self.SEARCH]["select"]
            assert select["options"] == ["wider_gap", "two_best"]
            assert select["mode"] == "dropdown"
            assert select["translation_key"] == "noise_offset_search"

    def test_an_entry_saved_before_shows_wider_gap_and_a_saved_choice_is_shown(self) -> None:
        old = self._form("init", {PV: ["sensor.pv"], CHARGE: "sensor.charge"})
        assert _keys(old)[self.SEARCH].default == "wider_gap"
        saved = self._form("init", {self.SEARCH: "two_best"})
        assert _keys(saved)[self.SEARCH].default == "two_best"

    @pytest.mark.parametrize("choice", ["wider_gap", "two_best"])
    def test_a_choice_is_saved_as_given(self, choice: str) -> None:
        saved = self._save({self.SEARCH: choice})
        assert saved["type"] == "create_entry"
        assert saved["data"][self.SEARCH] == choice

    def test_an_unknown_search_is_a_field_error(self) -> None:
        result = self._save({self.SEARCH: "golden_section"})
        assert result["type"] == "form"
        assert result["errors"] == {self.SEARCH: "noise_offset_search_unknown"}

    SCORE = _const.CONF_NOISE_OFFSET_SCORE

    def test_both_flows_offer_the_scoring_slots_as_a_dropdown_with_pv_slots_as_default(
        self,
    ) -> None:
        for step in ("user", "init"):
            form = self._form(step)
            assert _keys(form)[self.SCORE].default == "pv_slots"
            by_key = {m.schema: cfg for m, cfg in form["data_schema"].schema.items()}
            select = by_key[self.SCORE]["select"]
            assert select["options"] == ["pv_slots", "all_slots"]
            assert select["mode"] == "dropdown"
            assert select["translation_key"] == "noise_offset_score"

    def test_an_entry_saved_before_shows_pv_slots_and_a_saved_choice_is_shown(self) -> None:
        old = self._form("init", {PV: ["sensor.pv"], CHARGE: "sensor.charge"})
        assert _keys(old)[self.SCORE].default == "pv_slots"
        assert (
            _keys(self._form("init", {self.SCORE: "all_slots"}))[self.SCORE].default == "all_slots"
        )

    @pytest.mark.parametrize("choice", ["pv_slots", "all_slots"])
    def test_a_scoring_choice_is_saved_as_given(self, choice: str) -> None:
        saved = self._save({self.SCORE: choice})
        assert saved["type"] == "create_entry"
        assert saved["data"][self.SCORE] == choice

    def test_an_unknown_scoring_choice_is_a_field_error(self) -> None:
        result = self._save({self.SCORE: "some_slots"})
        assert result["type"] == "form"
        assert result["errors"] == {self.SCORE: "noise_offset_score_unknown"}

    def test_en_and_de_name_the_scoring_slots_their_error_and_their_choices(self) -> None:
        import json

        for lang in ("en", "de"):
            data = json.loads((_base / "translations" / f"{lang}.json").read_text("utf-8"))
            for section, step in (("config", "user"), ("options", "init")):
                assert data[section]["step"][step]["data"][self.SCORE], (lang, step)
                assert data[section]["error"]["noise_offset_score_unknown"], (lang, step)
            options = data["selector"]["noise_offset_score"]["options"]
            assert set(options) == {"pv_slots", "all_slots"} and all(options.values()), lang

    def test_en_and_de_name_the_search_its_error_and_its_choices(self) -> None:
        import json

        for lang in ("en", "de"):
            data = json.loads((_base / "translations" / f"{lang}.json").read_text("utf-8"))
            for section, step in (("config", "user"), ("options", "init")):
                assert data[section]["step"][step]["data"][self.SEARCH], (lang, step)
                assert data[section]["error"]["noise_offset_search_unknown"], (lang, step)
            options = data["selector"]["noise_offset_search"]["options"]
            assert set(options) == {"wider_gap", "two_best"} and all(options.values()), lang

    def test_en_and_de_name_both_and_the_error_in_both_flows(self) -> None:
        import json

        for lang in ("en", "de"):
            data = json.loads((_base / "translations" / f"{lang}.json").read_text("utf-8"))
            for section, step in (("config", "user"), ("options", "init")):
                names = data[section]["step"][step]["data"]
                assert names[self.SWITCH] and names[self.PERCENTILE], (lang, step)
                assert data[section]["error"]["noise_offset_percentile_out_of_range"], (lang, step)
