"""The one storage, the debug export, the history button and lost estimates."""

from __future__ import annotations
import asyncio
import logging
from dataclasses import replace
from datetime import timezone
from typing import Any
import pytest
from tests.harness.coordinator_slot import (
    EffyCoordinator,
    _FakeEntry,
    _FakeHass,
    _calc_mod,
    _created_storage_max_ids,
    _export_outcomes,
    _export_seen,
    _history_full_return_value,
    _history_return_value,
    _job_hook,
    _noise_return,
    _rebuild_battery_calls,
    _rebuild_calls,
    _rebuild_standby_calls,
    _rebuild_standby_empty_next,
    _rebuild_standby_references,
    _recorded_means,
    _recorded_means_calls,
    _recorded_means_raise_next,
    _standby_calls,
    _storage_events,
    _storage_seen,
    _ts,
)
from tests.harness.coordinator_slot import (
    _BatteryBase,
    _SlotCoordinatorBase,
)


# ---------------------------------------------------------------------------
# One storage for every read (TASK-0036, ADR-025)
# ---------------------------------------------------------------------------


class TestTheCoordinatorOwnsOneStorage(_SlotCoordinatorBase):
    def test_the_storage_reads_max_for_the_pv_inputs_only(self) -> None:
        _created_storage_max_ids.clear()
        self._coordinator()
        assert _created_storage_max_ids == [["sensor.pv"]]  # not the grid export

    @pytest.mark.asyncio
    async def test_the_slot_job_hands_the_same_storage_to_everything_it_reads_with(self) -> None:
        coord = self._coordinator()
        _history_return_value[0] = (
            1,
            _ts(11, 55),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "kW")},
        )
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        names = [name for name, _ in _storage_seen]
        for expected in (
            "probe_last_slot_ready",
            "recalculate_recent",
            "rewrite_hourly",
        ):
            assert expected in names, names
        assert all(storage is coord._storage for _, storage in _storage_seen), _storage_seen

    @pytest.mark.asyncio
    async def test_the_button_clears_it_first_and_hands_it_to_the_recalculation_and_the_rebuilds(
        self,
    ) -> None:
        coord = self._coordinator()
        await coord.async_recalculate_history_and_report()
        assert _storage_events[:2] == ["clear", "history"]
        names = [name for name, _ in _storage_seen]
        assert "recalculate_history" in names
        assert all(storage is coord._storage for _, storage in _storage_seen), _storage_seen

    @pytest.mark.asyncio
    async def test_the_slot_job_does_not_clear_it(self) -> None:
        coord = self._coordinator()
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await self._drain(coord)
        assert "clear" not in _storage_events

    @pytest.mark.asyncio
    async def test_it_is_cleared_with_the_recorder_job_lock_held(self) -> None:
        """A slot job in the middle of a read must not see its cache cleared under it."""
        coord = self._coordinator()
        held: list[bool] = []
        original = coord._storage.clear

        def clear() -> None:
            held.append(coord._recorder_job_lock().locked())
            original()

        coord._storage.clear = clear
        await coord.async_recalculate_history_and_report()
        assert held == [True]

    def test_each_entry_has_its_own(self) -> None:
        first = EffyCoordinator(_FakeHass(), _FakeEntry(["sensor.pv"], ["sensor.out"]))
        second = EffyCoordinator(_FakeHass(), _FakeEntry(["sensor.pv"], ["sensor.out"]))
        assert first._storage is not second._storage


class TestTheDebugExportOfTheButton(_BatteryBase):
    """TASK-0037: with the option on, the button's history run is exported; the coordinator
    owns the lock, the clean cache and the probe that must not fill it."""

    def _exporting(self, tmp_path: Any, *, on: bool = True) -> EffyCoordinator:
        coord = self._coordinator()
        if on:
            coord._entry.options["debug_export"] = True
        coord._hass.config.directory = str(tmp_path)
        return coord

    @pytest.mark.asyncio
    async def test_without_the_option_nothing_is_exported_and_the_run_is_as_before(
        self, tmp_path: Any
    ) -> None:
        coord = self._exporting(tmp_path, on=False)
        await coord.async_recalculate_history_and_report()
        assert _export_seen == [{}]  # not even the keyword
        assert "snapshot" not in _storage_events
        assert not (tmp_path / "effy_debug").exists()

    @pytest.mark.asyncio
    async def test_with_the_option_the_run_gets_a_hook_that_writes_the_file(
        self, tmp_path: Any
    ) -> None:
        import effy.debug_export as debug_export

        coord = self._exporting(tmp_path)
        await coord.async_recalculate_history_and_report()
        assert list(_export_seen[0]) == ["export"]
        assert _export_outcomes == [None]  # the history run is told "later"
        [path] = (tmp_path / "effy_debug").glob("effy-export-*.json")
        document = debug_export.loads(path.read_bytes())
        assert path.name.endswith("-01HZXYEN.json")
        assert document["config"] == coord._entry.options
        assert document["cache"]["version"] == 1  # what the storage's snapshot() returned
        assert document["meta"]["time_zone"] == "Europe/Berlin"
        assert document["meta"]["effy_version"] == "unknown"  # no Home Assistant to ask here
        assert _storage_events == ["clear", "history", "snapshot"]  # cleared first, dumped after

    @pytest.mark.asyncio
    async def test_the_file_is_written_after_the_rebuilds_and_says_what_they_produced(
        self, tmp_path: Any
    ) -> None:
        import effy.debug_export as debug_export

        coord = self._battery_coordinator()
        coord._entry.options["debug_export"] = True
        coord._hass.config.directory = str(tmp_path)
        order: list[str] = []

        async def note(which: str) -> None:
            order.append(which)

        _job_hook[0] = note
        original = coord._storage.snapshot

        def snapshot() -> Any:
            order.append("snapshot")
            return original()

        coord._storage.snapshot = snapshot
        await coord.async_recalculate_history_and_report()
        assert order[-1] == "snapshot" and "rebuild_standby" in order
        [path] = (tmp_path / "effy_debug").glob("effy-export-*.json")
        rebuilds = debug_export.loads(path.read_bytes())["result"]["rebuilds"]
        assert rebuilds["standby"] == {
            "first_slot": None,
            "last_slot": _ts(1, 0).astimezone(timezone.utc).isoformat(),
            "count": 99,
            "estimate_w": 7.0,
        }

    @pytest.mark.asyncio
    async def test_the_file_records_the_levels_and_the_standby_estimate_the_rebuilds_took(
        self, tmp_path: Any
    ) -> None:
        import effy.debug_export as debug_export

        coord = self._battery_coordinator()
        coord._entry.options["debug_export"] = True
        coord._hass.config.directory = str(tmp_path)
        # the button relearns the levels before the run: what the file holds is what it learned
        _noise_return[0] = ({"sensor.pv": _calc_mod.NoiseLevels(gate=5.0, offset=2.0)}, True)
        assert coord._standby_state is not None
        coord._standby_state = replace(coord._standby_state, estimate=3.5)
        await coord.async_recalculate_history_and_report()
        [path] = (tmp_path / "effy_debug").glob("effy-export-*.json")
        inputs = debug_export.loads(path.read_bytes())["inputs"]
        # the held estimate, not the 7.0 the rebuild then left
        assert inputs["standby_reference"] == 3.5 == _rebuild_standby_references[-1]
        assert inputs["noise_levels"] == _calc_mod.noise_learned_to_data(coord._noise)
        assert inputs["noise_levels"]["levels"]["sensor.pv"]["gate"] == 5.0

    @pytest.mark.asyncio
    async def test_the_cache_is_cleared_before_and_dumped_with_the_lock_held(
        self, tmp_path: Any
    ) -> None:
        coord = self._exporting(tmp_path)
        held: list[str] = []
        original = coord._storage.snapshot

        def snapshot() -> Any:
            held.append(f"snapshot:{coord._recorder_job_lock().locked()}")
            return original()

        coord._storage.snapshot = snapshot
        await coord.async_recalculate_history_and_report()
        assert held == ["snapshot:True"]

    @pytest.mark.asyncio
    async def test_a_slot_job_running_first_makes_the_export_wait_for_the_lock(
        self, tmp_path: Any
    ) -> None:
        coord = self._exporting(tmp_path)
        started = asyncio.Event()
        release = asyncio.Event()
        order: list[str] = []

        async def hook(which: str) -> None:
            order.append(which)
            if which == "recent":
                started.set()
                await release.wait()

        _job_hook[0] = hook
        coord._now = lambda: _ts(12, 0, 10)  # type: ignore[method-assign]
        coord._on_recorder_statistics(None)
        await started.wait()
        press = asyncio.ensure_future(coord.async_recalculate_history_and_report())
        await asyncio.sleep(0.01)
        assert order == ["recent"] and "clear" not in _storage_events  # waiting, nothing cleared
        release.set()
        await asyncio.gather(press, coord._slot_job_task)  # type: ignore[arg-type]
        assert order == ["recent", "history"]
        assert _storage_events.index("clear") < _storage_events.index("history")
        assert len(_export_outcomes) == 1

    @pytest.mark.asyncio
    async def test_a_failing_run_frees_the_lock_and_the_next_press_exports_again(
        self, tmp_path: Any
    ) -> None:
        coord = self._exporting(tmp_path)

        async def boom(which: str) -> None:
            raise RuntimeError("recorder exploded")

        _job_hook[0] = boom
        with pytest.raises(RuntimeError):
            await coord.async_recalculate_history_and_report()
        assert not coord._recorder_job_lock().locked()
        _job_hook[0] = None
        await coord.async_recalculate_history_and_report()
        assert len(_export_outcomes) == 1

    @pytest.mark.asyncio
    async def test_every_other_read_still_goes_through_the_cache(self, tmp_path: Any) -> None:
        coord = self._exporting(tmp_path)
        await coord.async_recalculate_history_and_report()
        used = [s for name, s in _storage_seen]
        assert used and all(s is coord._storage for s in used)


class TestWhatTheHistoryButtonRebuilds(_BatteryBase):
    """The button's reach (the question of 2026-11-01, the human's decision of the same day).

    After the history recalculation it resets and replays the standby, the efficiency and
    the battery machine (ADR-018 Amendment 2026-11-01, ADR-023 decision 9). None of the
    three has statistics that Effy writes: their sensors are live states the recorder
    records, so their past is not rewritten by the button, only what they show now.
    """

    @pytest.mark.asyncio
    async def test_all_three_machines_are_rebuilt_standby_first_and_never_fed(self) -> None:
        coord = self._battery_coordinator()
        coord.restore_efficiency(None)
        assert coord.standby_enabled and coord.efficiency_enabled and coord.battery_enabled
        order: list[str] = []

        async def hook(which: str) -> None:
            order.append(which)

        _job_hook[0] = hook
        await coord.async_recalculate_history_and_report()
        assert order == ["history", "rebuild_standby", "rebuild", "rebuild_battery"]
        assert (
            len(_rebuild_standby_calls) == len(_rebuild_calls) == len(_rebuild_battery_calls) == 1
        )
        assert _standby_calls == []  # a rebuild is not a feed


class TestRecoveryOfLostEstimates(_BatteryBase):
    """An estimate that was lost (an empty rebuild took it, or a restart found nothing) comes
    back from what the recorder holds of the sensors (ADR-018, ADR-023 decision 9)."""

    _MEANS = {"standby": 1.7, "charging": 93.0, "discharging": 98.3, "battery": 89.2}

    @pytest.mark.asyncio
    async def test_the_missing_estimates_are_seeded_and_the_sensors_told(self) -> None:
        coord = self._battery_coordinator()
        told: list[str] = []
        coord.subscribe_standby(lambda _s: told.append("standby"))
        coord.subscribe_efficiency(lambda _s: told.append("efficiency"))
        coord.subscribe_battery(lambda _s: told.append("battery"))
        _recorded_means[0] = dict(self._MEANS)
        await coord._async_recover_estimates(_ts(9, 0))
        assert coord.standby_state is not None and coord.standby_state.estimate == 1.7
        assert coord.efficiency_state is not None
        assert coord.efficiency_state.charge.value == pytest.approx(0.93)
        assert coord.efficiency_state.discharge.value == pytest.approx(0.983)
        assert coord.battery_state is not None
        assert told == ["standby", "efficiency"]  # the battery has no estimate to seed

    @pytest.mark.asyncio
    async def test_an_estimate_that_is_there_is_never_replaced(self) -> None:
        coord = self._battery_coordinator()
        coord._standby_state = _calc_mod.DrainState(estimate=5.0, count=3)
        _recorded_means[0] = dict(self._MEANS)
        await coord._async_recover_estimates(_ts(9, 0))
        assert coord.standby_state is not None and coord.standby_state.estimate == 5.0
        assert coord.efficiency_state is not None and coord.efficiency_state.charge.value

    @pytest.mark.asyncio
    async def test_it_looks_once_and_again_after_the_history_button(self) -> None:
        coord = self._battery_coordinator()
        await coord._async_recover_estimates(_ts(9, 0))
        await coord._async_recover_estimates(_ts(9, 5))
        assert len(_recorded_means_calls) == 1  # the recorder had nothing: not asked every job
        _recorded_means[0] = dict(self._MEANS)
        _history_full_return_value[0] = (
            3,
            _ts(9, 0),
            {"sensor.effy_x"},
            {"sensor.effy_x": (1.0, "W")},
        )
        _rebuild_standby_empty_next[0] = True
        await coord.async_recalculate_history_and_report()
        assert len(_recorded_means_calls) == 2
        assert coord.standby_state is not None and coord.standby_state.estimate == 1.7

    @pytest.mark.asyncio
    async def test_nothing_is_read_when_nothing_is_missing(self) -> None:
        coord = self._battery_coordinator()
        coord._standby_state = _calc_mod.DrainState(estimate=5.0)
        coord._efficiency_state = _calc_mod.RunState(
            charge=_calc_mod.EffEstimate(ratio=_calc_mod.DecayedRatio(1.0, 1.0)),
            discharge=_calc_mod.EffEstimate(ratio=_calc_mod.DecayedRatio(1.0, 1.0)),
        )
        coord._battery_state = _calc_mod.BatteryState()
        await coord._async_recover_estimates(_ts(9, 0))
        assert _recorded_means_calls == []

    @pytest.mark.asyncio
    async def test_a_failure_is_logged_and_tried_again_at_the_next_job(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        coord = self._battery_coordinator()
        _recorded_means_raise_next[0] = True
        with caplog.at_level(logging.ERROR):
            await coord._async_recover_estimates(_ts(9, 0))
        assert "reading the last recorded estimates failed" in caplog.text
        _recorded_means[0] = dict(self._MEANS)
        await coord._async_recover_estimates(_ts(9, 5))
        assert coord.standby_state is not None and coord.standby_state.estimate == 1.7
