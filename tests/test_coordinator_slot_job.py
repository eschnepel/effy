"""The slot job and its watchdog: first run, serialised runs, hourly rewrite, closing step."""

from __future__ import annotations
import asyncio
import logging
from datetime import datetime, timedelta
from collections.abc import Callable
from typing import Any
import pytest
from tests.harness.coordinator_slot import (
    EffyCoordinator,
    _FakeEntry,
    _FakeHass,
    _calc_mod,
    _coord_mod,
    _fake_async_probe_last_slot_ready,
    _history_calls,
    _history_full_calls,
    _history_full_return_value,
    _history_raise_next,
    _history_return_value,
    _history_stub,
    _hourly_calls,
    _hourly_raise_next,
    _job_hook,
    _lock_probe,
    _noise_seen,
    _options_seen,
    _probe_calls,
    _probe_raise_next,
    _probe_results,
    _reset_slot_job_fakes,
    _standby_raise_next,
    _ts,
)
from tests.harness.coordinator_slot import (
    _SlotCoordinatorBase,
)


class TestSlotJob(_SlotCoordinatorBase):
    @pytest.mark.asyncio
    async def test_probes_until_the_slot_is_readable_then_runs_the_body_once(self) -> None:
        coord = self._coordinator()
        _probe_results[:] = [False, False, True]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert len(_probe_calls) == 3
        assert len(_history_calls) == 1

    @pytest.mark.asyncio
    async def test_runs_the_body_anyway_after_max_probes(self) -> None:
        coord = self._coordinator()
        _probe_results[:] = [False]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert len(_probe_calls) == 1 + coord._max_probes  # first read + retries
        assert len(_history_calls) == 1  # a sensor that never delivers never blocks

    @pytest.mark.asyncio
    async def test_a_failing_probe_does_not_stop_the_body(self) -> None:
        coord = self._coordinator()
        _probe_raise_next[0] = True
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert len(_history_calls) == 1

    @pytest.mark.asyncio
    async def test_duplicate_trigger_for_the_same_slot_runs_the_body_once(self) -> None:
        coord = self._coordinator()
        coord._now = lambda: _ts(10, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        coord._on_recorder_statistics(None)  # duplicate event
        coord._on_slot_timer(_ts(10, 0, 15))  # watchdog right after an event
        await self._drain(coord)
        assert len(_history_calls) == 1

    @pytest.mark.asyncio
    async def test_a_newer_event_ends_a_still_probing_job_without_its_body(self) -> None:
        coord = self._coordinator()
        _probe_results[:] = [False, False, False, False, False, False, True]
        coord._probe_interval = timedelta(milliseconds=20)
        coord._now = lambda: _ts(10, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        first = coord._slot_job_task
        await asyncio.sleep(0.005)  # the first job is probing
        coord._now = lambda: _ts(10, 5, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)  # the next slot arrived
        assert first is not None
        await asyncio.gather(first, return_exceptions=True)
        await self._drain(coord)
        assert len(_history_calls) == 1  # only the newer job ran its body

    @pytest.mark.asyncio
    async def test_a_job_that_started_its_body_is_not_cancelled_by_a_newer_event(self) -> None:
        coord = self._coordinator()
        started = asyncio.Event()
        release = asyncio.Event()

        async def hook(_which: str) -> None:
            started.set()
            await release.wait()

        _job_hook[0] = hook
        coord._now = lambda: _ts(10, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        first = coord._slot_job_task
        await started.wait()
        coord._now = lambda: _ts(10, 5, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        release.set()
        assert first is not None
        await asyncio.gather(first, return_exceptions=True)
        assert not first.cancelled()
        await self._drain(coord)
        assert len(_history_calls) == 2  # both bodies ran, one after the other


class TestWatchdog(_SlotCoordinatorBase):
    @pytest.mark.asyncio
    async def test_starts_a_job_when_none_was_ever_started(self) -> None:
        coord = self._coordinator()
        coord._on_slot_timer(_ts(10, 0, 5))
        await self._drain(coord)
        assert len(_history_calls) == 1

    @pytest.mark.asyncio
    async def test_does_not_start_a_job_while_the_event_keeps_arriving(self) -> None:
        coord = self._coordinator()
        coord._now = lambda: _ts(10, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        coord._on_slot_timer(_ts(10, 5, 5))  # 4 min 55 s after the job: < WATCHDOG
        coord._on_slot_timer(_ts(10, 5, 5))
        await self._drain(coord)
        assert len(_history_calls) == 1

    @pytest.mark.asyncio
    async def test_starts_a_job_when_the_event_has_been_silent_for_the_watchdog(self) -> None:
        coord = self._coordinator()
        coord._now = lambda: _ts(10, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        coord._now = lambda: _ts(10, 10, 5)  # type: ignore[method-assign]
        coord._on_slot_timer(_ts(10, 10, 5))  # 9 min 55 s of silence
        await self._drain(coord)
        assert len(_history_calls) == 2

    @pytest.mark.asyncio
    async def test_the_wall_clock_timer_keeps_rescheduling(self) -> None:
        coord = self._coordinator()
        coord.async_setup()
        before = _coord_mod.async_call_later.call_count
        coord._on_slot_timer(_ts(10, 0, 5))
        await self._drain(coord)
        assert _coord_mod.async_call_later.call_count == before + 1

    def test_defaults_are_shadys(self) -> None:
        assert _coord_mod.PROBE_INTERVAL == timedelta(seconds=1)
        assert _coord_mod.MAX_PROBES == 5
        assert _coord_mod.WATCHDOG == timedelta(minutes=6)


class TestSimulatedRecorderCompileTiming(_SlotCoordinatorBase):
    """Written first, against the pre-change code: the recorder compiles a
    slot 10 s after its boundary and the data becomes readable a moment after
    the event. The body must never run before the last completed slot's
    power-family statistic is readable."""

    @pytest.mark.asyncio
    async def test_body_runs_only_once_the_last_slot_is_readable(self) -> None:
        coord = self._coordinator()
        coord._probe_interval = timedelta(milliseconds=4)  # 5 retries outlast the 10 ms commit
        readable = {"slot": False}
        seen_at_body: list[bool] = []

        async def probe(hass: Any, options: Any, now: datetime, storage: Any = None) -> bool:
            _probe_calls.append(now)
            return readable["slot"]

        async def hook(_which: str) -> None:
            seen_at_body.append(readable["slot"])

        _job_hook[0] = hook
        _history_stub.async_probe_last_slot_ready = probe  # type: ignore[attr-defined]
        _coord_mod.async_probe_last_slot_ready = probe  # type: ignore[attr-defined]
        try:

            async def recorder_commits_later() -> None:
                await asyncio.sleep(0.01)  # "a few hundred ms" after the event
                readable["slot"] = True

            commit = asyncio.ensure_future(recorder_commits_later())
            coord._on_recorder_statistics(None)  # the event fires before the commit
            await self._drain(coord)
            await commit
        finally:
            _history_stub.async_probe_last_slot_ready = _fake_async_probe_last_slot_ready  # type: ignore[attr-defined]
            _coord_mod.async_probe_last_slot_ready = _fake_async_probe_last_slot_ready  # type: ignore[attr-defined]
        assert seen_at_body == [True]

    @pytest.mark.asyncio
    async def test_the_early_wall_clock_trigger_also_waits_for_the_recorder(self) -> None:
        """The pre-change timer at boundary + 5 s ran the body at once, while
        the slot was not yet compiled."""
        coord = self._coordinator()
        coord._probe_interval = timedelta(milliseconds=4)  # 5 retries outlast the 10 ms commit
        readable = {"slot": False}
        seen_at_body: list[bool] = []

        async def probe(hass: Any, options: Any, now: datetime, storage: Any = None) -> bool:
            return readable["slot"]

        async def hook(_which: str) -> None:
            seen_at_body.append(readable["slot"])

        _job_hook[0] = hook
        _coord_mod.async_probe_last_slot_ready = probe  # type: ignore[attr-defined]
        try:

            async def recorder_commits_later() -> None:
                await asyncio.sleep(0.01)
                readable["slot"] = True

            commit = asyncio.ensure_future(recorder_commits_later())
            coord._on_slot_timer(_ts(10, 0, 5))
            await self._drain(coord)
            await commit
        finally:
            _coord_mod.async_probe_last_slot_ready = _fake_async_probe_last_slot_ready  # type: ignore[attr-defined]
        assert seen_at_body == [True]


class TestSerializedRecalculations(_SlotCoordinatorBase):
    """One lock: the recent and the history recalculation never overlap."""

    @pytest.mark.asyncio
    async def test_recent_and_history_dispatched_together_never_overlap(self) -> None:
        coord = self._coordinator()
        running: list[str] = []
        overlap: list[tuple[str, ...]] = []
        order: list[str] = []

        async def hook(which: str) -> None:
            running.append(which)
            if len(running) > 1:
                overlap.append(tuple(running))
            await asyncio.sleep(0.01)
            order.append(which)
            running.remove(which)

        _job_hook[0] = hook
        await asyncio.gather(
            coord._async_recalculate_recent_and_report(),
            coord.async_recalculate_history_and_report(),
        )
        assert overlap == []
        assert sorted(order) == ["history", "recent"]  # both completed, none skipped

    @pytest.mark.asyncio
    async def test_the_second_job_waits_instead_of_being_skipped(self) -> None:
        coord = self._coordinator()
        release = asyncio.Event()
        started: list[str] = []

        async def hook(which: str) -> None:
            started.append(which)
            if which == "history":
                await release.wait()

        _job_hook[0] = hook
        history = asyncio.ensure_future(coord.async_recalculate_history_and_report())
        await asyncio.sleep(0)
        recent = asyncio.ensure_future(coord._async_recalculate_recent_and_report())
        await asyncio.sleep(0.01)
        assert started == ["history"]  # recent waits for the lock
        release.set()
        await asyncio.gather(history, recent)
        assert started == ["history", "recent"]

    @pytest.mark.asyncio
    async def test_a_failed_job_releases_the_lock(self) -> None:
        coord = self._coordinator()
        _history_raise_next[0] = True
        with pytest.raises(RuntimeError):
            await coord._async_recalculate_recent_and_report()
        await coord.async_recalculate_history_and_report()  # must not hang
        assert len(_history_full_calls) == 1

    @pytest.mark.asyncio
    async def test_history_recalculation_reports_like_the_button_did(self) -> None:
        coord = self._coordinator()
        earliest = _ts(9, 0, 0)
        _history_full_return_value[0] = (
            7,
            earliest,
            {"sensor.effy_pv"},
            {"sensor.effy_pv": (5.0, "W")},
        )
        pushes: list[tuple[float | None, str | None]] = []
        coord.subscribe_updates("sensor.effy_pv", lambda v, u: pushes.append((v, u)))
        written = await coord.async_recalculate_history_and_report()
        assert written == 7
        assert coord.recalculated_from == earliest
        assert pushes == [(5.0, "W")]
        _hass, options, cache = _history_full_calls[0]
        assert options is coord._entry.options
        assert cache is coord.last_valid_energy_readings


# ---------------------------------------------------------------------------
# TASK-0007a — the first job waits for the recorder; the hour's row is rewritten
# ---------------------------------------------------------------------------


class TestFirstJobWaitsForTheRecorder(_SlotCoordinatorBase):
    @pytest.mark.asyncio
    async def test_the_watchdog_starts_no_job_before_the_watchdog_time_has_passed_since_setup(
        self,
    ) -> None:
        coord = self._coordinator()
        coord._now = lambda: _ts(10, 0, 0)  # type: ignore[method-assign]
        coord.async_setup()
        coord._on_slot_timer(_ts(10, 0, 5))  # the first boundary timer after a restart
        coord._on_slot_timer(_ts(10, 5, 5))  # 5 min 5 s: still < WATCHDOG
        await self._drain(coord)
        assert _history_calls == [] and _probe_calls == []

    @pytest.mark.asyncio
    async def test_the_watchdog_starts_the_first_job_once_the_recorder_stayed_silent(self) -> None:
        coord = self._coordinator()
        coord._now = lambda: _ts(10, 0, 0)  # type: ignore[method-assign]
        coord.async_setup()
        coord._on_slot_timer(_ts(10, 6, 5))  # 6 min 5 s after setup, no event ever
        await self._drain(coord)
        assert len(_history_calls) == 1

    @pytest.mark.asyncio
    async def test_the_first_recorder_event_starts_the_first_job_at_once(self) -> None:
        coord = self._coordinator()
        coord._now = lambda: _ts(10, 0, 0)  # type: ignore[method-assign]
        coord.async_setup()
        coord._now = lambda: _ts(10, 5, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)  # the first compile event after startup
        await self._drain(coord)
        assert len(_history_calls) == 1

    @pytest.mark.asyncio
    async def test_after_a_job_the_watchdog_counts_from_the_job_not_from_setup(self) -> None:
        coord = self._coordinator()
        coord._now = lambda: _ts(10, 0, 0)  # type: ignore[method-assign]
        coord.async_setup()
        coord._now = lambda: _ts(10, 5, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        coord._on_slot_timer(_ts(10, 10, 5))  # 4 min 55 s after the job: < WATCHDOG
        await self._drain(coord)
        assert len(_history_calls) == 1


def _clock_at(hour: int, minute: int, second: int) -> Callable[[], datetime]:
    return lambda: _ts(hour, minute, second)


class TestHourlyRewriteInTheSlotJob(_SlotCoordinatorBase):
    UNITS = {"sensor.effy_x": "kW", "sensor.effy_y": "W"}

    def _prepare(self) -> EffyCoordinator:
        coord = self._coordinator()
        _history_return_value[0] = (
            2,
            _ts(11, 55),
            set(self.UNITS),
            {eid: (1.0, unit) for eid, unit in self.UNITS.items()},
        )
        _lock_probe[0] = lambda: coord._recorder_job_lock().locked()
        return coord

    @pytest.mark.asyncio
    async def test_rewrites_the_hour_when_the_last_completed_slot_starts_at_minute_55(self) -> None:
        coord = self._prepare()
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]  # slot 11:55 done
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert len(_history_calls) == 1
        assert _hourly_calls == [(self.UNITS, _ts(11, 0), True)]  # hour 11:00, under the lock

    @pytest.mark.asyncio
    async def test_the_rewrite_is_given_the_options_of_the_entry(self) -> None:
        """TASK-0046: the PV share of the hour is recomputed over the whole hour, which needs
        the formula's options (the stored 5-minute shares cannot give the weights back)."""
        coord = self._prepare()
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert _options_seen == [coord._entry.options]

    @pytest.mark.asyncio
    async def test_the_rewrite_is_given_the_noise_levels_of_the_entry(self) -> None:
        """ADR-030 decision 8: the hour of the share follows the noise-deducted values too."""
        coord = self._prepare()
        coord._entry.options["pv_noise_deduction"] = True  # the levels are frozen: no refit
        coord._noise = _calc_mod.NoiseLearned(
            levels={"sensor.pv": _calc_mod.NoiseLevels(17.0, 12.0)}
        )
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert _noise_seen == [("recent", coord.noise_levels), ("hourly", coord.noise_levels)]

    @pytest.mark.asyncio
    async def test_the_rewrite_comes_after_the_recent_recalculation(self) -> None:
        coord = self._prepare()
        order: list[str] = []

        async def hook(which: str) -> None:
            order.append(which)

        _job_hook[0] = hook
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert order == ["recent", "hourly"]

    @pytest.mark.asyncio
    async def test_any_other_slot_writes_no_hourly_row(self) -> None:
        coord = self._prepare()
        for minute in (5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55):  # last completed != :55
            _hourly_calls.clear()
            coord._slot_job_slot = None
            coord._now = _clock_at(11, minute, 10)  # type: ignore[method-assign]
            coord._on_recorder_statistics(None)
            await self._drain(coord)
            assert _hourly_calls == [], minute

    @pytest.mark.asyncio
    async def test_a_failing_rewrite_is_logged_and_the_job_ends_normally(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coord = self._prepare()
        _hourly_raise_next[0] = True
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        with caplog.at_level(logging.ERROR):
            coord._on_recorder_statistics(None)
            await self._drain(coord)
        task = coord._slot_job_task
        assert task is not None and task.done() and task.exception() is None
        assert len(_hourly_calls) == 1  # not retried
        assert any("hour" in r.getMessage().lower() for r in caplog.records)
        # the lock is free again and the next job runs normally
        coord._now = lambda: _ts(12, 5, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert len(_history_calls) == 2

    @pytest.mark.asyncio
    async def test_nothing_touched_means_no_rewrite(self) -> None:
        coord = self._coordinator()  # the stub returns no touched entities
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert _hourly_calls == []

    @pytest.mark.asyncio
    async def test_the_direct_body_call_without_a_slot_writes_no_hourly_row(self) -> None:
        coord = self._prepare()
        await coord._async_recalculate_recent_and_report()
        assert _hourly_calls == []


class TestClosingStep(_SlotCoordinatorBase):
    """TASK-0009, ADR-012 Amendment 2026-10-18, ADR-021 §4: the update of the
    recalculated-from sensor is the *last* step of both recalculation entry
    points, so a listener sees final statistics and states."""

    def _bms(self) -> EffyCoordinator:
        _reset_slot_job_fakes()
        coord = EffyCoordinator(
            _FakeHass(),
            _FakeEntry(["sensor.pv"], ["sensor.grid_export"], ["sensor.bms_discharge"]),
        )
        coord._probe_interval = timedelta(milliseconds=1)
        coord.restore_standby(None)
        return coord

    def _record_order(self, coord: EffyCoordinator) -> list[str]:
        order: list[str] = []

        async def hook(which: str) -> None:
            order.append(which)

        _job_hook[0] = hook
        coord.subscribe_updates("sensor.effy_x", lambda _value, _unit: order.append("notify"))
        coord.subscribe_recalculated_from(lambda _ts: order.append("closing"))
        return order

    @pytest.mark.asyncio
    async def test_the_slot_job_closes_after_notify_hour_rewrite_and_standby(self) -> None:
        coord = self._bms()
        order = self._record_order(coord)
        _history_return_value[0] = (
            1,
            _ts(11, 55),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "W")},
        )
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]  # slot 11:55: hour ends
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert order == ["recent", "notify", "hourly", "standby", "closing"]
        assert coord.recalculated_from == _ts(11, 55)

    @pytest.mark.asyncio
    async def test_the_efficiency_update_comes_after_standby_and_before_the_closing_step(
        self,
    ) -> None:
        coord = self._bms()
        coord._entry.options["charge_sensor"] = "sensor.charge"
        coord._charge_id = "sensor.charge"
        coord._grid_import_id = "sensor.bms_discharge"  # a complete pair: grid import + charge
        coord.restore_efficiency(None)
        order = self._record_order(coord)
        _history_return_value[0] = (
            1,
            _ts(11, 55),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "W")},
        )
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert order == ["recent", "notify", "hourly", "standby", "efficiency", "closing"]

    @pytest.mark.asyncio
    async def test_the_manual_history_rewrite_closes_after_notify(self) -> None:
        coord = self._bms()
        order = self._record_order(coord)
        _history_full_return_value[0] = (
            3,
            _ts(9, 0),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "W")},
        )
        assert await coord.async_recalculate_history_and_report() == 3
        assert order == ["history", "notify", "rebuild_standby", "closing"]
        assert coord.recalculated_from == _ts(9, 0)

    @pytest.mark.asyncio
    async def test_a_failing_hour_rewrite_or_standby_update_still_closes(self) -> None:
        coord = self._bms()
        order = self._record_order(coord)
        _hourly_raise_next[0] = True
        _standby_raise_next[0] = True
        _history_return_value[0] = (
            1,
            _ts(11, 55),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "W")},
        )
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert order == ["recent", "notify", "hourly", "standby", "closing"]

    @pytest.mark.asyncio
    async def test_a_recalculation_that_raises_does_not_close(self) -> None:
        coord = self._bms()
        order = self._record_order(coord)
        _history_raise_next[0] = True
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert "closing" not in order
        assert coord.recalculated_from is None

    @pytest.mark.asyncio
    async def test_a_run_that_touches_nothing_does_not_close(self) -> None:
        coord = self._bms()
        order = self._record_order(coord)
        _history_return_value[0] = (0, None, set(), {})
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert "closing" not in order
        assert coord.recalculated_from is None


# ---------------------------------------------------------------------------
# No job writes ahead of the recorder (TASK-0035, ADR-020 Amendment)
# ---------------------------------------------------------------------------


class TestAJobNeverWritesAheadOfTheRecorder(_SlotCoordinatorBase):
    """The recorder compiles a period 10 s after its end and runs its tasks in order.

    A job started by the recorder's event is behind that compile by construction. A job
    started by the watchdog (the event stayed away) is not: it works as of 30 s earlier,
    so the slot it writes was compiled before anything it queues.
    """

    @pytest.mark.asyncio
    async def test_a_watchdog_job_works_thirty_seconds_in_the_past(self) -> None:
        coord = self._coordinator()
        coord._now = lambda: _ts(12, 0, 5)  # type: ignore[method-assign]
        coord._on_slot_timer(_ts(12, 0, 5))  # the timer fires 5 s after the boundary
        await self._drain(coord)
        assert _probe_calls == [_ts(11, 59, 35)]
        assert [call[2] for call in _history_calls] == [_ts(11, 59, 35)]

    @pytest.mark.asyncio
    async def test_a_watchdog_job_just_after_the_hour_leaves_the_hour_to_the_recorder(
        self,
    ) -> None:
        coord = self._coordinator()
        _history_return_value[0] = (
            1,
            _ts(11, 50),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "kW")},
        )
        coord._now = lambda: _ts(12, 0, 5)  # type: ignore[method-assign]
        coord._on_slot_timer(_ts(12, 0, 5))
        await self._drain(coord)
        assert _hourly_calls == []  # the last compiled slot as of 11:59:35 is 11:50

    @pytest.mark.asyncio
    async def test_a_watchdog_job_rewrites_the_hour_once_its_compile_is_surely_queued(
        self,
    ) -> None:
        coord = self._coordinator()
        _history_return_value[0] = (
            1,
            _ts(11, 55),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "kW")},
        )
        coord._now = lambda: _ts(12, 0, 35)  # type: ignore[method-assign]
        coord._on_slot_timer(_ts(12, 0, 35))
        await self._drain(coord)
        assert [call[1] for call in _hourly_calls] == [_ts(11, 0)]
        assert [call[2] for call in _history_calls] == [_ts(12, 0, 5)]

    @pytest.mark.asyncio
    async def test_an_event_job_is_not_held_back(self) -> None:
        coord = self._coordinator()
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert _probe_calls == [_ts(12, 0, 10)]
        assert [call[2] for call in _history_calls] == [_ts(12, 0, 10)]

    @pytest.mark.asyncio
    async def test_an_event_job_that_waited_for_the_lock_serves_only_its_own_slot(self) -> None:
        """Its event proved slot 11:55 compiled; five minutes later 12:00 is not, maybe."""
        coord = self._coordinator()
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        async with coord._recorder_job_lock():
            coord._on_recorder_statistics(None)
            for _ in range(5):
                await asyncio.sleep(0)  # the job probes, then waits for the lock
            coord._now = lambda: _ts(12, 5, 3)  # type: ignore[method-assign]
        await self._drain(coord)
        # the slot at 12:00 is open for any ``now`` up to 12:04:59 and not yet compiled
        assert [call[2] for call in _history_calls] == [_ts(12, 4, 59)]

    @pytest.mark.asyncio
    async def test_an_event_job_that_waited_a_little_reads_current_data(self) -> None:
        coord = self._coordinator()
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        async with coord._recorder_job_lock():
            coord._on_recorder_statistics(None)
            for _ in range(5):
                await asyncio.sleep(0)
            coord._now = lambda: _ts(12, 0, 40)  # type: ignore[method-assign]
        await self._drain(coord)
        assert [call[2] for call in _history_calls] == [_ts(12, 0, 40)]
