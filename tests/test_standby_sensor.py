"""TASK-0005 Stage 2 — the standby power sensor entity (ADR-018 §5, D4).

``sensor.py`` is loaded for real under a private package name with Home
Assistant stubbed only while it loads (like ``test_history_recent_equivalence``),
so this file neither clobbers nor leaks into the other modules' stubs. The
coordinator is a small fake that uses the real restore function of
``calculation.py``.
"""

from __future__ import annotations
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import pytest
from tests.harness.standby_sensor import (
    _Entry,
    _Registry,
    _calc,
    _registry,
    _sensor,
)

_BASE = Path(__file__).resolve().parent.parent / "custom_components" / "effy"
UTC = timezone.utc


class _FakeCoordinator:
    def __init__(self, enabled: bool = True) -> None:
        self.standby_enabled = enabled
        self.restore_calls: list[Any] = []
        self.subscribers: list[Callable[[Any], None]] = []
        self.unsubscribed = 0
        self.published: list[dict[str, Any]] = []
        self.unpublished = 0

    def register_published(self, descriptor: dict[str, Any]) -> Callable[[], None]:
        self.published.append(dict(descriptor))

        def unregister() -> None:
            self.unpublished += 1

        return unregister

    def restore_standby(self, data: Any) -> Any:
        self.restore_calls.append(data)
        restored = _calc.drain_state_from_restore(data) if data else None
        return restored if restored is not None else _calc.DrainState()

    def subscribe_standby(self, cb: Callable[[Any], None]) -> Callable[[], None]:
        self.subscribers.append(cb)

        def unsubscribe() -> None:
            self.unsubscribed += 1

        return unsubscribe


def _entity(coordinator: _FakeCoordinator | None = None) -> Any:
    return _sensor.EffyStandbyPowerSensor(object(), _Entry(), coordinator or _FakeCoordinator())


def _state(estimate: float | None, count: int = 3) -> Any:
    return _calc.DrainState(
        resolution={"sensor.bms": 10.0},
        estimate=estimate,
        count=count,
        last_value=12.34567,
        last_end=datetime(2026, 1, 11, 3, 0, tzinfo=UTC),
        last_source="sensor.bms",
        last_slot=datetime(2026, 1, 11, 5, 0, tzinfo=UTC),
        first_slot=datetime(2026, 1, 9, 5, 0, tzinfo=UTC),
    )


class TestEntityShape:
    def test_it_is_a_recorded_power_measurement_in_watts_with_a_stable_id(self) -> None:
        entity = _entity()
        assert entity.entity_id == "sensor.effy_standby_power"
        assert entity.unique_id == "entry1_standby_power"
        assert entity._attr_device_class == "power"
        assert entity._attr_state_class == "measurement"
        assert entity._attr_native_unit_of_measurement == "W"
        assert entity.device_info["identifiers"] == {("effy", "entry1")}

    def test_it_is_unavailable_not_unknown_until_the_first_interval_counted(self) -> None:
        entity = _entity()
        assert entity.available is False and entity.native_value is None
        entity._drain = _calc.DrainState()  # restored from nothing
        assert entity.available is False and entity.native_value is None
        assert entity.extra_state_attributes is None

    def test_the_state_is_rounded_to_a_tenth_and_the_attributes_show_provenance(self) -> None:
        entity = _entity()
        entity._drain = _state(12.3456)
        assert entity.available is True
        assert entity.native_value == 12.3
        assert entity.extra_state_attributes == {
            "last_counted_value": 12.346,
            "last_drain_interval_end": "2026-01-11T03:00:00+00:00",
            "drain_source": "sensor.bms",
            "counted_intervals": 3,
            "first_processed_slot": "2026-01-09T05:00:00+00:00",
            "last_processed_slot": "2026-01-11T05:00:00+00:00",
        }

    def test_the_exact_estimate_is_what_survives_a_restart(self) -> None:
        entity = _entity()
        before = entity.extra_restore_state_data
        assert before is None
        entity._drain = _state(12.3456)
        stored = entity.extra_restore_state_data.as_dict()
        assert stored["estimate"] == 12.3456  # not the rounded 12.3
        assert stored["count"] == 3 and stored["resolution"] == {"sensor.bms": 10.0}

    def test_a_machine_that_has_not_begun_shows_no_first_slot(self) -> None:
        from dataclasses import replace

        entity = _entity()
        entity._drain = replace(_state(12.3456), first_slot=None)
        attributes = entity.extra_state_attributes
        assert attributes is not None and attributes["first_processed_slot"] is None


class TestLifecycle:
    @pytest.mark.asyncio
    async def test_added_without_restored_data_starts_the_coordinator_empty(self) -> None:
        coordinator = _FakeCoordinator()
        entity = _entity(coordinator)
        await entity.async_added_to_hass()
        assert coordinator.restore_calls == [None]
        assert entity.available is False
        assert len(coordinator.subscribers) == 1

    @pytest.mark.asyncio
    async def test_added_with_restored_data_shows_the_estimate_at_once(self) -> None:
        coordinator = _FakeCoordinator()
        entity = _entity(coordinator)
        entity.restored = {
            "estimate": 12.34,
            "count": 5,
            "last_slot": "2026-01-11T05:00:00+00:00",
            "resolution": {"sensor.bms": 10.0},
        }
        await entity.async_added_to_hass()
        assert coordinator.restore_calls == [entity.restored]
        assert entity.available is True and entity.native_value == 12.3
        assert entity.extra_state_attributes["last_processed_slot"] == "2026-01-11T05:00:00+00:00"
        # a second restart before any job keeps the aggregates
        assert entity.extra_restore_state_data.as_dict()["estimate"] == 12.34

    @pytest.mark.asyncio
    async def test_a_new_state_from_the_coordinator_is_published(self) -> None:
        coordinator = _FakeCoordinator()
        entity = _entity(coordinator)
        await entity.async_added_to_hass()
        coordinator.subscribers[0](_state(12.0))
        assert entity.writes == 1
        assert entity.available is True and entity.native_value == 12.0

    @pytest.mark.asyncio
    async def test_removing_the_entity_unsubscribes_once(self) -> None:
        coordinator = _FakeCoordinator()
        entity = _entity(coordinator)
        await entity.async_added_to_hass()
        await entity.async_will_remove_from_hass()
        await entity.async_will_remove_from_hass()
        assert coordinator.unsubscribed == 1


class TestExistsOnlyWithABmsInput:
    def test_with_a_bms_input_the_sensor_is_created(self) -> None:
        _registry[0] = _Registry({})
        entities = _sensor._standby_entities(object(), _Entry(), _FakeCoordinator(True))
        assert [type(e).__name__ for e in entities] == ["EffyStandbyPowerSensor"]
        assert _registry[0].removed == []

    def test_without_one_no_sensor_is_created_and_a_stale_registration_is_removed(self) -> None:
        _registry[0] = _Registry(
            {("sensor", "effy", "entry1_standby_power"): "sensor.effy_standby_power"}
        )
        assert _sensor._standby_entities(object(), _Entry(), _FakeCoordinator(False)) == []
        assert _registry[0].removed == ["sensor.effy_standby_power"]

    def test_without_one_and_nothing_registered_nothing_happens(self) -> None:
        _registry[0] = _Registry({})
        assert _sensor._standby_entities(object(), _Entry(), _FakeCoordinator(False)) == []
        assert _registry[0].removed == []
