"""The coordinator shell: slot trigger delay, subscriptions and the published registry."""

from __future__ import annotations
import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any
import pytest
from tests.harness.coordinator_slot import (
    EffyCoordinator,
    _FakeEntry,
    _FakeHass,
    _coord_mod,
    _history_calls,
    _history_raise_next,
    _history_return_value,
    _history_trigger_since,
    _probe_calls,
    _probe_results,
    _trigger_sentinel,
    _trigger_since_args,
    _ts,
)
from tests.harness.coordinator_slot import (
    _SlotCoordinatorBase,
)

_next_slot_trigger_delay = _coord_mod._next_slot_trigger_delay
SLOT_MINUTES = _coord_mod.SLOT_MINUTES
SLOT_TIMER_LAG_SECONDS = _coord_mod.SLOT_TIMER_LAG_SECONDS


# ---------------------------------------------------------------------------
# _next_slot_trigger_delay — fires LAG_SECONDS *after* each boundary (ADR-011)
# ---------------------------------------------------------------------------


class TestNextSlotTriggerDelay:
    def test_delay_at_boundary_itself(self) -> None:
        # Exactly on a boundary -> trigger point (boundary + 5s) is still ahead.
        now = _ts(10, 0, 0)
        assert _next_slot_trigger_delay(now) == pytest.approx(5.0)

    def test_delay_just_before_trigger_point(self) -> None:
        now = _ts(10, 0, 4)
        assert _next_slot_trigger_delay(now) == pytest.approx(1.0)

    def test_delay_exactly_at_trigger_point_skips_to_next_slot(self) -> None:
        # now == boundary + 5s: this slot's own trigger point has arrived/passed
        # -> skip forward to the following slot's trigger, not delay=0.
        now = _ts(10, 0, 5)
        assert _next_slot_trigger_delay(now) == pytest.approx(300.0)

    def test_delay_mid_slot_skips_to_next_slot(self) -> None:
        now = _ts(10, 2, 30)
        assert _next_slot_trigger_delay(now) == pytest.approx(155.0)

    def test_custom_slot_and_lag(self) -> None:
        now = _ts(10, 0, 0)
        assert _next_slot_trigger_delay(now, slot_minutes=1, lag_seconds=2) == pytest.approx(2.0)

    def test_uses_shared_slot_minutes_constant(self) -> None:
        """SLOT_MINUTES must be the same 5-minute grid as the history path
        (sensor_utils.SLOT_MINUTES) -- not a separately invented interval."""
        assert SLOT_MINUTES == 5
        assert SLOT_TIMER_LAG_SECONDS == 5


class TestEffyCoordinatorShell:
    def _coordinator(self) -> EffyCoordinator:
        entry = _FakeEntry(["sensor.pv"], ["sensor.grid_export"])
        return EffyCoordinator(_FakeHass(), entry)

    def test_stores_input_and_output_ids(self) -> None:
        coord = self._coordinator()
        assert coord.roles.input_ids == ["sensor.pv"]
        assert coord.roles.output_ids == ["sensor.grid_export"]

    def test_exposes_the_two_input_roles_and_the_mixed_pool(self) -> None:
        entry = _FakeEntry(["sensor.pv_a", "sensor.pv_b"], ["sensor.out"], ["sensor.bms"])
        coord = EffyCoordinator(_FakeHass(), entry)
        assert coord.pv_input_ids == ["sensor.pv_a", "sensor.pv_b"]
        assert coord.bms_input_ids == ["sensor.bms"]
        assert coord.roles.input_ids == ["sensor.pv_a", "sensor.pv_b", "sensor.bms"]
        coord.pv_input_ids.append("sensor.other")  # a copy: the coordinator is unaffected
        assert coord.pv_input_ids == ["sensor.pv_a", "sensor.pv_b"]

    def test_exposes_one_accessor_per_counter_role(self) -> None:
        entry = _FakeEntry(
            ["sensor.pv"],
            ["sensor.charge", "sensor.export"],
            ["sensor.grid_in", "sensor.discharge"],
        )
        coord = EffyCoordinator(_FakeHass(), entry)
        assert coord.grid_import_id == "sensor.grid_in"
        assert coord.discharge_id == "sensor.discharge"
        assert coord.charge_id == "sensor.charge"
        assert coord.grid_export_id == "sensor.export"
        assert coord.bms_input_ids == ["sensor.grid_in", "sensor.discharge"]
        assert coord.roles.output_ids == ["sensor.charge", "sensor.export"]
        assert coord.roles.input_ids == ["sensor.pv", "sensor.grid_in", "sensor.discharge"]

    def test_exposes_the_eps_sensor_and_it_is_the_last_input_only(self) -> None:
        entry = _FakeEntry(["sensor.pv"], ["sensor.charge"], ["sensor.grid_in"])
        assert EffyCoordinator(_FakeHass(), entry).eps_id is None  # unset: nothing changes
        entry.options["eps_sensor"] = "sensor.eps"
        coord = EffyCoordinator(_FakeHass(), entry)
        assert coord.eps_id == "sensor.eps"
        assert coord.roles.input_ids == ["sensor.pv", "sensor.grid_in", "sensor.eps"]
        assert coord.roles.output_ids == ["sensor.charge"]
        assert coord.bms_input_ids == ["sensor.grid_in"]  # no BMS input: the standby is unaffected
        assert coord.pv_input_ids == ["sensor.pv"]

    def test_exposes_the_additional_sensors_and_they_are_in_no_input_or_output_list(self) -> None:
        """ADR-028: a series each, no role. A copy, so the caller cannot change the options."""
        entry = _FakeEntry(["sensor.pv"], ["sensor.charge"], ["sensor.grid_in"])
        assert EffyCoordinator(_FakeHass(), entry).additional_ids == []  # unset: nothing changes
        entry.options["additional_sensors"] = ["sensor.house_grid", "sensor.house_power"]
        coord = EffyCoordinator(_FakeHass(), entry)
        assert coord.additional_ids == ["sensor.house_grid", "sensor.house_power"]
        coord.additional_ids.append("sensor.x")
        assert coord.additional_ids == ["sensor.house_grid", "sensor.house_power"]
        assert coord.roles.input_ids == ["sensor.pv", "sensor.grid_in"]
        assert coord.roles.output_ids == ["sensor.charge"]

    def test_exposes_the_household_sensors_and_they_are_in_no_input_or_output_list(self) -> None:
        """ADR-029: a series each, no role in any formula. ``household_ids`` is a copy."""
        entry = _FakeEntry(["sensor.pv"], ["sensor.charge"], ["sensor.grid_in"])
        bare = EffyCoordinator(_FakeHass(), entry)
        assert (bare.household_import_id, bare.household_export_id) == (None, None)
        assert bare.household_ids == []  # unset: nothing changes
        entry.options["household_import_sensor"] = "sensor.house_in"
        entry.options["household_export_sensor"] = "sensor.house_out"
        coord = EffyCoordinator(_FakeHass(), entry)
        assert coord.household_import_id == "sensor.house_in"
        assert coord.household_export_id == "sensor.house_out"
        assert coord.household_ids == ["sensor.house_in", "sensor.house_out"]
        coord.household_ids.append("sensor.x")
        assert coord.household_ids == ["sensor.house_in", "sensor.house_out"]
        assert coord.roles.input_ids == ["sensor.pv", "sensor.grid_in"]
        assert coord.roles.output_ids == ["sensor.charge"]
        assert coord.additional_ids == []

    def test_a_household_export_without_an_import_is_no_household_sensor(self) -> None:
        entry = _FakeEntry(["sensor.pv"], ["sensor.charge"], ["sensor.grid_in"])
        entry.options["household_export_sensor"] = "sensor.house_out"
        coord = EffyCoordinator(_FakeHass(), entry)
        assert coord.household_export_id is None and coord.household_ids == []

    def test_an_unset_role_has_no_entity_and_the_standby_sensor_follows_the_bms_inputs(
        self,
    ) -> None:
        pv_only = EffyCoordinator(_FakeHass(), _FakeEntry(["sensor.pv"], ["sensor.export"]))
        assert pv_only.grid_import_id is None and pv_only.discharge_id is None
        assert pv_only.charge_id == "sensor.export" and pv_only.grid_export_id is None
        assert pv_only.standby_enabled is False
        for bms in (["sensor.g"], ["sensor.g", "sensor.d"]):
            with_bms = EffyCoordinator(_FakeHass(), _FakeEntry([], ["sensor.c"], bms))
            assert with_bms.standby_enabled is True
        only_discharge = _FakeEntry([], ["sensor.c"])
        only_discharge.options["discharge_sensor"] = "sensor.d"
        coord = EffyCoordinator(_FakeHass(), only_discharge)
        assert coord.standby_enabled is True and coord.grid_import_id is None
        assert coord.discharge_id == "sensor.d"

    def test_subscribe_registers_and_unsubscribe_removes(self) -> None:
        coord = self._coordinator()
        calls: list[object] = []
        unsub = coord.subscribe("sensor.effy_pv", calls.append)
        assert "sensor.effy_pv" in coord.publication._subscribers
        unsub()
        assert "sensor.effy_pv" not in coord.publication._subscribers

    def test_async_setup_schedules_slot_timer(self) -> None:
        coord = self._coordinator()
        assert coord.trigger._unsub_slot_timer is None
        coord.async_setup()
        assert coord.trigger._unsub_slot_timer is not None

    def test_async_shutdown_cancels_slot_timer(self) -> None:
        coord = self._coordinator()
        coord.async_setup()
        cancelled: list[bool] = []
        coord.trigger._unsub_slot_timer = lambda: cancelled.append(True)
        coord.async_shutdown()
        assert cancelled == [True]
        assert coord.trigger._unsub_slot_timer is None

    def test_shutdown_without_a_setup_does_nothing(self) -> None:
        """Unloading an entry whose setup never ran (or failed) must not raise."""
        coord = self._coordinator()
        coord.async_shutdown()
        assert (
            coord.trigger._unsub_recorder_event is None and coord.trigger._unsub_slot_timer is None
        )
        assert coord.trigger._slot_job_task is None

    def test_a_second_shutdown_releases_nothing_twice(self) -> None:
        coord = self._coordinator()
        coord.async_setup()
        timer_calls: list[bool] = []
        coord.trigger._unsub_slot_timer = lambda: timer_calls.append(True)
        coord.async_shutdown()
        coord.async_shutdown()
        assert timer_calls == [True]
        assert len(coord._hass.bus.unsubscribed) == 1  # the recorder listener, once

    def test_shutdown_releases_whichever_of_the_two_is_still_held(self) -> None:
        for held in ("recorder_event", "slot_timer"):
            coord = self._coordinator()
            released: list[str] = []
            if held == "recorder_event":
                coord.trigger._unsub_recorder_event = lambda: released.append("recorder_event")
            else:
                coord.trigger._unsub_slot_timer = lambda: released.append("slot_timer")
            coord.async_shutdown()
            assert released == [held]

    def test_an_entity_update_subscription_ends_with_its_unsubscribe(self) -> None:
        """After the unsubscribe a recalculation no longer pushes to the entity (it was
        removed); the other subscribers are untouched."""
        coord = self._coordinator()
        gone: list[tuple[Any, Any]] = []
        kept: list[tuple[Any, Any]] = []
        unsub = coord.subscribe_updates("sensor.effy_a", lambda v, u: gone.append((v, u)))
        coord.subscribe_updates("sensor.effy_b", lambda v, u: kept.append((v, u)))
        last = {"sensor.effy_a": (1.0, "W"), "sensor.effy_b": (2.0, "W")}

        coord.notify_updated(["sensor.effy_a", "sensor.effy_b"], last)
        unsub()
        unsub()  # the entity may be removed and the entry unloaded: harmless twice
        coord.notify_updated(["sensor.effy_a", "sensor.effy_b"], last)

        assert gone == [(1.0, "W")]
        assert kept == [(2.0, "W"), (2.0, "W")]

    def test_the_recalculated_from_unsubscribe_is_harmless_twice(self) -> None:
        coord = self._coordinator()
        first: list[datetime] = []
        second: list[datetime] = []
        unsub = coord.subscribe_recalculated_from(first.append)
        coord.subscribe_recalculated_from(second.append)
        unsub()
        unsub()
        coord.set_recalculated_from(_ts(11, 0, 0))
        assert first == [] and second == [_ts(11, 0, 0)]

    def test_force_refresh_does_not_raise(self) -> None:
        """No-op placeholder while disabled — must be safe for sensor.py's
        unconditional call on platform setup."""
        coord = self._coordinator()
        coord.force_refresh()  # must not raise

    def test_subscribe_recalculated_from_and_unsubscribe(self) -> None:
        coord = self._coordinator()
        received: list[datetime] = []
        unsub = coord.subscribe_recalculated_from(received.append)

        coord.set_recalculated_from(_ts(11, 0, 0))
        assert received == [_ts(11, 0, 0)]
        assert coord.recalculated_from == _ts(11, 0, 0)

        unsub()
        coord.set_recalculated_from(_ts(12, 0, 0))
        assert received == [_ts(11, 0, 0)]  # no new callback after unsub
        assert coord.recalculated_from == _ts(12, 0, 0)  # state still updates

    @pytest.mark.asyncio
    async def test_on_slot_timer_reschedules(self) -> None:
        coord = self._coordinator()
        coord.async_setup()
        call_count_before = _coord_mod.async_call_later.call_count
        coord.trigger._on_slot_timer(None)  # the watchdog always reschedules itself
        await asyncio.sleep(0)  # let a scheduled task run
        assert coord.trigger._unsub_slot_timer is not None
        assert _coord_mod.async_call_later.call_count == call_count_before + 1

    @pytest.mark.asyncio
    async def test_slot_job_calls_recalculate_recent_with_current_time(self) -> None:
        """coordinator.py no longer computes slot boundaries itself
        (ADR-012) -- it hands the raw current time to
        async_recalculate_recent, which determines the affected range
        dynamically."""
        _history_calls.clear()
        coord = self._coordinator()
        coord.async_setup()

        before = datetime.now(timezone.utc)
        coord.trigger._on_recorder_statistics(
            None
        )  # the first job waits for the recorder (TASK-0007a)
        await asyncio.sleep(0)  # let the scheduled task actually run
        after = datetime.now(timezone.utc)

        assert len(_history_calls) == 1
        hass_arg, options_arg, now_arg, cache_arg = _history_calls[0]
        assert hass_arg is coord._hass
        assert options_arg is coord._entry.options
        assert before <= now_arg <= after

    @pytest.mark.asyncio
    async def test_slot_job_passes_its_own_energy_reading_cache(self) -> None:
        """The coordinator's volatile last-known-valid-reading cache
        (ADR-015) must be passed through to async_recalculate_recent by
        reference, so history.py's updates to it persist across cycles."""
        _history_calls.clear()
        coord = self._coordinator()
        coord.async_setup()

        coord.trigger._on_recorder_statistics(
            None
        )  # the first job waits for the recorder (TASK-0007a)
        await asyncio.sleep(0)

        assert len(_history_calls) == 1
        _hass_arg, _options_arg, _now_arg, cache_arg = _history_calls[0]
        assert cache_arg is coord.last_valid_energy_readings

    @pytest.mark.asyncio
    async def test_slot_job_reports_earliest_touched_slot(self) -> None:
        """When async_recalculate_recent finds something to write, the
        returned earliest-touched-slot must be pushed to
        set_recalculated_from (ADR-012)."""
        _history_calls.clear()
        earliest = _ts(10, 0, 0)
        _history_return_value[0] = (
            3,
            earliest,
            {"sensor.effy_pv_roof"},
            {"sensor.effy_pv_roof": (42.0, "W")},
        )
        try:
            coord = self._coordinator()
            coord.async_setup()
            received: list[datetime] = []
            coord.subscribe_recalculated_from(received.append)

            coord.trigger._on_recorder_statistics(
                None
            )  # the first job waits for the recorder (TASK-0007a)
            await asyncio.sleep(0)

            assert coord.recalculated_from == earliest
            assert received == [earliest]
        finally:
            _history_return_value[0] = (0, None, set(), {})

    @pytest.mark.asyncio
    async def test_slot_job_pushes_last_value_to_touched_entities_only(self) -> None:
        """After a recalculation, only entities in touched_entity_ids get
        a notify_updated push -- an untouched subscriber is left alone --
        and that push carries the entity's last-written-slot (value, unit)
        rather than a hardcoded "unknown" (ADR-016)."""
        _history_calls.clear()
        _history_return_value[0] = (
            3,
            _ts(10, 0, 0),
            {"sensor.effy_pv_roof"},
            {"sensor.effy_pv_roof": (123.456, "W")},
        )
        try:
            coord = self._coordinator()
            coord.async_setup()
            touched_pushes: list[tuple[float | None, str | None]] = []
            untouched_pushes: list[tuple[float | None, str | None]] = []
            coord.subscribe_updates(
                "sensor.effy_pv_roof", lambda v, u: touched_pushes.append((v, u))
            )
            coord.subscribe_updates(
                "sensor.effy_pv_roof_power", lambda v, u: untouched_pushes.append((v, u))
            )

            coord.trigger._on_recorder_statistics(
                None
            )  # the first job waits for the recorder (TASK-0007a)
            await asyncio.sleep(0)

            assert touched_pushes == [(123.456, "W")]
            assert untouched_pushes == []
        finally:
            _history_return_value[0] = (0, None, set(), {})

    @pytest.mark.asyncio
    async def test_notify_updated_falls_back_to_none_for_missing_last_value(self) -> None:
        """A touched entity_id absent from last_values (shouldn't normally
        happen -- both come from the same recalculation call) gets a
        defensive (None, None) push rather than a KeyError (ADR-016)."""
        _history_calls.clear()
        _history_return_value[0] = (1, _ts(10, 0, 0), {"sensor.effy_pv_roof"}, {})
        try:
            coord = self._coordinator()
            coord.async_setup()
            pushes: list[tuple[float | None, str | None]] = []
            coord.subscribe_updates("sensor.effy_pv_roof", lambda v, u: pushes.append((v, u)))

            coord.trigger._on_recorder_statistics(
                None
            )  # the first job waits for the recorder (TASK-0007a)
            await asyncio.sleep(0)

            assert pushes == [(None, None)]
        finally:
            _history_return_value[0] = (0, None, set(), {})

    @pytest.mark.asyncio
    async def test_slot_job_does_not_touch_recalculated_from_when_nothing_written(
        self,
    ) -> None:
        """If async_recalculate_recent returns None (nothing to write this
        cycle), recalculated_from must stay whatever it was -- not get
        reset to None."""
        _history_calls.clear()
        _history_return_value[0] = (0, None, set(), {})
        coord = self._coordinator()
        coord.recalculated_from = _ts(9, 0, 0)  # pre-existing value
        coord.async_setup()

        coord.trigger._on_recorder_statistics(
            None
        )  # the first job waits for the recorder (TASK-0007a)
        await asyncio.sleep(0)

        assert coord.recalculated_from == _ts(9, 0, 0)  # unchanged

    @pytest.mark.asyncio
    async def test_trigger_since_follows_the_last_completed_cycle(self) -> None:
        """ADR-014 Amendment 2026-10-06: the coordinator remembers the end
        time of the last *completed* cycle and asks history.py for the
        matching trigger_since; the first cycle of a session has none."""
        _history_calls.clear()
        _history_trigger_since.clear()
        _trigger_since_args.clear()
        _history_raise_next[0] = False
        coord = self._coordinator()
        assert coord._last_recent_run is None

        await coord._async_recalculate_recent_and_report()
        await coord._async_recalculate_recent_and_report()

        (_, now1), (previous2, now2) = _trigger_since_args[0], _trigger_since_args[1]
        assert _trigger_since_args[0][0] is None  # first cycle: nothing known
        assert previous2 == now1  # second cycle: the first one's end time
        assert coord._last_recent_run == now2
        assert _history_trigger_since == [_trigger_sentinel(), _trigger_sentinel()]

    @pytest.mark.asyncio
    async def test_failed_cycle_does_not_advance_the_marker(self) -> None:
        """A cycle that raised never applied anything, so the next one must
        still reach back over it."""
        _history_calls.clear()
        _trigger_since_args.clear()
        _history_raise_next[0] = False
        coord = self._coordinator()

        await coord._async_recalculate_recent_and_report()
        good = coord._last_recent_run
        assert good is not None

        _history_raise_next[0] = True
        with pytest.raises(RuntimeError):
            await coord._async_recalculate_recent_and_report()
        assert coord._last_recent_run == good  # unchanged by the failed cycle

        await coord._async_recalculate_recent_and_report()
        assert _trigger_since_args[2][0] == good  # still reaches back over the failure

    @pytest.mark.asyncio
    async def test_marker_never_moves_backwards_when_cycles_overlap(self) -> None:
        coord = self._coordinator()
        later = _ts(23, 59) + timedelta(days=365 * 100)  # far in the future
        coord._last_recent_run = later  # as if a newer cycle had already finished
        await coord._async_recalculate_recent_and_report()  # an older one finishes now
        assert coord._last_recent_run == later

    def test_marker_is_in_memory_only(self) -> None:
        """A new coordinator (= a Home Assistant start) knows nothing."""
        assert self._coordinator()._last_recent_run is None


# ---------------------------------------------------------------------------
# Recorder-synchronized slot trigger (TASK-0006, as Shady's TASK-0041)
# ---------------------------------------------------------------------------

_EVENT = "recorder_5min_statistics_generated"


class TestRecorderEventSubscription(_SlotCoordinatorBase):
    def test_setup_subscribes_to_the_recorder_event(self) -> None:
        coord = self._coordinator()
        coord.async_setup()
        bus = coord._hass.bus
        assert [e for e, _ in bus.listeners] == [_EVENT]
        assert bus.listeners[0][1] == coord.trigger._on_recorder_statistics

    def test_shutdown_unsubscribes_and_cancels_the_in_flight_job(self) -> None:
        async def run() -> None:
            coord = self._coordinator()
            _probe_results[:] = [False]  # the job keeps probing
            coord.trigger.probe_interval = timedelta(seconds=30)
            coord.async_setup()
            coord.trigger._on_recorder_statistics(None)
            await asyncio.sleep(0)
            task = coord.trigger._slot_job_task
            assert task is not None and not task.done()
            coord.async_shutdown()
            await asyncio.gather(task, return_exceptions=True)
            assert task.cancelled()
            assert coord._hass.bus.unsubscribed == coord._hass.bus.listeners
            assert _history_calls == []  # a shut-down job never runs its body

        asyncio.run(run())

    def test_handler_is_a_plain_callback_that_only_schedules(self) -> None:
        async def run() -> None:
            coord = self._coordinator()
            coord.async_setup()
            result = coord.trigger._on_recorder_statistics(None)
            assert result is None  # not a coroutine
            assert not asyncio.iscoroutinefunction(coord.trigger._on_recorder_statistics)
            assert _history_calls == [] and _probe_calls == []  # nothing ran inline
            await self._drain(coord)
            assert len(_history_calls) == 1

        asyncio.run(run())


class TestPublishedRegistry:
    """TASK-0009, ADR-021 §5: Effy sensors register a descriptor of themselves."""

    def _coordinator(self) -> EffyCoordinator:
        return EffyCoordinator(_FakeHass(), _FakeEntry(["sensor.pv"], ["sensor.out"]))

    @staticmethod
    def _descriptor(entity_id: str) -> dict[str, Any]:
        return {"entity_id": entity_id, "series": "effective"}

    def test_a_registered_descriptor_is_listed_and_unregistering_removes_it(self) -> None:
        coord = self._coordinator()
        assert coord.published_descriptors() == []
        unregister = coord.register_published(self._descriptor("sensor.effy_a"))
        assert coord.published_descriptors() == [self._descriptor("sensor.effy_a")]
        unregister()
        assert coord.published_descriptors() == []

    def test_unregistering_twice_is_harmless(self) -> None:
        coord = self._coordinator()
        unregister = coord.register_published(self._descriptor("sensor.effy_a"))
        unregister()
        unregister()
        assert coord.published_descriptors() == []

    def test_a_stale_unregister_does_not_remove_a_re_registered_entity(self) -> None:
        coord = self._coordinator()
        stale = coord.register_published(self._descriptor("sensor.effy_a"))
        coord.register_published(self._descriptor("sensor.effy_a"))  # removed and added again
        stale()
        assert coord.published_descriptors() == [self._descriptor("sensor.effy_a")]

    def test_descriptors_are_copies(self) -> None:
        coord = self._coordinator()
        source = self._descriptor("sensor.effy_a")
        coord.register_published(source)
        source["series"] = "changed"  # the registered copy is unaffected
        listed = coord.published_descriptors()
        listed[0]["series"] = "changed too"
        assert coord.published_descriptors() == [self._descriptor("sensor.effy_a")]
