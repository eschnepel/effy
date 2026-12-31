"""TASK-0055 — the entity ``sensor.effy_<slug>_noise_deducted`` of a PV input (ADR-030 decision 7).

The series is written by ``history.async_update_noise_deducted`` (see
``test_pv_noise_deducted_series``); the entity gives it a place to attach to, a live state and its
place in the published contract. ``sensor.py`` is the real module loaded by
``test_standby_sensor`` with Home Assistant stubbed.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.harness.loader import patch_package
from tests.support import GROUP_KEYS
from tests.harness.published_sensors import _Coordinator, _Entry, _last
from tests.harness.sensor_setup import ENERGY, POWER, _Platform, _SetupEntry, _state
from tests.harness.standby_sensor import _Registry, _registry, _sensor

PV = "sensor.pv_south"
ID = "sensor.effy_pv_south_noise_deducted"
UNIQUE = "entry1_pv_south_noise_deducted"
BASE = Path(__file__).resolve().parents[1] / "custom_components" / "effy"


class _PvCoordinator(_Coordinator):
    def __init__(self, pv: list[str] | None = None) -> None:
        super().__init__()
        self.pv_input_ids = [PV] if pv is None else pv
        self.noise_levels: dict[str, Any] = {}


def _hass(states: dict[str, Any] | None = None) -> Any:
    return SimpleNamespace(states=SimpleNamespace(get=(states or {}).get))


def _entity(coordinator: _Coordinator | None = None, source: str = PV, states: Any = None) -> Any:
    return _sensor.EffyNoiseDeductedSensor(
        _hass(states), _Entry(), coordinator or _PvCoordinator(), source
    )


class TestIdentity:
    def test_ids_class_and_unit(self) -> None:
        entity = _entity()
        assert entity.entity_id == ID
        assert entity.unique_id == UNIQUE
        assert entity._attr_translation_key == "pv_noise_deducted"
        assert entity._attr_state_class == "measurement"
        assert entity._attr_device_class == "power"
        assert entity._attr_has_entity_name is True
        assert entity.device_info["name"] == "Effy"

    def test_the_entity_id_is_fixed_and_cannot_be_renamed_by_the_registry(self) -> None:
        entity = _entity()
        entity.entity_id = "sensor.something_else"
        assert entity.entity_id == ID

    def test_the_name_has_the_sources_friendly_name_or_its_slug(self) -> None:
        named = _entity(states={PV: _state({"friendly_name": "PV South"})})
        assert named.translation_placeholders == {"source_name": "PV South"}
        assert _entity().translation_placeholders == {"source_name": "pv_south"}

    def test_the_translations_name_it_in_english_and_german(self) -> None:
        en = json.loads((BASE / "translations" / "en.json").read_text(encoding="utf-8"))
        de = json.loads((BASE / "translations" / "de.json").read_text(encoding="utf-8"))
        assert (
            en["entity"]["sensor"]["pv_noise_deducted"]["name"] == "{source_name} (noise-deducted)"
        )
        german = de["entity"]["sensor"]["pv_noise_deducted"]["name"]
        assert (
            "{source_name}" in german
            and german != en["entity"]["sensor"]["pv_noise_deducted"]["name"]
        )


class TestPublished:
    async def test_it_is_published_as_the_noise_deducted_series_of_the_pv_input(self) -> None:
        coordinator = _PvCoordinator()
        entity = _entity(coordinator)
        await entity.async_added_to_hass()
        descriptor = coordinator.registry[ID]
        assert [descriptor[k] for k in GROUP_KEYS] == [
            "noise_deducted",
            "power",
            "source",
            "slot",
            "pv",
            "input",
            "pv",
            ["mean", "state"],
        ]
        assert descriptor["source_entity_id"] == PV  # listed under its input in ``sources``
        await entity.async_will_remove_from_hass()
        assert coordinator.registry == {}


class TestLiveStateAndRestore:
    def _live(
        self, monkeypatch: pytest.MonkeyPatch, reading: str, levels: Any = None
    ) -> tuple[Any, dict[str, Any], list[Any]]:
        """An entity on a source holding ``reading``; returns it, the source states and the
        callbacks the state tracker received."""
        tracked: list[Any] = []

        def track(_hass: Any, ids: list[str], callback: Any) -> Any:
            tracked.append((ids, callback))
            return lambda: tracked.append("unsubscribed")

        patch_package(monkeypatch, _sensor, "async_track_state_change_event", track)
        states: dict[str, Any] = {PV: SimpleNamespace(state=reading, attributes=POWER)}
        coordinator = _PvCoordinator()
        coordinator.noise_levels = {} if levels is None else {PV: levels}
        entity = _entity(coordinator, states=states)
        writes: list[Any] = []
        entity.async_write_ha_state = lambda: writes.append(entity._attr_native_value)
        return entity, states, tracked

    async def test_every_change_of_the_source_is_a_live_value(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        levels = SimpleNamespace(gate=15.0, offset=10.0)
        entity, states, tracked = self._live(monkeypatch, "100", levels)
        await entity.async_added_to_hass()
        assert tracked[0][0] == [PV]
        assert entity._attr_native_value == 90.0  # at start, from the source's current state
        assert entity._attr_native_unit_of_measurement == "W"
        for reading, expected in (("15", 0.0), ("16.5", 6.5), ("0", 0.0), ("250.25", 240.25)):
            states[PV] = SimpleNamespace(state=reading, attributes=POWER)
            tracked[0][1](None)
            assert entity._attr_native_value == expected

    async def test_an_input_without_levels_shows_its_source_reading(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        entity, _states, _tracked = self._live(monkeypatch, "42.5")
        await entity.async_added_to_hass()
        assert entity._attr_native_value == 42.5

    @pytest.mark.parametrize("state", ["unavailable", "unknown", "nan"])
    async def test_a_source_without_a_number_makes_it_unknown(
        self, monkeypatch: pytest.MonkeyPatch, state: str
    ) -> None:
        entity, states, tracked = self._live(monkeypatch, "100")
        await entity.async_added_to_hass()
        states[PV] = SimpleNamespace(state=state, attributes=POWER)
        tracked[0][1](None)
        assert entity._attr_native_value is None

    async def test_a_slot_push_recalculates_from_the_source_and_does_not_show_the_slot_mean(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        levels = SimpleNamespace(gate=15.0, offset=10.0)
        entity, states, _tracked = self._live(monkeypatch, "100", levels)
        coordinator = entity._coordinator
        await entity.async_added_to_hass()
        states[PV] = SimpleNamespace(state="60", attributes=POWER)
        coordinator.updates[ID](17.54321, "W")  # the last slot's mean
        assert entity._attr_native_value == 50.0

    async def test_the_new_levels_apply_at_the_next_push(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        entity, _states, _tracked = self._live(monkeypatch, "100")
        coordinator = entity._coordinator
        await entity.async_added_to_hass()
        assert entity._attr_native_value == 100.0
        coordinator.noise_levels = {PV: SimpleNamespace(gate=15.0, offset=12.5)}
        coordinator.updates[ID](0.0, "W")
        assert entity._attr_native_value == 87.5

    async def test_the_source_listener_is_removed_with_the_entity(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        entity, _states, tracked = self._live(monkeypatch, "100")
        await entity.async_added_to_hass()
        await entity.async_will_remove_from_hass()
        assert "unsubscribed" in tracked

    async def test_it_restores_its_last_state(self) -> None:
        entity = _entity()
        entity.last_state = _last("12.5", {"unit_of_measurement": "W"})
        await entity.async_added_to_hass()
        assert entity._attr_native_value == 12.5
        assert entity._attr_native_unit_of_measurement == "W"

    @pytest.mark.parametrize("state", ["unknown", "unavailable", "not-a-number"])
    async def test_a_last_state_that_is_not_a_number_restores_nothing(self, state: str) -> None:
        entity = _entity()
        entity.last_state = _last(state, {"unit_of_measurement": "W"})
        await entity.async_added_to_hass()
        assert entity._attr_native_value is None


class TestWritesOnlyWhatChanged:
    """The live value is written to the state machine only when it differs from the last one;
    what the entity does when it never was added or the last state has no unit."""

    def _counted(self, monkeypatch: pytest.MonkeyPatch, reading: str, levels: Any = None) -> Any:
        entity, states, tracked = TestLiveStateAndRestore()._live(monkeypatch, reading, levels)
        writes: list[Any] = []
        entity.async_write_ha_state = lambda: writes.append(entity._attr_native_value)
        return entity, states, tracked, writes

    async def test_an_unchanged_source_reading_writes_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        levels = SimpleNamespace(gate=15.0, offset=10.0)
        entity, states, tracked, writes = self._counted(monkeypatch, "100", levels)
        await entity.async_added_to_hass()
        tracked[0][1](None)  # the same reading again
        assert writes == []
        states[PV] = SimpleNamespace(state="200", attributes=POWER)
        tracked[0][1](None)
        assert writes == [190.0]
        tracked[0][1](None)
        assert writes == [190.0]

    async def test_a_slot_push_that_leaves_the_value_as_it_is_writes_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        levels = SimpleNamespace(gate=15.0, offset=10.0)
        entity, _states, _tracked, writes = self._counted(monkeypatch, "100", levels)
        await entity.async_added_to_hass()
        entity._coordinator.updates[ID](0.0, "W")
        assert writes == []
        entity._coordinator.noise_levels = {PV: SimpleNamespace(gate=15.0, offset=20.0)}
        entity._coordinator.updates[ID](0.0, "W")  # new levels: a new value
        assert writes == [80.0]

    async def test_a_last_state_without_a_unit_restores_the_value_only(self) -> None:
        entity = _entity()
        unit_before = entity._attr_native_unit_of_measurement
        entity.last_state = _last("12.5", {})
        await entity.async_added_to_hass()
        assert entity._attr_native_value == 12.5
        assert entity._attr_native_unit_of_measurement == unit_before

    async def test_an_entity_that_never_was_added_is_removed_without_a_fuss(self) -> None:
        entity = _entity()
        await entity.async_will_remove_from_hass()
        await entity.async_will_remove_from_hass()  # and twice


class TestExistence:
    def _created(
        self, coordinator: _Coordinator, states: dict[str, Any] | None = None
    ) -> list[str]:
        entities = _sensor._noise_deducted_entities(_hass(states), _Entry(), coordinator)
        return [e.entity_id for e in entities]

    def test_one_per_pv_input(self) -> None:
        _registry[0] = _Registry({})
        both = _PvCoordinator(["sensor.pv_a", "sensor.pv_b"])
        assert self._created(both) == [
            "sensor.effy_pv_a_noise_deducted",
            "sensor.effy_pv_b_noise_deducted",
        ]
        assert _registry[0].removed == []

    def test_a_pv_input_that_is_an_energy_counter_has_none(self) -> None:
        _registry[0] = _Registry({})
        states = {"sensor.pv_a": _state(ENERGY), "sensor.pv_b": _state(POWER)}
        both = _PvCoordinator(["sensor.pv_a", "sensor.pv_b"])
        assert self._created(both, states) == ["sensor.effy_pv_b_noise_deducted"]

    def test_the_registered_entity_of_an_input_that_is_gone_is_removed_with_its_statistics_kept(
        self,
    ) -> None:
        _registry[0] = _Registry(
            {
                ("sensor", "effy", "entry1_pv_a_noise_deducted"): "sensor.effy_pv_a_noise_deducted",
                (
                    "sensor",
                    "effy",
                    "entry1_pv_gone_noise_deducted",
                ): "sensor.effy_pv_gone_noise_deducted",
                ("sensor", "effy", "entry1_pv_a_smoothed"): "sensor.effy_pv_a_smoothed",
            }
        )
        assert self._created(_PvCoordinator(["sensor.pv_a"])) == ["sensor.effy_pv_a_noise_deducted"]
        assert _registry[0].removed == ["sensor.effy_pv_gone_noise_deducted"]

    async def test_the_platform_adds_it_whatever_the_switch_says(self) -> None:
        for switch in (False, True):
            _registry[0] = _Registry({})
            entry = _SetupEntry(["sensor.pv_power"], [])
            entry.options["pv_noise_deduction"] = switch
            platform = _Platform(entry, {"sensor.pv_power": _state(POWER)})
            await platform.setup()
            names = [type(e).__name__ for batch in platform.added for e in batch]
            assert names.count("EffyNoiseDeductedSensor") == 1
