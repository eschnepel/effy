"""The standby and efficiency machines in the slot job and after a history rebuild."""

from __future__ import annotations
import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any
import pytest
from tests.harness.coordinator_slot import (
    EffyCoordinator,
    _FakeEntry,
    _FakeHass,
    _calc_mod,
    _efficiency_calls,
    _efficiency_raise_next,
    _history_calls,
    _history_full_return_value,
    _history_return_value,
    _job_hook,
    _lock_probe,
    _rebuild_battery_calls,
    _rebuild_calls,
    _rebuild_raise_next,
    _rebuild_standby_calls,
    _rebuild_standby_empty_next,
    _rebuild_standby_raise_next,
    _rebuild_standby_references,
    _reset_slot_job_fakes,
    _standby_calls,
    _standby_estimates_seen,
    _standby_raise_next,
    _ts,
)
from tests.harness.coordinator_slot import (
    _BatteryBase,
    _SlotCoordinatorBase,
)


# ---------------------------------------------------------------------------
# The standby power machine in the slot job (TASK-0005 Stage 2, ADR-018)
# ---------------------------------------------------------------------------


class TestStandbyInTheSlotJob(_SlotCoordinatorBase):
    def _bms_coordinator(self, *, restored: bool = True) -> EffyCoordinator:
        _reset_slot_job_fakes()
        coord = EffyCoordinator(
            _FakeHass(),
            _FakeEntry(["sensor.pv"], ["sensor.grid_export"], ["sensor.bms_discharge"]),
        )
        coord.trigger.probe_interval = timedelta(milliseconds=1)
        if restored:
            coord.restore_standby(None)
        _lock_probe[0] = lambda: coord._recorder_job_lock().locked()
        return coord

    async def _job(self, coord: EffyCoordinator, at: datetime) -> None:
        coord.clock = lambda: at
        coord.trigger._on_recorder_statistics(None)
        await self._drain(coord)

    def test_the_standby_exists_only_with_a_bms_input(self) -> None:
        assert self._bms_coordinator().standby_enabled
        assert not self._coordinator().standby_enabled

    @pytest.mark.asyncio
    async def test_without_a_bms_input_nothing_is_fed(self) -> None:
        coord = self._coordinator()
        coord.restore_standby(None)
        await self._job(coord, _ts(12, 0, 10))
        assert _standby_calls == []

    @pytest.mark.asyncio
    async def test_nothing_is_fed_before_the_sensor_restored(self) -> None:
        coord = self._bms_coordinator(restored=False)
        assert coord.standby_state is None
        await self._job(coord, _ts(12, 0, 10))
        assert len(_history_calls) == 1  # the job itself ran
        assert _standby_calls == []

    @pytest.mark.asyncio
    async def test_the_job_feeds_the_machine_under_the_lock_after_the_recalculation(self) -> None:
        coord = self._bms_coordinator()
        order: list[str] = []

        async def hook(which: str) -> None:
            order.append(which)

        _job_hook[0] = hook
        _history_return_value[0] = (
            1,
            _ts(11, 55),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "W")},
        )
        await self._job(coord, _ts(12, 0, 10))  # slot 11:55 done: the hourly rewrite runs too
        assert order == ["recent", "hourly", "standby"]
        options, state, now, lock_held = _standby_calls[0]
        assert options == coord._entry.options and now == _ts(12, 0, 10) and lock_held
        assert state.estimate is None
        assert coord.standby_state is not None and coord.standby_state.estimate == 12.0

    @pytest.mark.asyncio
    async def test_the_next_job_continues_from_the_state_of_the_last(self) -> None:
        coord = self._bms_coordinator()
        await self._job(coord, _ts(12, 0, 10))
        await self._job(coord, _ts(12, 5, 10))
        assert [call[1].count for call in _standby_calls] == [0, 1]

    @pytest.mark.asyncio
    async def test_subscribers_get_the_state_and_can_unsubscribe(self) -> None:
        coord = self._bms_coordinator()
        seen: list[Any] = []
        unsubscribe = coord.subscribe_standby(seen.append)
        await self._job(coord, _ts(12, 0, 10))
        assert [state.estimate for state in seen] == [12.0]
        unsubscribe()
        unsubscribe()  # idempotent
        await self._job(coord, _ts(12, 5, 10))
        assert len(seen) == 1

    @pytest.mark.asyncio
    async def test_a_cancelled_feed_is_not_a_failure_and_leaves_the_state(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Shutdown cancels the in-flight job; that must reach the task as a
        cancellation, not be logged as "updating the standby power estimate failed"
        and not move the state (TASK-0028)."""
        coord = self._bms_coordinator()
        seen: list[Any] = []
        coord.subscribe_standby(seen.append)

        async def cancel_in_the_feed(which: str) -> None:
            if which == "standby":
                raise asyncio.CancelledError

        _job_hook[0] = cancel_in_the_feed
        with caplog.at_level(logging.ERROR):
            await self._job(coord, _ts(12, 0, 10))

        task = coord.trigger._slot_job_task
        assert task is not None and task.cancelled()
        assert seen == []
        assert coord.standby_state is not None and coord.standby_state.count == 0
        assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []

    @pytest.mark.asyncio
    async def test_a_failing_feed_is_logged_and_neither_fails_the_job_nor_moves_the_state(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coord = self._bms_coordinator()
        seen: list[Any] = []
        coord.subscribe_standby(seen.append)
        _standby_raise_next[0] = True
        with caplog.at_level(logging.ERROR):
            await self._job(coord, _ts(12, 0, 10))
        task = coord.trigger._slot_job_task
        assert task is not None and task.done() and task.exception() is None
        assert seen == [] and coord.standby_state is not None and coord.standby_state.count == 0
        assert any("standby" in r.getMessage().lower() for r in caplog.records)
        assert coord._last_recent_run is not None  # the recalculation itself completed
        await self._job(coord, _ts(12, 5, 10))  # retried with the same state
        assert [call[1].count for call in _standby_calls] == [0, 0]
        assert coord.standby_state.count == 1

    def test_restoring_gives_the_replay_its_starting_state(self) -> None:
        coord = self._bms_coordinator(restored=False)
        data = {
            "estimate": 12.5,
            "count": 7,
            "last_slot": "2024-01-01T11:55:00+00:00",
            "resolution": {"sensor.bms_discharge": 10.0},
        }
        state = coord.restore_standby(data)
        assert state.estimate == 12.5 and state.count == 7
        assert state.suppress_until == _ts(11, 55)
        assert coord.standby_state is state
        # unusable data starts empty: the first feed replays the last 24 hours
        fresh = coord.restore_standby({"estimate": "x"})
        assert fresh.estimate is None and fresh.count == 0 and fresh.suppress_until is None

    def test_setup_and_restore_never_touch_the_recorder(self) -> None:
        coord = self._bms_coordinator(restored=False)
        coord.async_setup()
        coord.restore_standby(None)
        assert _standby_calls == [] and _history_calls == []
        coord.async_shutdown()

    @pytest.mark.asyncio
    async def test_the_existing_recalculation_is_identical_with_and_without_the_machine(
        self,
    ) -> None:
        results: list[tuple[list[Any], list[Any]]] = []
        for bms in (False, True):
            _reset_slot_job_fakes()
            ids = ["sensor.bms_discharge"] if bms else None
            coord = EffyCoordinator(_FakeHass(), _FakeEntry(["sensor.pv"], ["sensor.out"], ids))
            coord.trigger.probe_interval = timedelta(milliseconds=1)
            coord.restore_standby(None)
            notified: list[Any] = []

            def record(entity_ids: Any, values: Any = None, sink: list[Any] = notified) -> None:
                sink.append((set(entity_ids), dict(values or {})))

            coord.publication.notify_updated = record  # type: ignore[method-assign,assignment]
            _history_return_value[0] = (
                1,
                _ts(11, 55),
                {"sensor.effy_x"},
                {"sensor.effy_x": (1.0, "W")},
            )
            await self._job(coord, _ts(12, 0, 10))
            calls = [(c[2], c[3] is coord.last_valid_energy_readings) for c in _history_calls]
            results.append((calls, notified))
        assert results[0] == results[1]
        assert results[0][0] and results[0][1]


class TestEfficiencyInTheSlotJob(_SlotCoordinatorBase):
    """TASK-0020 (ADR-023): the efficiency machine is fed like the standby machine."""

    def _eff_coordinator(
        self, *, restored: bool = True, discharge_pair: bool = False
    ) -> EffyCoordinator:
        _reset_slot_job_fakes()
        entry = _FakeEntry(["sensor.pv"], ["sensor.charge"], ["sensor.grid_in"])
        if discharge_pair:
            entry = _FakeEntry(["sensor.pv"], [], [])
            entry.options["discharge_sensor"] = "sensor.discharge"
            entry.options["grid_export_sensor"] = "sensor.grid_out"
        coord = EffyCoordinator(_FakeHass(), entry)
        coord.trigger.probe_interval = timedelta(milliseconds=1)
        coord.restore_standby(None)  # a grid import counter is a BMS input: it has a standby sensor
        if restored:
            coord.restore_efficiency(None)
        _lock_probe[0] = lambda: coord._recorder_job_lock().locked()
        return coord

    async def _job(self, coord: EffyCoordinator, at: datetime) -> None:
        coord.clock = lambda: at
        coord.trigger._on_recorder_statistics(None)
        await self._drain(coord)

    def test_the_machine_needs_a_complete_pair(self) -> None:
        assert self._eff_coordinator().efficiency_enabled  # grid import + charge
        assert self._eff_coordinator(discharge_pair=True).efficiency_enabled
        assert not self._coordinator().efficiency_enabled  # no counter at all
        alone = self._eff_coordinator()
        alone.roles.charge_id = None  # grid import without charge
        assert not alone.efficiency_enabled
        mixed = self._eff_coordinator()
        mixed.roles.charge_id, mixed.roles.grid_export_id = None, "sensor.grid_out"
        assert not mixed.efficiency_enabled  # grid import with grid export is no pair

    @pytest.mark.asyncio
    async def test_without_a_pair_nothing_is_fed_and_nothing_costs_anything(self) -> None:
        coord = self._coordinator()
        coord.restore_efficiency(None)
        await self._job(coord, _ts(12, 0, 10))
        assert _efficiency_calls == []
        assert len(_history_calls) == 1  # the job itself ran

    @pytest.mark.asyncio
    async def test_nothing_is_fed_before_a_sensor_restored(self) -> None:
        coord = self._eff_coordinator(restored=False)
        assert coord.efficiency_state is None
        await self._job(coord, _ts(12, 0, 10))
        assert len(_history_calls) == 1
        assert _efficiency_calls == []

    @pytest.mark.asyncio
    async def test_the_job_feeds_the_machine_under_the_lock_after_standby(self) -> None:
        coord = self._eff_coordinator()
        order: list[str] = []

        async def hook(which: str) -> None:
            order.append(which)

        _job_hook[0] = hook
        await self._job(coord, _ts(12, 0, 10))
        assert order == ["recent", "standby", "efficiency"]
        options, state, now, lock_held = _efficiency_calls[0]
        assert options == coord._entry.options and now == _ts(12, 0, 10) and lock_held
        assert state.last_slot is None
        assert coord.efficiency_state is not None
        assert coord.efficiency_state.last_slot == _ts(12, 0, 10)

    @pytest.mark.asyncio
    async def test_the_efficiency_update_is_given_the_standby_estimate_just_updated(self) -> None:
        coord = self._eff_coordinator()
        await self._job(coord, _ts(12, 0, 10))
        assert _standby_estimates_seen == [("update_efficiency", 12.0)]

    @pytest.mark.asyncio
    async def test_the_next_job_continues_from_the_state_of_the_last(self) -> None:
        coord = self._eff_coordinator()
        await self._job(coord, _ts(12, 0, 10))
        await self._job(coord, _ts(12, 5, 10))
        assert [call[1].charge.counted_runs for call in _efficiency_calls] == [0, 1]

    @pytest.mark.asyncio
    async def test_subscribers_get_the_state_and_can_unsubscribe(self) -> None:
        coord = self._eff_coordinator()
        seen: list[Any] = []
        unsubscribe = coord.subscribe_efficiency(seen.append)
        await self._job(coord, _ts(12, 0, 10))
        assert [state.charge.counted_runs for state in seen] == [1]
        unsubscribe()
        unsubscribe()  # idempotent
        await self._job(coord, _ts(12, 5, 10))
        assert len(seen) == 1

    @pytest.mark.asyncio
    async def test_a_cancelled_feed_is_not_a_failure_and_leaves_the_state(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coord = self._eff_coordinator()
        seen: list[Any] = []
        coord.subscribe_efficiency(seen.append)

        async def cancel_in_the_feed(which: str) -> None:
            if which == "efficiency":
                raise asyncio.CancelledError

        _job_hook[0] = cancel_in_the_feed
        with caplog.at_level(logging.ERROR):
            await self._job(coord, _ts(12, 0, 10))
        task = coord.trigger._slot_job_task
        assert task is not None and task.cancelled()
        assert seen == []
        assert coord.efficiency_state is not None and coord.efficiency_state.last_slot is None
        assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []

    @pytest.mark.asyncio
    async def test_a_failing_feed_is_logged_and_neither_fails_the_job_nor_moves_the_state(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coord = self._eff_coordinator()
        seen: list[Any] = []
        coord.subscribe_efficiency(seen.append)
        _efficiency_raise_next[0] = True
        with caplog.at_level(logging.ERROR):
            await self._job(coord, _ts(12, 0, 10))
        task = coord.trigger._slot_job_task
        assert task is not None and task.done() and task.exception() is None
        assert seen == [] and coord.efficiency_state is not None
        assert coord.efficiency_state.last_slot is None
        assert any("efficiency" in r.getMessage().lower() for r in caplog.records)
        assert coord._last_recent_run is not None  # the recalculation itself completed
        await self._job(coord, _ts(12, 5, 10))  # retried with the same state
        assert [call[1].last_slot for call in _efficiency_calls] == [None, None]
        assert coord.efficiency_state.last_slot == _ts(12, 5, 10)

    @pytest.mark.asyncio
    async def test_a_failing_efficiency_feed_does_not_skip_the_closing_step(self) -> None:
        coord = self._eff_coordinator()
        closed: list[datetime] = []
        coord.subscribe_recalculated_from(closed.append)
        _history_return_value[0] = (
            1,
            _ts(11, 55),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "W")},
        )
        _efficiency_raise_next[0] = True
        await self._job(coord, _ts(12, 0, 10))
        assert closed == [_ts(11, 55)]

    def test_restoring_gives_the_catch_up_its_starting_state(self) -> None:
        coord = self._eff_coordinator(restored=False)
        calc = _calc_mod
        state = calc.RunState(last_slot=_ts(11, 0))
        restored = coord.restore_efficiency(calc.run_restore_data(state))
        assert restored == state and coord.efficiency_state is restored
        # unusable data starts empty: the first feed catches up the last 3 days
        other = self._eff_coordinator(restored=False)
        assert other.restore_efficiency({"charging": "x"}) == calc.RunState()

    def test_two_sensors_restoring_the_same_machine_keep_the_later_dump(self) -> None:
        coord = self._eff_coordinator(restored=False)
        calc = _calc_mod
        early = calc.RunState(last_slot=_ts(10, 0))
        late = calc.RunState(last_slot=_ts(11, 0))
        for first, second in ((early, late), (late, early)):
            fresh = self._eff_coordinator(restored=False)
            fresh.restore_efficiency(calc.run_restore_data(first))
            fresh.restore_efficiency(calc.run_restore_data(second))
            assert fresh.efficiency_state == late
        # a sensor with nothing to restore does not throw away what another restored
        coord.restore_efficiency(calc.run_restore_data(late))
        coord.restore_efficiency(None)
        assert coord.efficiency_state == late

    def test_setup_and_restore_never_touch_the_recorder(self) -> None:
        coord = self._eff_coordinator(restored=False)
        coord.async_setup()
        coord.restore_efficiency(None)
        assert _efficiency_calls == [] and _history_calls == []
        coord.async_shutdown()

    @pytest.mark.asyncio
    async def test_the_standby_and_the_recalculation_are_identical_with_and_without_the_machine(
        self,
    ) -> None:
        results: list[Any] = []
        for with_machine in (False, True):
            _reset_slot_job_fakes()
            bms = ["sensor.grid_in"]
            coord = EffyCoordinator(_FakeHass(), _FakeEntry(["sensor.pv"], ["sensor.charge"], bms))
            coord.trigger.probe_interval = timedelta(milliseconds=1)
            coord.restore_standby(None)
            if with_machine:
                coord.restore_efficiency(None)
            notified: list[Any] = []

            def record(entity_ids: Any, values: Any = None, sink: list[Any] = notified) -> None:
                sink.append((set(entity_ids), dict(values or {})))

            coord.publication.notify_updated = record  # type: ignore[method-assign,assignment]
            _history_return_value[0] = (
                1,
                _ts(11, 55),
                {"sensor.effy_x"},
                {"sensor.effy_x": (1.0, "W")},
            )
            await self._job(coord, _ts(12, 0, 10))
            await self._job(coord, _ts(12, 5, 10))
            calls = [(c[2], c[3] is coord.last_valid_energy_readings) for c in _history_calls]
            standby = [(c[2], c[1].count) for c in _standby_calls]
            results.append((calls, notified, standby, coord.standby_state))
        assert results[0] == results[1]
        assert results[0][0] and results[0][1] and results[0][2]


class TestEfficiencyRebuildAfterHistory(_SlotCoordinatorBase):
    """TASK-0022 (ADR-023 decision 9): a history recalculation resets the efficiency
    machine and replays it; the hook sits at the caller, in the coordinator."""

    def _coordinator_with_pair(self, *, restored: bool = True) -> EffyCoordinator:
        _reset_slot_job_fakes()
        coord = EffyCoordinator(
            _FakeHass(), _FakeEntry(["sensor.pv"], ["sensor.charge"], ["sensor.grid_in"])
        )
        coord.trigger.probe_interval = timedelta(milliseconds=1)
        if restored:
            coord.restore_efficiency(None)
        _lock_probe[0] = lambda: coord._recorder_job_lock().locked()
        return coord

    def _order(self, coord: EffyCoordinator) -> list[str]:
        order: list[str] = []

        async def hook(which: str) -> None:
            order.append(which)

        _job_hook[0] = hook
        coord.subscribe_updates("sensor.effy_x", lambda _value, _unit: order.append("notify"))
        coord.subscribe_recalculated_from(lambda _ts: order.append("closing"))
        coord.subscribe_efficiency(lambda _state: order.append("subscriber"))
        return order

    @staticmethod
    def _full_result() -> None:
        _history_full_return_value[0] = (
            3,
            _ts(9, 0),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "W")},
        )

    @pytest.mark.asyncio
    async def test_the_rebuild_comes_after_notify_under_the_lock_and_before_the_closing_step(
        self,
    ) -> None:
        coord = self._coordinator_with_pair()
        order = self._order(coord)
        self._full_result()
        written = await coord.async_recalculate_history_and_report()
        assert written == 3
        assert order == ["history", "notify", "rebuild", "subscriber", "closing"]
        options, now, lock_held = _rebuild_calls[0]
        assert options == coord._entry.options and lock_held
        assert now.tzinfo is not None

    @pytest.mark.asyncio
    async def test_the_old_state_is_replaced_and_the_sensors_are_told(self) -> None:
        coord = self._coordinator_with_pair()
        seen: list[Any] = []
        coord.subscribe_efficiency(seen.append)
        old = coord.efficiency_state
        self._full_result()
        await coord.async_recalculate_history_and_report()
        assert coord.efficiency_state is not old
        assert coord.efficiency_state is not None
        assert coord.efficiency_state.charge.counted_runs == 99  # what the rebuild returned
        assert seen == [coord.efficiency_state]

    @pytest.mark.asyncio
    async def test_without_a_pair_or_before_a_restore_nothing_is_rebuilt(self) -> None:
        plain = self._coordinator()
        plain.restore_efficiency(None)
        assert not plain.efficiency_enabled  # restored, but no complete pair
        self._full_result()
        await plain.async_recalculate_history_and_report()
        assert _rebuild_calls == []  # checked here: building the next one resets the fakes
        unrestored = self._coordinator_with_pair(restored=False)
        self._full_result()
        await unrestored.async_recalculate_history_and_report()
        assert _rebuild_calls == [] and unrestored.efficiency_state is None

    @pytest.mark.asyncio
    async def test_a_failing_rebuild_is_logged_keeps_the_old_state_and_the_history_succeeds(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coord = self._coordinator_with_pair()
        order = self._order(coord)
        old = coord.efficiency_state
        self._full_result()
        _rebuild_raise_next[0] = True
        with caplog.at_level(logging.ERROR):
            written = await coord.async_recalculate_history_and_report()
        assert written == 3  # the recalculation itself succeeded
        assert coord.efficiency_state is old
        assert any("rebuilding" in r.getMessage() for r in caplog.records)
        assert "subscriber" not in order and order[-1] == "closing"

    @pytest.mark.asyncio
    async def test_a_cancelled_rebuild_propagates_and_is_no_failure(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coord = self._coordinator_with_pair()

        async def cancel(which: str) -> None:
            if which == "rebuild":
                raise asyncio.CancelledError

        _job_hook[0] = cancel
        self._full_result()
        with caplog.at_level(logging.ERROR), pytest.raises(asyncio.CancelledError):
            await coord.async_recalculate_history_and_report()
        assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []

    @pytest.mark.asyncio
    async def test_the_history_recalculation_without_an_efficiency_machine_is_as_before(
        self,
    ) -> None:
        coord = self._coordinator()
        order = self._order(coord)
        self._full_result()
        assert await coord.async_recalculate_history_and_report() == 3
        assert order == ["history", "notify", "closing"]


class TestStandbyRebuildAfterHistory(_BatteryBase):
    """The standby machine is reset and replayed by the history button (ADR-018 Amendment)."""

    @staticmethod
    def _full_result() -> None:
        _history_full_return_value[0] = (
            3,
            _ts(9, 0),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "W")},
        )

    @pytest.mark.asyncio
    async def test_it_runs_under_the_lock_after_notify_and_before_the_closing_step(self) -> None:
        coord = self._battery_coordinator()
        order: list[str] = []

        async def hook(which: str) -> None:
            order.append(which)

        _job_hook[0] = hook
        coord.subscribe_updates("sensor.effy_x", lambda _v, _u: order.append("notify"))
        coord.subscribe_recalculated_from(lambda _ts: order.append("closing"))
        coord.subscribe_standby(lambda _state: order.append("standby subscriber"))
        self._full_result()
        await coord.async_recalculate_history_and_report()
        assert order[:4] == ["history", "notify", "rebuild_standby", "standby subscriber"]
        assert order[-1] == "closing"
        options, now, lock_held = _rebuild_standby_calls[0]
        assert options == coord._entry.options and lock_held and now.tzinfo is not None

    @pytest.mark.asyncio
    async def test_the_old_state_is_replaced_and_the_sensor_is_told(self) -> None:
        coord = self._battery_coordinator()
        seen: list[Any] = []
        coord.subscribe_standby(seen.append)
        old = coord.standby_state
        self._full_result()
        await coord.async_recalculate_history_and_report()
        assert coord.standby_state is not old
        assert coord.standby_state is not None and coord.standby_state.count == 99
        assert seen == [coord.standby_state]

    @pytest.mark.asyncio
    async def test_a_replay_that_counts_nothing_keeps_the_estimate_and_the_efficiency_sensors(
        self,
    ) -> None:
        coord = self._battery_coordinator()
        coord.estimates.preset(
            standby=_calc_mod.DrainState(
                estimate=12.5, count=40, last_value=11.0, last_source="sensor.grid_import"
            )
        )
        seen: list[Any] = []
        coord.subscribe_standby(seen.append)
        _rebuild_standby_empty_next[0] = True
        self._full_result()
        await coord.async_recalculate_history_and_report()
        state = coord.standby_state
        assert state is not None and state.estimate == 12.5 and state.count == 40
        assert state.last_value == 11.0 and state.last_source == "sensor.grid_import"
        assert state.last_slot == _ts(1, 0)  # the replay's own progress
        assert seen == [state]

    @pytest.mark.asyncio
    async def test_the_estimate_held_before_is_handed_to_the_rebuild_as_the_reference(
        self,
    ) -> None:
        coord = self._battery_coordinator()
        coord.estimates.preset(standby=_calc_mod.DrainState(estimate=1.8, count=3))
        self._full_result()
        await coord.async_recalculate_history_and_report()
        assert _rebuild_standby_references == [1.8]

    @pytest.mark.asyncio
    async def test_the_efficiency_rebuild_is_given_the_estimate_the_standby_rebuild_keeps(
        self,
    ) -> None:
        coord = self._battery_coordinator()
        coord.estimates.preset(standby=_calc_mod.DrainState(estimate=1.8, count=3))
        _rebuild_standby_empty_next[0] = True  # the replay counts nothing: the held estimate stays
        self._full_result()
        await coord.async_recalculate_history_and_report()
        assert ("rebuild_efficiency", 1.8) in _standby_estimates_seen

    @pytest.mark.asyncio
    async def test_a_replay_that_counts_nothing_leaves_no_estimate_without_an_earlier_one(
        self,
    ) -> None:
        coord = self._battery_coordinator()
        coord.estimates.preset(standby=_calc_mod.DrainState())
        _rebuild_standby_empty_next[0] = True
        self._full_result()
        await coord.async_recalculate_history_and_report()
        assert coord.standby_state is not None and coord.standby_state.estimate is None

    @pytest.mark.asyncio
    async def test_without_a_bms_input_or_before_a_restore_nothing_is_rebuilt(self) -> None:
        plain = self._coordinator()
        plain.restore_standby(None)
        assert not plain.standby_enabled  # restored, but no BMS input
        self._full_result()
        await plain.async_recalculate_history_and_report()
        assert _rebuild_standby_calls == []
        unrestored = self._battery_coordinator()
        unrestored.estimates.preset(standby=None)
        self._full_result()
        await unrestored.async_recalculate_history_and_report()
        assert _rebuild_standby_calls == [] and unrestored.standby_state is None

    @pytest.mark.asyncio
    async def test_a_failure_is_logged_the_old_state_stays_and_the_rest_still_runs(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coord = self._battery_coordinator()
        old = coord.standby_state
        _rebuild_standby_raise_next[0] = True
        self._full_result()
        with caplog.at_level(logging.ERROR):
            written = await coord.async_recalculate_history_and_report()
        assert written == 3
        assert coord.standby_state is old
        assert "rebuilding the standby power estimate failed" in caplog.text
        assert len(_rebuild_calls) == 1 and len(_rebuild_battery_calls) == 1

    @pytest.mark.asyncio
    async def test_a_cancellation_propagates(self) -> None:
        coord = self._battery_coordinator()

        async def hook(which: str) -> None:
            if which == "rebuild_standby":
                raise asyncio.CancelledError

        _job_hook[0] = hook
        self._full_result()
        with pytest.raises(asyncio.CancelledError):
            await coord.async_recalculate_history_and_report()
