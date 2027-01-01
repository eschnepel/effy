"""The battery machine in the slot job: feed, restore and rebuild."""

from __future__ import annotations
import asyncio
import logging
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
import pytest
from tests.harness.coordinator_slot import (
    EffyCoordinator,
    _FakeHass,
    _battery_calls,
    _battery_marker,
    _battery_raise_next,
    _battery_resolution_seen,
    _calc_mod,
    _efficiency_calls,
    _efficiency_raise_next,
    _history_calls,
    _history_full_return_value,
    _history_return_value,
    _job_hook,
    _rebuild_battery_calls,
    _rebuild_battery_raise_next,
    _rebuild_battery_returns,
    _rebuild_raise_next,
    _reset_slot_job_fakes,
    _standby_calls,
    _ts,
)
from tests.harness.coordinator_slot import (
    _BatteryBase,
)


class TestBatteryInTheSlotJob(_BatteryBase):
    """TASK-0025 (ADR-023 decisions 6, 9): the battery machine is fed like the efficiency
    machine, right after it."""

    def test_the_global_efficiency_counts_the_bands_inside_the_bms_limits(self) -> None:
        bands = [_calc_mod.BandEstimate()] * _calc_mod.EFFICIENCY_BAND_COUNT
        bands[0] = _calc_mod.BandEstimate(ratio=_calc_mod.DecayedRatio(5.0, 10.0), episodes=1)
        bands[4] = _calc_mod.BandEstimate(ratio=_calc_mod.DecayedRatio(8.0, 10.0), episodes=1)
        state = _calc_mod.BatteryState(bands=tuple(bands))
        coord = self._battery_coordinator(min_soc_sensor="sensor.min", max_soc_sensor="sensor.max")
        limits = {"sensor.min": "unavailable", "sensor.max": "100"}
        coord._hass.states = SimpleNamespace(
            get=lambda eid: SimpleNamespace(state=limits[eid]) if eid in limits else None
        )
        assert coord.battery_efficiency(state) == pytest.approx(13 / 20)  # no minimum seen yet
        limits["sensor.min"] = "5"  # the band 0-5 is below it
        assert coord.battery_efficiency(state) == pytest.approx(0.8)
        # the BMS drops out: the limits hold their last number, no band outside comes back
        limits["sensor.min"], limits["sensor.max"] = "unavailable", "unavailable"
        assert coord.battery_efficiency(state) == pytest.approx(0.8)
        coord._hass.states = SimpleNamespace(get=lambda eid: None)  # missing, as at startup
        assert coord.battery_efficiency(state) == pytest.approx(0.8)
        limits["sensor.min"], limits["sensor.max"] = "50", "100"
        coord._hass.states = SimpleNamespace(
            get=lambda eid: SimpleNamespace(state=limits[eid]) if eid in limits else None
        )
        assert coord.battery_efficiency(state) is None
        # without limit sensors every band counts
        assert self._battery_coordinator().battery_efficiency(state) == pytest.approx(13 / 20)
        assert self._battery_coordinator().battery_efficiency(None) is None

    def test_the_limits_survive_a_restart_in_the_restore_data(self) -> None:
        bands = [_calc_mod.BandEstimate()] * _calc_mod.EFFICIENCY_BAND_COUNT
        bands[0] = _calc_mod.BandEstimate(ratio=_calc_mod.DecayedRatio(5.0, 10.0), episodes=1)
        bands[4] = _calc_mod.BandEstimate(ratio=_calc_mod.DecayedRatio(8.0, 10.0), episodes=1)
        state = _calc_mod.BatteryState(bands=tuple(bands))
        before = self._battery_coordinator(min_soc_sensor="sensor.min", max_soc_sensor="sensor.max")
        before._hass.states = SimpleNamespace(
            get=lambda eid: SimpleNamespace(state={"sensor.min": "5", "sensor.max": "100"}[eid])
        )
        assert before.battery_efficiency(state) == pytest.approx(0.8)
        stored = before.soc_limits_restore_data()
        after = self._battery_coordinator(
            min_soc_sensor="sensor.min", max_soc_sensor="sensor.max"
        )  # the BMS is not there yet
        after._hass.states = SimpleNamespace(get=lambda eid: None)
        after.restore_battery(stored)
        assert after.battery_efficiency(state) == pytest.approx(0.8)

    @staticmethod
    def _capacity_band(capacity: float, loss: float = 0.05) -> Any:
        """A band with two rises and two falls of a battery of exactly ``capacity`` kWh."""
        band = _calc_mod.CapacityBand()
        for _ in range(2):
            band = _calc_mod._add_crossing(band, 0.05, capacity * 0.05 / (1.0 - loss), 0.0)
            band = _calc_mod._add_crossing(band, -0.05, 0.0, capacity * 0.05 / (1.0 + loss))
        return band

    def test_the_calculated_capacity_counts_the_bands_inside_the_bms_limits(self) -> None:
        # ADR-023 decision 15: the rule of ``battery_efficiency``, the weight each band's kWh
        bands = [_calc_mod.CapacityBand()] * _calc_mod.EFFICIENCY_BAND_COUNT
        bands[4] = self._capacity_band(4.0)  # 20-25
        bands[12] = self._capacity_band(6.0)  # 60-65
        state = _calc_mod.BatteryState(capacity=tuple(bands))
        coord = self._battery_coordinator(min_soc_sensor="sensor.min", max_soc_sensor="sensor.max")
        limits = {"sensor.min": "unavailable", "sensor.max": "100"}
        coord._hass.states = SimpleNamespace(
            get=lambda eid: SimpleNamespace(state=limits[eid]) if eid in limits else None
        )
        # the kWh moved of a band follow its capacity: the mean is (4² + 6²) / (4 + 6)
        everything = coord.battery_capacity(state)
        assert everything is not None and everything.capacity == pytest.approx(5.2)
        limits["sensor.min"] = "30"  # the band 20-25 is below it
        only_high = coord.battery_capacity(state)
        assert only_high is not None and only_high.capacity == pytest.approx(6.0)
        limits["sensor.min"], limits["sensor.max"] = "0", "60"  # the band 60-65 is above it
        only_low = coord.battery_capacity(state)
        assert only_low is not None and only_low.capacity == pytest.approx(4.0)
        limits["sensor.min"] = "30"
        assert coord.battery_capacity(state) is None  # no band inside has a capacity
        assert self._battery_coordinator().battery_capacity(None) is None
        no_limits = self._battery_coordinator().battery_capacity(state)
        assert no_limits is not None and no_limits.capacity == pytest.approx(5.2)

    @pytest.mark.asyncio
    async def test_the_feed_gets_the_resolution_the_efficiency_machine_learned(self) -> None:
        coord = self._battery_coordinator()
        assert coord.estimates._efficiency_state is not None
        learned = {"sensor.charge": 0.01, "sensor.discharge": 0.01}
        coord.estimates.preset(
            efficiency=replace(coord.estimates._efficiency_state, resolution=learned)
        )
        coord.clock = lambda: _ts(12, 0, 10)
        await coord.estimates.update_battery(_ts(12, 0, 10))
        assert _battery_resolution_seen == [learned]

    @pytest.mark.asyncio
    async def test_the_feed_without_an_efficiency_machine_has_no_resolution(self) -> None:
        coord = self._battery_coordinator(efficiency_pair=False)
        await self._job(coord, _ts(12, 0, 10))
        assert _battery_resolution_seen == [{}]  # every crossing is then invalid (ADR-023 15)

    def test_the_machine_needs_charge_discharge_and_soc(self) -> None:
        assert self._battery_coordinator().battery_enabled
        assert self._battery_coordinator(efficiency_pair=False).battery_enabled
        for key in ("charge_sensor", "discharge_sensor", "soc_sensor"):
            coord = self._battery_coordinator()
            del coord._entry.options[key]
            rebuilt = EffyCoordinator(_FakeHass(), coord._entry)
            assert not rebuilt.battery_enabled, key
        assert not self._coordinator().battery_enabled

    @pytest.mark.asyncio
    async def test_without_the_configuration_nothing_is_fed(self) -> None:
        coord = self._coordinator()
        coord.restore_battery(None)
        await self._job(coord, _ts(12, 0, 10))
        assert _battery_calls == []
        assert len(_history_calls) == 1  # the job itself ran

    @pytest.mark.asyncio
    async def test_the_pair_of_the_efficiency_machine_without_a_soc_feeds_no_battery(self) -> None:
        coord = self._battery_coordinator()
        del coord._entry.options["soc_sensor"]
        coord = EffyCoordinator(_FakeHass(), coord._entry)
        coord.trigger.probe_interval = timedelta(milliseconds=1)
        coord.restore_standby(None)
        coord.restore_battery(None)
        coord.restore_efficiency(None)
        await self._job(coord, _ts(12, 0, 10))
        assert _battery_calls == [] and len(_efficiency_calls) == 1

    @pytest.mark.asyncio
    async def test_nothing_is_fed_before_a_sensor_restored(self) -> None:
        coord = self._battery_coordinator(restored=False)
        assert coord.battery_state is None
        await self._job(coord, _ts(12, 0, 10))
        assert len(_history_calls) == 1 and _battery_calls == []

    @pytest.mark.asyncio
    async def test_the_job_feeds_it_under_the_lock_after_the_efficiency_machine(self) -> None:
        coord = self._battery_coordinator()
        order: list[str] = []

        async def hook(which: str) -> None:
            order.append(which)

        _job_hook[0] = hook
        await self._job(coord, _ts(12, 0, 10))
        assert order == ["recent", "standby", "efficiency", "battery"]
        options, state, now, lock_held = _battery_calls[0]
        assert options == coord._entry.options and now == _ts(12, 0, 10) and lock_held
        assert state.last_slot is None
        assert coord.battery_state is not None and coord.battery_state.last_slot == _ts(12, 0, 10)

    @pytest.mark.asyncio
    async def test_it_runs_without_an_efficiency_pair_and_the_efficiency_machine_without_it(
        self,
    ) -> None:
        coord = self._battery_coordinator(efficiency_pair=False)
        assert not coord.efficiency_enabled and coord.battery_enabled
        await self._job(coord, _ts(12, 0, 10))
        assert len(_battery_calls) == 1 and _efficiency_calls == []

    @pytest.mark.asyncio
    async def test_the_closing_step_comes_after_the_battery_feed(self) -> None:
        coord = self._battery_coordinator()
        order: list[str] = []

        async def hook(which: str) -> None:
            order.append(which)

        _job_hook[0] = hook
        coord.subscribe_recalculated_from(lambda _ts: order.append("closing"))
        _history_return_value[0] = (
            1,
            _ts(11, 55),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "W")},
        )
        await self._job(coord, _ts(12, 0, 10))
        assert order[-2:] == ["battery", "closing"]

    @pytest.mark.asyncio
    async def test_the_next_job_continues_from_the_state_of_the_last(self) -> None:
        coord = self._battery_coordinator()
        await self._job(coord, _ts(12, 0, 10))
        await self._job(coord, _ts(12, 5, 10))
        assert [_battery_marker(call[1]) for call in _battery_calls] == [0, 1]

    @pytest.mark.asyncio
    async def test_subscribers_get_the_state_and_can_unsubscribe(self) -> None:
        coord = self._battery_coordinator()
        seen: list[Any] = []
        unsubscribe = coord.subscribe_battery(seen.append)
        await self._job(coord, _ts(12, 0, 10))
        assert [_battery_marker(state) for state in seen] == [1]
        unsubscribe()
        unsubscribe()  # idempotent
        await self._job(coord, _ts(12, 5, 10))
        assert len(seen) == 1

    @pytest.mark.asyncio
    async def test_a_cancelled_feed_is_not_a_failure_and_leaves_the_state(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coord = self._battery_coordinator()
        seen: list[Any] = []
        coord.subscribe_battery(seen.append)

        async def cancel_in_the_feed(which: str) -> None:
            if which == "battery":
                raise asyncio.CancelledError

        _job_hook[0] = cancel_in_the_feed
        with caplog.at_level(logging.ERROR):
            await self._job(coord, _ts(12, 0, 10))
        task = coord.trigger._slot_job_task
        assert task is not None and task.cancelled()
        assert (
            seen == [] and coord.battery_state is not None and coord.battery_state.last_slot is None
        )
        assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []

    @pytest.mark.asyncio
    async def test_a_failing_feed_is_logged_and_neither_fails_the_job_nor_moves_the_state(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coord = self._battery_coordinator()
        seen: list[Any] = []
        coord.subscribe_battery(seen.append)
        _battery_raise_next[0] = True
        with caplog.at_level(logging.ERROR):
            await self._job(coord, _ts(12, 0, 10))
        task = coord.trigger._slot_job_task
        assert task is not None and task.done() and task.exception() is None
        assert (
            seen == [] and coord.battery_state is not None and coord.battery_state.last_slot is None
        )
        assert any("battery" in r.getMessage().lower() for r in caplog.records)
        assert coord._last_recent_run is not None  # the recalculation itself completed
        await self._job(coord, _ts(12, 5, 10))  # retried with the same state
        assert [call[1].last_slot for call in _battery_calls] == [None, None]
        assert coord.battery_state.last_slot == _ts(12, 5, 10)

    @pytest.mark.asyncio
    async def test_a_failing_battery_feed_does_not_skip_the_closing_step(self) -> None:
        coord = self._battery_coordinator()
        closed: list[datetime] = []
        coord.subscribe_recalculated_from(closed.append)
        _history_return_value[0] = (
            1,
            _ts(11, 55),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "W")},
        )
        _battery_raise_next[0] = True
        await self._job(coord, _ts(12, 0, 10))
        assert closed == [_ts(11, 55)]

    @pytest.mark.asyncio
    async def test_a_failing_efficiency_feed_does_not_stop_the_battery_feed_nor_the_reverse(
        self,
    ) -> None:
        coord = self._battery_coordinator()
        _efficiency_raise_next[0] = True
        await self._job(coord, _ts(12, 0, 10))
        assert len(_battery_calls) == 1
        assert coord.battery_state is not None and coord.battery_state.last_slot == _ts(12, 0, 10)
        assert coord.efficiency_state is not None and coord.efficiency_state.last_slot is None
        _battery_raise_next[0] = True
        await self._job(coord, _ts(12, 5, 10))
        assert coord.efficiency_state.last_slot == _ts(12, 5, 10)  # the pure machines go on
        assert coord.battery_state.last_slot == _ts(12, 0, 10)

    @pytest.mark.asyncio
    async def test_the_standby_the_efficiency_and_the_recalculation_are_identical_with_the_machine(
        self,
    ) -> None:
        results: list[Any] = []
        for with_battery in (False, True):
            _reset_slot_job_fakes()
            coord = self._battery_coordinator(restored=False)
            coord.restore_efficiency(None)
            if with_battery:
                coord.restore_battery(None)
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
            results.append(
                (
                    len(_history_calls),
                    [call[1:] for call in _standby_calls],
                    [call[1:] for call in _efficiency_calls],
                    notified,
                    coord.recalculated_from,
                    coord.efficiency_state,
                )
            )
        assert results[0] == results[1]


class TestBatteryRestore(_BatteryBase):
    def test_restoring_gives_the_catch_up_its_starting_state(self) -> None:
        coord = self._battery_coordinator(restored=False)
        calc = _calc_mod
        state = calc.BatteryState(last_slot=_ts(11, 0))
        restored = coord.restore_battery(calc.battery_restore_data(state))
        assert restored == state and coord.battery_state is restored

    def test_unusable_data_starts_from_nothing(self) -> None:
        for data in ({"last_slot": "x"}, {}, None):
            coord = self._battery_coordinator(restored=False)
            assert coord.restore_battery(data) == _calc_mod.BatteryState()

    def test_two_sensors_restoring_the_same_machine_keep_the_later_dump(self) -> None:
        calc = _calc_mod
        early = calc.BatteryState(last_slot=_ts(10, 0))
        late = calc.BatteryState(last_slot=_ts(11, 0))
        for first, second in ((early, late), (late, early)):
            coord = self._battery_coordinator(restored=False)
            coord.restore_battery(calc.battery_restore_data(first))
            coord.restore_battery(calc.battery_restore_data(second))
            assert coord.battery_state == late
        # a sensor that restored nothing first does not keep a later one's dump out
        coord = self._battery_coordinator(restored=False)
        coord.restore_battery(None)
        assert coord.battery_state == calc.BatteryState()
        coord.restore_battery(calc.battery_restore_data(late))
        assert coord.battery_state == late
        # a sensor with nothing to restore does not throw away what another restored
        coord = self._battery_coordinator(restored=False)
        coord.restore_battery(calc.battery_restore_data(late))
        coord.restore_battery(None)
        assert coord.battery_state == late

    def test_setup_and_restore_never_touch_the_recorder(self) -> None:
        coord = self._battery_coordinator(restored=False)
        coord.async_setup()
        coord.restore_battery(None)
        assert _battery_calls == [] and _history_calls == []
        coord.async_shutdown()


class TestBatteryRebuildAfterHistory(_BatteryBase):
    """The battery machine replays fully after a history recalculation (ADR-023 decision 9)."""

    @staticmethod
    def _full_result() -> None:
        _history_full_return_value[0] = (
            3,
            _ts(9, 0),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "W")},
        )

    def _order(self, coord: EffyCoordinator) -> list[str]:
        order: list[str] = []

        async def hook(which: str) -> None:
            order.append(which)

        _job_hook[0] = hook
        coord.subscribe_recalculated_from(lambda _ts: order.append("closing"))
        coord.subscribe_battery(lambda _state: order.append("subscriber"))
        return order

    @staticmethod
    def _with_capacity(capacity: float, **fields: Any) -> Any:
        """A battery state whose band 50-55 has a rated capacity of exactly ``capacity``."""
        bands = list(_calc_mod.BatteryState().capacity)
        bands[10] = TestBatteryInTheSlotJob._capacity_band(capacity)
        return _calc_mod.BatteryState(capacity=tuple(bands), **fields)

    @pytest.mark.asyncio
    async def test_the_recalculation_rebuilds_the_capacity_and_tells_its_sensor(self) -> None:
        # ADR-023 decision 15: the capacity is part of the battery machine, so the history
        # recalculation (the button and the formula recalculation alike) replays it too, and
        # the sensors that subscribe to the machine (efficiency and capacity) get the result
        coord = self._battery_coordinator()
        assert coord.battery_capacity(coord.battery_state) is None
        _rebuild_battery_returns[0] = self._with_capacity(5.0, last_slot=_ts(1, 0))
        seen: list[Any] = []
        coord.subscribe_battery(seen.append)
        self._full_result()
        await coord.async_recalculate_history_and_report()
        assert len(seen) == 1 and seen[0] is coord.battery_state
        result = coord.battery_capacity(seen[0])
        assert result is not None and result.capacity == pytest.approx(5.0)

    @pytest.mark.asyncio
    async def test_a_replay_with_no_capacity_for_a_band_keeps_the_one_from_before(self) -> None:
        coord = self._battery_coordinator()
        coord.estimates.preset(
            battery=self._with_capacity(
                4.0, last_slot=_ts(0, 0), installed=2.0, installed_entity="sensor.installed"
            )
        )
        # the replay saw the stack change that the live machine had seen too, and measured
        # nothing in the band: the earlier capacity stays, in the terms of the installed one
        _rebuild_battery_returns[0] = _calc_mod.BatteryState(
            last_slot=_ts(1, 0), installed=6.0, installed_entity="sensor.installed"
        )
        self._full_result()
        await coord.async_recalculate_history_and_report()
        result = coord.battery_capacity(coord.battery_state)
        assert result is not None and result.capacity == pytest.approx(12.0)
        assert coord.battery_state is not None and coord.battery_state.installed == 6.0

    @pytest.mark.asyncio
    async def test_a_failing_rebuild_leaves_the_capacity_as_it_was(self) -> None:
        coord = self._battery_coordinator()
        before = self._with_capacity(4.0, last_slot=_ts(0, 0))
        coord.estimates.preset(battery=before)
        _rebuild_battery_raise_next[0] = True
        self._full_result()
        assert await coord.async_recalculate_history_and_report() == 3
        assert coord.battery_state is before

    @pytest.mark.asyncio
    async def test_the_resolution_from_before_the_recalculation_is_the_fallback(self) -> None:
        # a replay that learned no resolution (the fake returns none) must not lose the one the
        # machine had: the efficiency keeps it, and the battery rebuild gets it
        coord = self._battery_coordinator()
        assert coord.estimates._efficiency_state is not None
        learned = {"sensor.charge": 0.01, "sensor.discharge": 0.01}
        coord.estimates.preset(
            efficiency=replace(coord.estimates._efficiency_state, resolution=learned)
        )
        self._full_result()
        await coord.async_recalculate_history_and_report()
        assert coord.estimates._efficiency_state is not None
        assert dict(coord.estimates._efficiency_state.resolution) == learned
        assert _battery_resolution_seen == [learned]

    @pytest.mark.asyncio
    async def test_on_a_fresh_install_the_battery_rebuild_has_no_resolution(self) -> None:
        coord = self._battery_coordinator()
        self._full_result()
        await coord.async_recalculate_history_and_report()
        assert _battery_resolution_seen == [{}]  # unknown: the machine counts it as 0

    @pytest.mark.asyncio
    async def test_the_rebuild_gets_the_resolution_the_efficiency_machine_has(self) -> None:
        coord = self._battery_coordinator()
        assert coord.estimates._efficiency_state is not None
        learned = {"sensor.charge": 0.01, "sensor.discharge": 0.01}
        coord.estimates.preset(
            efficiency=replace(coord.estimates._efficiency_state, resolution=learned)
        )
        await coord.estimates.rebuild_battery()
        assert _battery_resolution_seen == [learned]

    @pytest.mark.asyncio
    async def test_the_rebuild_comes_after_the_efficiency_rebuild_under_the_lock_and_before_closing(
        self,
    ) -> None:
        coord = self._battery_coordinator()
        order = self._order(coord)
        self._full_result()
        assert await coord.async_recalculate_history_and_report() == 3
        assert order == [
            "history",
            "rebuild_standby",  # ADR-018 Amendment 2026-11-01: standby first
            "rebuild",
            "rebuild_battery",
            "subscriber",
            "closing",
        ]
        options, now, lock_held = _rebuild_battery_calls[0]
        assert options == coord._entry.options and lock_held and now.tzinfo is not None

    @pytest.mark.asyncio
    async def test_the_old_state_is_replaced_and_the_sensors_are_told(self) -> None:
        coord = self._battery_coordinator()
        seen: list[Any] = []
        coord.subscribe_battery(seen.append)
        old = coord.battery_state
        self._full_result()
        await coord.async_recalculate_history_and_report()
        assert coord.battery_state is not old and coord.battery_state is not None
        assert _battery_marker(coord.battery_state) == 77  # what the rebuild returned
        assert seen == [coord.battery_state]

    @pytest.mark.asyncio
    async def test_without_the_configuration_or_before_a_restore_nothing_is_rebuilt(self) -> None:
        plain = self._coordinator()
        plain.restore_battery(None)
        self._full_result()
        await plain.async_recalculate_history_and_report()
        assert _rebuild_battery_calls == []  # checked here: building the next resets the fakes
        unrestored = self._battery_coordinator(restored=False)
        self._full_result()
        await unrestored.async_recalculate_history_and_report()
        assert _rebuild_battery_calls == [] and unrestored.battery_state is None

    @pytest.mark.asyncio
    async def test_a_failing_rebuild_is_logged_keeps_the_old_state_and_the_history_succeeds(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coord = self._battery_coordinator()
        order = self._order(coord)
        old = coord.battery_state
        self._full_result()
        _rebuild_battery_raise_next[0] = True
        with caplog.at_level(logging.ERROR):
            written = await coord.async_recalculate_history_and_report()
        assert written == 3 and coord.battery_state is old
        assert any("battery" in r.getMessage().lower() for r in caplog.records)
        assert "subscriber" not in order and order[-1] == "closing"

    @pytest.mark.asyncio
    async def test_a_cancelled_rebuild_propagates_and_is_no_failure(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coord = self._battery_coordinator()

        async def cancel(which: str) -> None:
            if which == "rebuild_battery":
                raise asyncio.CancelledError

        _job_hook[0] = cancel
        self._full_result()
        with caplog.at_level(logging.ERROR), pytest.raises(asyncio.CancelledError):
            await coord.async_recalculate_history_and_report()
        assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []

    @pytest.mark.asyncio
    async def test_a_failing_efficiency_rebuild_does_not_stop_the_battery_rebuild(self) -> None:
        coord = self._battery_coordinator()
        _rebuild_raise_next[0] = True
        self._full_result()
        await coord.async_recalculate_history_and_report()
        assert len(_rebuild_battery_calls) == 1
        assert coord.battery_state is not None and _battery_marker(coord.battery_state) == 77
