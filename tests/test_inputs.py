"""
Unit tests for the input-sensor role helpers and the silent migration of the
old ``input_sensors`` key (TASK-0008, ADR-019).

``inputs.py`` imports only ``const``, so no Home Assistant stubs are needed.
Uses the same importlib-by-file-path pattern as the other test modules
(ADR-000 §6).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

_base = Path(__file__).resolve().parent.parent / "custom_components" / "effy"
_pkg = ModuleType("effy_inputs_pkg")
_pkg.__path__ = [str(_base)]
_pkg.__package__ = "effy_inputs_pkg"
sys.modules["effy_inputs_pkg"] = _pkg


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"effy_inputs_pkg.{name}", _base / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    mod.__package__ = "effy_inputs_pkg"
    sys.modules[f"effy_inputs_pkg.{name}"] = mod
    spec.loader.exec_module(mod)
    return mod


_const = _load("const")
_inputs = _load("inputs")

PV = _const.CONF_PV_INPUT_SENSORS
GRID_IMPORT = _const.CONF_GRID_IMPORT_SENSOR
DISCHARGE = _const.CONF_DISCHARGE_SENSOR
CHARGE = _const.CONF_CHARGE_SENSOR
GRID_EXPORT = _const.CONF_GRID_EXPORT_SENSOR
SOC = _const.CONF_SOC_SENSOR
MIN_SOC = _const.CONF_MIN_SOC_SENSOR
MAX_SOC = _const.CONF_MAX_SOC_SENSOR
EPS = _const.CONF_EPS_SENSOR
LEGACY = _inputs.LEGACY_CONF_INPUT_SENSORS
# the ADR-019 keys: read nowhere any more (ADR-023 decision 1), only used to show they are ignored
OLD_BMS = "bms_input_sensors"
OLD_OUT = "output_sensors"


class TestKeys:
    def test_key_names_are_fixed_by_adr_023(self) -> None:
        assert PV == "pv_input_sensors"
        assert GRID_IMPORT == "grid_import_sensor"
        assert DISCHARGE == "discharge_sensor"
        assert CHARGE == "charge_sensor"
        assert GRID_EXPORT == "grid_export_sensor"
        assert LEGACY == "input_sensors"

    def test_the_battery_option_keys_are_fixed_by_adr_023(self) -> None:
        assert SOC == "soc_sensor"
        assert MIN_SOC == "min_soc_sensor"
        assert MAX_SOC == "max_soc_sensor"

    def test_the_eps_option_key_and_units_are_fixed_by_adr_026(self) -> None:
        assert EPS == "eps_sensor"
        assert set(_const.EPS_UNITS) == {"W", "kW"}

    def test_the_old_constants_are_gone(self) -> None:
        assert not hasattr(_const, "CONF_INPUT_SENSORS")
        assert not hasattr(_const, "CONF_BMS_INPUT_SENSORS")
        assert not hasattr(_const, "CONF_OUTPUT_SENSORS")
        for name in (
            "CONF_CAPACITY_ENTITY",
            "CONF_VALLEY_HYSTERESIS",
            "DEFAULT_VALLEY_HYSTERESIS",
            "MIN_VALLEY_HYSTERESIS",
            "CAPACITY_UNITS",
        ):
            assert not hasattr(_const, name), name
        for name in ("capacity_id", "valley_hysteresis", "battery_hysteresis"):
            assert not hasattr(_inputs, name), name


ALL_FOUR = {
    GRID_IMPORT: "sensor.grid_in",
    DISCHARGE: "sensor.discharge",
    CHARGE: "sensor.charge",
    GRID_EXPORT: "sensor.grid_out",
}


class TestRoleHelpers:
    def test_one_accessor_per_role_returns_its_entity_or_none(self) -> None:
        assert _inputs.grid_import_id(ALL_FOUR) == "sensor.grid_in"
        assert _inputs.discharge_id(ALL_FOUR) == "sensor.discharge"
        assert _inputs.charge_id(ALL_FOUR) == "sensor.charge"
        assert _inputs.grid_export_id(ALL_FOUR) == "sensor.grid_out"
        for accessor in (
            _inputs.grid_import_id,
            _inputs.discharge_id,
            _inputs.charge_id,
            _inputs.grid_export_id,
        ):
            assert accessor({}) is None
            assert accessor({GRID_IMPORT: None, DISCHARGE: "", CHARGE: None}) is None

    def test_bms_inputs_are_grid_import_then_discharge_and_outputs_charge_then_export(
        self,
    ) -> None:
        options = {**ALL_FOUR, PV: ["sensor.pv"]}
        assert _inputs.bms_input_ids(options) == ["sensor.grid_in", "sensor.discharge"]
        assert _inputs.output_ids(options) == ["sensor.charge", "sensor.grid_out"]
        assert _inputs.all_input_ids(options) == ["sensor.pv", "sensor.grid_in", "sensor.discharge"]

    def test_unset_roles_are_skipped(self) -> None:
        only = {DISCHARGE: "sensor.discharge", GRID_EXPORT: "sensor.grid_out"}
        assert _inputs.bms_input_ids(only) == ["sensor.discharge"]
        assert _inputs.output_ids(only) == ["sensor.grid_out"]
        assert _inputs.bms_input_ids({PV: ["sensor.pv"]}) == []
        assert _inputs.output_ids({}) == []

    def test_the_old_lists_are_ignored(self) -> None:
        old = {PV: ["sensor.pv"], OLD_BMS: ["sensor.bms"], OLD_OUT: ["sensor.out"]}
        assert _inputs.bms_input_ids(old) == []
        assert _inputs.output_ids(old) == []
        assert _inputs.all_input_ids(old) == ["sensor.pv"]

    def test_missing_pv_key_means_an_empty_list(self) -> None:
        assert _inputs.pv_input_ids({}) == []

    def test_all_inputs_is_the_mixed_pool_pv_first(self) -> None:
        options = {
            PV: ["sensor.pv_a", "sensor.pv_b"],
            GRID_IMPORT: "sensor.g",
            DISCHARGE: "sensor.d",
        }
        assert _inputs.all_input_ids(options) == [
            "sensor.pv_a",
            "sensor.pv_b",
            "sensor.g",
            "sensor.d",
        ]

    def test_a_pv_only_and_a_bms_only_system_are_possible(self) -> None:
        assert _inputs.all_input_ids({PV: ["sensor.pv"]}) == ["sensor.pv"]
        assert _inputs.all_input_ids({DISCHARGE: "sensor.bms"}) == ["sensor.bms"]

    def test_the_list_helpers_return_copies(self) -> None:
        options: dict[str, Any] = {PV: ["sensor.pv"], **ALL_FOUR}
        _inputs.pv_input_ids(options).append("sensor.other")
        _inputs.bms_input_ids(options).append("sensor.other")
        _inputs.output_ids(options).append("sensor.other")
        assert options[PV] == ["sensor.pv"]
        assert _inputs.bms_input_ids(options) == ["sensor.grid_in", "sensor.discharge"]
        assert _inputs.output_ids(options) == ["sensor.charge", "sensor.grid_out"]


class TestBatteryOptionAccessors:
    """TASK-0023: the SoC sensor (ADR-023 D1)."""

    def test_the_id_is_returned_and_an_unset_or_emptied_picker_is_none(self) -> None:
        assert _inputs.soc_id({SOC: "sensor.soc"}) == "sensor.soc"
        assert _inputs.soc_id({}) is None
        assert _inputs.soc_id({SOC: None}) is None
        assert _inputs.soc_id({SOC: ""}) is None

    def test_soc_is_neither_input_nor_output(self) -> None:
        # the waterfall's pools do not change (ADR-023 decision 12)
        plain = {PV: ["sensor.pv"], **ALL_FOUR}
        with_battery = {**plain, SOC: "sensor.soc"}
        assert _inputs.all_input_ids(with_battery) == _inputs.all_input_ids(plain)
        assert _inputs.bms_input_ids(with_battery) == _inputs.bms_input_ids(plain)
        assert _inputs.output_ids(with_battery) == _inputs.output_ids(plain)
        assert _inputs.pv_input_ids(with_battery) == ["sensor.pv"]

    def test_an_entry_without_the_option_has_none(self) -> None:
        # "an entry without it: nothing changes" — the battery efficiency simply has no inputs
        assert _inputs.soc_id({PV: ["sensor.pv"], **ALL_FOUR}) is None


class TestEpsAccessor:
    """TASK-0040: the EPS/UPS sensor is a role of its own and changes no pool (ADR-026)."""

    def test_the_id_is_returned_and_an_unset_or_emptied_picker_is_none(self) -> None:
        assert _inputs.eps_id({EPS: "sensor.eps"}) == "sensor.eps"
        assert _inputs.eps_id({EPS: ""}) is None
        assert _inputs.eps_id({EPS: None}) is None
        assert _inputs.eps_id({}) is None

    def test_the_eps_sensor_is_the_last_input_and_in_no_other_pool(self) -> None:
        # ADR-026: a member of the input list (fetched, smoothed and published like any
        # power-family input), never of the output list: the slot loop splits its value
        plain = {PV: ["sensor.pv"], **ALL_FOUR}
        with_eps = {**plain, EPS: "sensor.eps"}
        assert _inputs.all_input_ids(plain) == ["sensor.pv", "sensor.grid_in", "sensor.discharge"]
        assert _inputs.all_input_ids(with_eps) == [*_inputs.all_input_ids(plain), "sensor.eps"]
        assert _inputs.bms_input_ids(with_eps) == _inputs.bms_input_ids(plain)
        assert _inputs.output_ids(with_eps) == _inputs.output_ids(plain)
        assert _inputs.pv_input_ids(with_eps) == ["sensor.pv"]
        assert "sensor.eps" not in _inputs.output_ids(with_eps)

    def test_an_eps_sensor_alone_is_the_only_input(self) -> None:
        assert _inputs.all_input_ids({EPS: "sensor.eps"}) == ["sensor.eps"]
        assert _inputs.all_input_ids({EPS: ""}) == []

    def test_an_entry_without_the_option_has_none(self) -> None:
        assert _inputs.eps_id({PV: ["sensor.pv"], **ALL_FOUR}) is None

    def test_the_eps_sensor_is_not_a_new_key_for_the_legacy_migration(self) -> None:
        # only the PV list and the four counters decide whether the old list is moved
        options = {LEGACY: ["sensor.a"], EPS: "sensor.eps"}
        assert _inputs.legacy_inputs_were_moved(options) is True
        migrated = _inputs.migrate_legacy_input_options(options)
        assert (
            migrated is not None and migrated[PV] == ["sensor.a"] and migrated[EPS] == "sensor.eps"
        )


class TestMinMaxSocAccessors:
    """The BMS's min/max SoC sensors are roles of their own and change no pool."""

    def test_the_ids_are_returned_and_an_unset_or_emptied_picker_is_none(self) -> None:
        options = {MIN_SOC: "sensor.min_soc", MAX_SOC: "sensor.max_soc"}
        assert _inputs.min_soc_id(options) == "sensor.min_soc"
        assert _inputs.max_soc_id(options) == "sensor.max_soc"
        for accessor in (_inputs.min_soc_id, _inputs.max_soc_id):
            assert accessor({}) is None
            assert accessor({MIN_SOC: None, MAX_SOC: ""}) is None

    def test_they_are_in_no_pool_and_not_in_the_formula_signature(self) -> None:
        plain = {PV: ["sensor.pv"], **ALL_FOUR, SOC: "sensor.soc"}
        with_limits = {**plain, MIN_SOC: "sensor.min_soc", MAX_SOC: "sensor.max_soc"}
        assert _inputs.all_input_ids(with_limits) == _inputs.all_input_ids(plain)
        assert _inputs.output_ids(with_limits) == _inputs.output_ids(plain)
        assert _inputs.formula_signature(with_limits) == _inputs.formula_signature(plain)

    def test_a_limit_sensor_is_not_an_additional_or_household_sensor(self) -> None:
        options = {
            SOC: "sensor.soc",
            MIN_SOC: "sensor.min_soc",
            MAX_SOC: "sensor.max_soc",
            _const.CONF_ADDITIONAL_SENSORS: ["sensor.min_soc", "sensor.max_soc", "sensor.extra"],
            _const.CONF_HOUSEHOLD_IMPORT_SENSOR: "sensor.max_soc",
        }
        assert _inputs.household_ids(options) == []
        assert _inputs.additional_ids(options) == ["sensor.extra"]


class TestMigrateLegacyInputOptions:
    def test_returns_none_when_there_is_no_old_key(self) -> None:
        assert _inputs.migrate_legacy_input_options({PV: ["sensor.pv"], CHARGE: "sensor.c"}) is None
        assert _inputs.migrate_legacy_input_options({}) is None

    def test_the_old_list_becomes_the_pv_list_and_nothing_else_is_invented(self) -> None:
        old = {
            LEGACY: ["sensor.pv", "sensor.bms_bat"],
            OLD_OUT: ["sensor.export"],
            "max_history_days": 7,
        }
        new = _inputs.migrate_legacy_input_options(old)
        assert new == {
            PV: ["sensor.pv", "sensor.bms_bat"],
            OLD_OUT: ["sensor.export"],  # ignored, not migrated: the human assigns the counters
            "max_history_days": 7,
        }
        assert LEGACY not in new

    def test_the_given_options_are_not_mutated(self) -> None:
        old = {LEGACY: ["sensor.pv"], OLD_OUT: ["sensor.export"]}
        _inputs.migrate_legacy_input_options(old)
        assert old == {LEGACY: ["sensor.pv"], OLD_OUT: ["sensor.export"]}

    def test_new_keys_win_and_the_old_key_is_dropped_unread(self) -> None:
        old = {LEGACY: ["sensor.old"], PV: ["sensor.pv"], CHARGE: "sensor.c"}
        new = _inputs.migrate_legacy_input_options(old)
        assert new == {PV: ["sensor.pv"], CHARGE: "sensor.c"}

    def test_any_new_key_is_enough_to_win(self) -> None:
        for key, value in [(PV, ["sensor.p"]), (GRID_IMPORT, "x"), (DISCHARGE, "x"),
                           (CHARGE, "x"), (GRID_EXPORT, "x")]:  # fmt: skip
            result = _inputs.migrate_legacy_input_options({LEGACY: ["sensor.old"], key: value})
            assert result == {key: value}  # nothing is invented for the other roles

    def test_the_adr_019_keys_are_not_new_keys(self) -> None:
        # an old bms list next to the legacy key is garbage, not a decision: the legacy list moves
        result = _inputs.migrate_legacy_input_options(
            {LEGACY: ["sensor.old"], OLD_BMS: ["sensor.b"]}
        )
        assert result == {PV: ["sensor.old"], OLD_BMS: ["sensor.b"]}

    def test_the_migration_reports_whether_inputs_were_moved(self) -> None:
        moved = _inputs.legacy_inputs_were_moved({LEGACY: ["sensor.old"]})
        dropped = _inputs.legacy_inputs_were_moved({LEGACY: ["sensor.old"], PV: ["sensor.pv"]})
        assert moved is True
        assert dropped is False


class TestNoiseOptionAccessors:
    """TASK-0053: the noise switch and the offset percentile (ADR-030 decisions 2, 8)."""

    def test_an_entry_without_them_reads_as_off_and_20(self) -> None:
        assert _inputs.pv_noise_deduction_on({}) is False
        assert _inputs.noise_offset_percentile({}) == 20

    def test_saved_values_are_read(self) -> None:
        options = {_const.CONF_PV_NOISE_DEDUCTION: True, _const.CONF_NOISE_OFFSET_PERCENTILE: 35.0}
        assert _inputs.pv_noise_deduction_on(options) is True
        assert _inputs.noise_offset_percentile(options) == 35
        assert isinstance(_inputs.noise_offset_percentile(options), int)

    def test_the_offset_scoring_slots_are_pv_slots_unless_saved_as_one_of_the_choices(
        self,
    ) -> None:
        assert _inputs.noise_offset_score({}) == "pv_slots"
        assert _inputs.noise_offset_score({"noise_offset_score": "all_slots"}) == "all_slots"
        assert _inputs.noise_offset_score({"noise_offset_score": "pv_slots"}) == "pv_slots"
        assert _inputs.noise_offset_score({"noise_offset_score": "nonsense"}) == "pv_slots"
        assert _inputs.noise_offset_score({"noise_offset_score": None}) == "pv_slots"

    def test_the_offset_search_is_wider_gap_unless_saved_as_one_of_the_choices(self) -> None:
        assert _inputs.noise_offset_search({}) == "wider_gap"
        assert _inputs.noise_offset_search({"noise_offset_search": "two_best"}) == "two_best"
        assert _inputs.noise_offset_search({"noise_offset_search": "wider_gap"}) == "wider_gap"
        assert _inputs.noise_offset_search({"noise_offset_search": "nonsense"}) == "wider_gap"
        assert _inputs.noise_offset_search({"noise_offset_search": None}) == "wider_gap"
