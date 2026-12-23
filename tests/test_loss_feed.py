"""TASK-0061 — the loss fit fed from the recorder, restored and rebuilt (ADR-030 decision 5).

``history.async_update_loss`` and ``async_rebuild_loss`` against the faked recorder of
``tests.support``: a world of 5-minute rows whose slots close the balance with known factors,
and an oracle that builds the slots of the pure fit (TASK-0060) by hand from the same numbers.
"""

from __future__ import annotations

import gzip
import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.support import ExecutorHass, FakeClock, FakeStorage, role_options
from tests.test_history_recent_equivalence import _history

# The pure functions live in the private calculation module history.py loaded.
_calc = SimpleNamespace(**_history.drain_feed.__globals__)

UTC = timezone.utc
SLOT = timedelta(minutes=5)
NOW = datetime(2026, 12, 16, 12, 0, 30, tzinfo=UTC)
SETTLED = datetime(2026, 12, 16, 9, 55, tzinfo=UTC)  # the last slot that is 125 min old
FIRST = datetime(2026, 12, 16, 6, 0, tzinfo=UTC)
PV, GRID, DISCHARGE, CHARGE, EXPORT = (
    "sensor.pv",
    "sensor.grid",
    "sensor.discharge",
    "sensor.charge",
    "sensor.export",
)
STANDBY_ID = "sensor.effy_standby_power"
STANDBY_W = 2.0
LEVELS = {PV: _calc.NoiseLevels(gate=17.0, offset=12.0)}
OPTIONS = role_options([PV], [GRID, DISCHARGE], [CHARGE, EXPORT], max_history_days=2)


def _values(start: datetime) -> dict[str, float]:
    """What a slot carries: the raw PV mean, the derived powers (W) closing the balance."""
    rng = random.Random(int(start.timestamp()))
    raw = rng.choice([0.0, 12.0, 17.0, rng.uniform(30.0, 300.0)])
    grid = rng.choice([0.0, rng.uniform(30.0, 300.0)])
    discharge = rng.choice([0.0, 0.0, rng.uniform(30.0, 300.0)])
    pv = 0.0 if raw <= 17.0 else raw - 12.0
    charge = max(pv + 0.9 * grid + 0.95 * discharge - STANDBY_W, 0.0)
    return {"raw": raw, "pv": pv, "grid": grid, "discharge": discharge, "charge": charge}


def _slot(start: datetime) -> Any:
    v = _values(start)
    return _calc.LossSlot(
        start,
        {PV: v["pv"], GRID: v["grid"], DISCHARGE: v["discharge"]},
        {CHARGE: v["charge"], EXPORT: 0.0},
        STANDBY_W,
        frozenset({PV}),
    )


def _span(first: datetime, last: datetime) -> list[datetime]:
    return [first + i * SLOT for i in range(int((last - first) / SLOT) + 1)]


def _storage(first: datetime = FIRST, last: datetime = NOW - SLOT) -> Any:
    """The faked recorder with the rows of every slot from ``first`` to ``last``."""
    storage = FakeStorage(FakeClock(NOW))
    for sid in (PV, GRID, DISCHARGE, CHARGE, EXPORT):
        storage.state_classes[sid] = "measurement"
    for start in _span(first, last):
        v = _values(start)
        storage.add_row(PV, start, v["raw"])
        storage.add_row(_history._effy_smoothed_entity_id(GRID), start, v["grid"])
        storage.add_row(_history._effy_smoothed_entity_id(DISCHARGE), start, v["discharge"])
        storage.add_row(CHARGE, start, v["charge"])
        storage.add_row(EXPORT, start, 0.0)
        storage.add_row(STANDBY_ID, start, STANDBY_W)
    return storage


def _oracle(first: datetime, last: datetime, skip: frozenset[datetime] = frozenset()) -> Any:
    slots = [_slot(start) for start in _span(first, last) if start not in skip]
    return _calc.loss_feed(_calc.LossState(), slots)


def _same(a: Any, b: Any) -> None:
    assert a.last_slot == b.last_slot
    assert a.pv_inputs == b.pv_inputs
    for stage_a, stage_b in ((a.non_pv, b.non_pv), (a.pv, b.pv)):
        assert dict(stage_a.counts) == dict(stage_b.counts)
        assert [(d.date, d.slots) for d in stage_a.days] == [
            (d.date, d.slots) for d in stage_b.days
        ]
        assert stage_a.gross == pytest.approx(stage_b.gross, rel=1e-9)
        assert set(stage_a.gram) == set(stage_b.gram)
        for pair, value in stage_b.gram.items():
            assert stage_a.gram[pair] == pytest.approx(value, rel=1e-9)
        for name, value in stage_b.moment.items():
            assert stage_a.moment[name] == pytest.approx(value, rel=1e-9)


async def _update(
    storage: Any,
    state: Any = None,
    now: datetime = NOW,
    standby: Any = None,
    levels: Any = None,
    options: Any = None,
    **kwargs: Any,
) -> Any:
    return await _history.async_update_loss(
        ExecutorHass(),
        OPTIONS if options is None else options,
        _calc.LossState() if state is None else state,
        now,
        _calc.DrainState() if standby is None else standby,
        LEVELS if levels is None else levels,
        storage=storage,
        **kwargs,
    )


class TestFeed:
    async def test_the_slots_are_the_aggregated_means_of_the_derived_and_deducted_series(
        self,
    ) -> None:
        state = await _update(_storage())
        _same(state, _oracle(FIRST, SETTLED))
        assert state.last_slot == SETTLED

    async def test_the_pv_series_is_deducted_with_the_levels_whatever_the_switch_says(
        self,
    ) -> None:
        options = {**OPTIONS, "pv_noise_deduction": True}
        _same(await _update(_storage(), options=options), _oracle(FIRST, SETTLED))
        raw = await _update(_storage(), levels={})  # no levels yet: the source reading
        assert (
            raw.pv.gram[("a:sensor.pv", "a:sensor.pv")]
            > _oracle(FIRST, SETTLED).pv.gram[("a:sensor.pv", "a:sensor.pv")]
        )

    async def test_a_silent_slot_and_a_slot_at_the_counter_resolution_count(self) -> None:
        storage = FakeStorage(FakeClock(NOW))
        for sid in (PV, GRID, DISCHARGE, CHARGE, EXPORT):
            storage.state_classes[sid] = "measurement"
        for start in _span(FIRST, FIRST + 3 * SLOT):
            for sid in (PV, CHARGE, EXPORT):
                storage.add_row(sid, start, 0.0)
            storage.add_row(_history._effy_smoothed_entity_id(DISCHARGE), start, 0.0)
            storage.add_row(STANDBY_ID, start, STANDBY_W)
            # a grid import of half a watt, and of a hundred with no output: a silent slot
            grid = {0: 0.5, 1: 100.0}.get((start - FIRST) // SLOT, 0.0)
            storage.add_row(_history._effy_smoothed_entity_id(GRID), start, grid)
        state = await _update(storage)
        assert state.non_pv.counts == {GRID: 2}
        assert state.last_slot == FIRST + 3 * SLOT

    async def test_a_slot_covered_by_a_discarded_burst_does_not_count(self) -> None:
        burst = (FIRST + timedelta(minutes=60), FIRST + timedelta(minutes=70))
        standby = _calc.DrainState(estimate=2.0, bursts=(burst,))
        state = await _update(_storage(), standby=standby)
        covered = frozenset(FIRST + timedelta(minutes=m) for m in (60, 65, 70))
        _same(state, _oracle(FIRST, SETTLED, covered))

    async def test_a_slot_an_unconfirmed_interval_could_still_cover_waits(self) -> None:
        armed = _calc.DrainArmed(GRID, FIRST + timedelta(minutes=62), 10.0, True)
        held = await _update(_storage(), standby=_calc.DrainState(armed=armed))
        _same(held, _oracle(FIRST, FIRST + timedelta(minutes=55)))
        pending = _calc.DrainInterval(GRID, FIRST + timedelta(minutes=62), NOW, 4.8, 10, 10, True)
        held = await _update(_storage(), standby=_calc.DrainState(pending=(pending,)))
        _same(held, _oracle(FIRST, FIRST + timedelta(minutes=55)))
        # once the standby confirmed it as no burst, the same slots follow without a gap
        _same(await _update(_storage(), held), _oracle(FIRST, SETTLED))

    async def test_a_slot_without_a_counter_or_standby_statistic_is_unknown_not_zero(
        self,
    ) -> None:
        storage = _storage()
        gone = [FIRST + 5 * SLOT, FIRST + 9 * SLOT]
        del storage.rows[CHARGE][gone[0]]
        del storage.rows[STANDBY_ID][gone[1]]
        _same(await _update(storage), _oracle(FIRST, SETTLED, frozenset(gone)))

    async def test_a_slot_with_a_standby_far_from_the_estimate_is_unknown_not_a_standby(
        self,
    ) -> None:
        # a statistic an earlier Effy left (a counted burst: 233 W where 2 W is held) is no
        # measurement of the slot; without an estimate nothing judges it (ADR-018 Amendment
        # 2026-12-21)
        storage = _storage()
        stale = [FIRST + n * SLOT for n in (3, 4, 5, 20)]
        for slot in stale:
            storage.add_row(STANDBY_ID, slot, 233.0)
        judged = await _update(storage, standby=_calc.DrainState(estimate=STANDBY_W))
        _same(judged, _oracle(FIRST, SETTLED, frozenset(stale)))
        believed = await _update(storage)
        wanted = _oracle(FIRST, SETTLED).non_pv
        assert believed.non_pv.gross == pytest.approx(wanted.gross, rel=1e-9)
        assert believed.non_pv.moment != judged.non_pv.moment

    @pytest.mark.parametrize("flow", [150.0, -150.0])
    async def test_a_slot_with_flow_at_the_eps_port_is_left_out(self, flow: float) -> None:
        options = {**OPTIONS, "eps_sensor": "sensor.eps"}
        storage = _storage()
        storage.state_classes["sensor.eps"] = "measurement"
        used = FIRST + 3 * SLOT
        for start in _span(FIRST, NOW - SLOT):
            eps = flow if start == used else 0.0
            storage.add_row(_history._effy_smoothed_entity_id("sensor.eps"), start, eps)
        _same(
            await _update(storage, options=options),
            _oracle(FIRST, SETTLED, frozenset({used})),
        )

    async def test_the_additional_sensors_are_not_read(self) -> None:
        options = {**OPTIONS, "additional_sensors": ["sensor.extra"]}
        storage = _storage()
        _same(await _update(storage, options=options), _oracle(FIRST, SETTLED))
        read = {sid for call in storage.calls if call[0] == "statistics" for sid in call[1]}
        assert read <= {
            PV,
            _history._effy_smoothed_entity_id(GRID),
            _history._effy_smoothed_entity_id(DISCHARGE),
            CHARGE,
            EXPORT,
            STANDBY_ID,
        }

    async def test_an_interval_that_is_unconfirmed_since_before_the_first_slot_waits_for_all(
        self,
    ) -> None:
        """Nothing is fed while the first slot to take is itself under an unconfirmed
        interval: the state is returned as it was, and nothing is read."""
        armed = _calc.DrainArmed(GRID, NOW - timedelta(days=4), 10.0, True)  # before the window
        storage = _storage()
        state = _calc.LossState()
        held = await _update(storage, state, standby=_calc.DrainState(armed=armed))
        assert held is state
        assert not [c for c in storage.calls if c[0] == "statistics"]

    async def test_a_kilowatt_pv_input_gives_the_same_series_in_watts(self) -> None:
        watts = await _history.async_read_loss_pv(object(), OPTIONS, FIRST, NOW, LEVELS, _storage())
        kilowatt_world = _storage()
        for start, (row, visible) in list(kilowatt_world.rows[PV].items()):
            kilowatt_world.rows[PV][start] = (
                {**row, "mean": row["mean"] / 1000.0},
                visible,
            )
        kilowatt_world.units[PV] = "kW"
        in_kw = {PV: _calc.NoiseLevels(gate=17.0 / 1000.0, offset=12.0 / 1000.0)}
        converted = await _history.async_read_loss_pv(
            object(), OPTIONS, FIRST, NOW, in_kw, kilowatt_world
        )
        assert converted.keys() == watts.keys() and watts
        for slot, values in watts.items():
            assert converted[slot][PV] == pytest.approx(values[PV], abs=1e-9)

    async def test_a_row_without_a_mean_is_no_power_for_that_input(self) -> None:
        storage = _storage()
        start = FIRST + 4 * SLOT
        row, visible = storage.rows[PV][start]
        storage.rows[PV][start] = ({**row, "mean": None}, visible)
        series = await _history.async_read_loss_pv(object(), OPTIONS, FIRST, NOW, LEVELS, storage)
        assert PV not in series.get(start, {})
        other = start + SLOT
        assert series[other][PV] == pytest.approx(_values(other)["pv"])

    async def test_a_pv_input_without_a_statistic_has_no_power_in_the_slot(self) -> None:
        storage = _storage()
        gone = FIRST + 7 * SLOT
        del storage.rows[PV][gone]
        slots = [_slot(start) for start in _span(FIRST, SETTLED)]
        slots[7] = _calc.LossSlot(
            gone, {**slots[7].inputs, PV: 0.0}, slots[7].outputs, STANDBY_W, frozenset({PV})
        )
        _same(await _update(storage), _calc.loss_feed(_calc.LossState(), slots))

    async def test_the_slots_name_the_pv_inputs_and_a_slot_with_pv_goes_to_stage_two(self) -> None:
        state = await _update(_storage())
        assert state.pv_inputs == (PV,)
        assert state.pv.counts[PV] > 0 and state.non_pv.counts.get(PV, 0) == 0
        assert state.pv.counts[CHARGE] + state.non_pv.counts[CHARGE] == sum(
            1 for start in _span(FIRST, SETTLED) if _values(start)["charge"] > 0.0
        )

    async def test_the_pv_scale_is_a_thousand_for_a_kilowatt_input_and_one_for_watts(self) -> None:
        storage = _storage()
        assert await _history.async_read_pv_scales(object(), OPTIONS, storage) == {PV: 1.0}
        storage.units[PV] = "kW"
        assert await _history.async_read_pv_scales(object(), OPTIONS, storage) == {PV: 1000.0}

    async def test_an_energy_family_pv_input_has_no_scale_because_it_has_no_levels(self) -> None:
        storage = _storage()
        storage.state_classes[PV] = "total_increasing"
        storage.units[PV] = "kWh"
        assert await _history.async_read_pv_scales(object(), OPTIONS, storage) == {}

    async def test_without_a_pv_input_there_are_no_scales(self) -> None:
        options = role_options([], [GRID, DISCHARGE], [CHARGE, EXPORT])
        assert await _history.async_read_pv_scales(object(), options, _storage()) == {}

    async def test_without_a_bms_input_nothing_is_read(self) -> None:
        storage = _storage()
        state = _calc.LossState()
        options = role_options([PV], [], [CHARGE], max_history_days=2)
        assert await _update(storage, state, options=options) is state
        assert storage.calls == []


class TestRestartAndCatchUp:
    async def test_a_restart_restores_the_state_and_catches_up_to_the_same_result(self) -> None:
        storage = _storage()
        early = await _update(storage, now=NOW - timedelta(hours=2))
        assert early.last_slot == SETTLED - timedelta(hours=2)
        restored = _calc.loss_state_from_restore(_calc.loss_restore_data(early))
        assert restored is not None
        _same(await _update(storage, restored), _oracle(FIRST, SETTLED))

    async def test_a_second_job_without_new_settled_slots_reads_nothing(self) -> None:
        storage = _storage()
        state = await _update(storage)
        storage.calls.clear()
        assert await _update(storage, state, now=NOW + timedelta(minutes=2)) is state
        assert not [call for call in storage.calls if call[0] in ("statistics", "raw_states")]

    async def test_a_first_start_catches_up_at_most_the_window(self) -> None:
        window = timedelta(hours=1)
        state = await _update(_storage(), window=window)
        _same(state, _oracle(SETTLED - window, SETTLED))

    async def test_it_only_reads_and_never_writes(self) -> None:
        storage = _storage()
        await _update(storage)
        assert storage.written_calls == []


class TestOnlyTheNewestDaysAreKept:
    async def test_each_stage_keeps_its_newest_days_and_the_sums_keep_every_slot(self) -> None:
        before = [
            _slot(start)
            for day in range(10, 0, -1)
            for start in _span(FIRST - timedelta(days=day), FIRST - timedelta(days=day, hours=-1))
        ]
        held = _calc.loss_feed(_calc.LossState(), before)
        assert len(held.non_pv.days) == len(held.pv.days) == 10
        state = await _update(_storage(), held)
        full = _calc.loss_feed(held, [_slot(start) for start in _span(FIRST, SETTLED)])
        # two history days: three calendar days of each stage
        assert [d.date for d in state.non_pv.days] == ["2026-12-14", "2026-12-15", "2026-12-16"]
        assert [d.date for d in state.pv.days] == [d.date for d in state.non_pv.days]
        for stage, unpruned in ((state.non_pv, full.non_pv), (state.pv, full.pv)):
            assert stage.gram == pytest.approx(unpruned.gram) and stage.counts == unpruned.counts
        assert _calc.loss_prune(state, 3) is state


class TestRebuild:
    async def test_the_replay_runs_in_the_executor_not_on_the_event_loop(self) -> None:
        hass = ExecutorHass()
        rebuilt = await _history.async_rebuild_loss(
            hass, OPTIONS, NOW, _calc.DrainState(), LEVELS, storage=_storage()
        )
        assert rebuilt.non_pv.days and hass.jobs == 1

    async def test_the_rebuild_replays_from_empty_over_the_history_window(self) -> None:
        storage = _storage()
        storage.retention = 2
        rebuilt = await _history.async_rebuild_loss(
            ExecutorHass(), OPTIONS, NOW, _calc.DrainState(), LEVELS, storage=storage
        )
        _same(rebuilt, _oracle(FIRST, SETTLED))

    async def test_the_window_is_the_smaller_of_the_history_days_and_the_retention(self) -> None:
        storage = _storage(FIRST - timedelta(days=2))
        storage.retention = 1
        options = {**OPTIONS, "max_history_days": 5}
        rebuilt = await _history.async_rebuild_loss(
            ExecutorHass(), options, NOW, _calc.DrainState(), LEVELS, storage=storage
        )
        _same(rebuilt, _oracle(SETTLED - timedelta(days=1), SETTLED))

    async def test_the_rebuild_ignores_what_the_machine_had_before(self) -> None:
        storage = _storage()
        storage.retention = 2
        rebuilt = await _history.async_rebuild_loss(
            ExecutorHass(), OPTIONS, NOW, _calc.DrainState(), LEVELS, storage=storage
        )
        again = await _history.async_rebuild_loss(
            ExecutorHass(), OPTIONS, NOW, _calc.DrainState(), LEVELS, storage=storage
        )
        _same(again, rebuilt)

    async def test_the_slot_job_and_a_full_rebuild_give_the_same_fit(self) -> None:
        storage = _storage()
        storage.retention = 2
        state = _calc.LossState()
        for hours in (3, 2, 1, 0):
            state = await _update(storage, state, now=NOW - timedelta(hours=hours))
        rebuilt = await _history.async_rebuild_loss(
            ExecutorHass(), OPTIONS, NOW, _calc.DrainState(), LEVELS, storage=storage
        )
        _same(state, rebuilt)
        jobs, full = _calc.loss_fit(state), _calc.loss_fit(rebuilt)
        assert jobs.parameters == pytest.approx(full.parameters, rel=1e-9, abs=1e-12)
        assert jobs.at_bound == full.at_bound

    def test_the_hook_is_at_the_caller_not_inside_the_history_recalculation(self) -> None:
        source = (Path(__file__).parent.parent / "custom_components/effy/history.py").read_text(
            encoding="utf-8"
        )
        inside = source.split("async def _recalculate_history(")[1].split("\nasync def ")[0]
        assert "async_rebuild_loss" not in inside


_FIXTURE = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "debug_export"
    / "curated"
    / "history_20261204.json.gz"
)
_CEILINGS = {"sensor.pv_string_1_power": 17.5, "sensor.pv_string_2_power": 17.5}
_CEILINGS |= {"sensor.pv_string_3_power": 9.5, "sensor.pv_string_4_power": 9.5}


class TestCuratedFixture:
    async def test_the_fit_of_the_replayed_fixture_equals_the_pure_test_of_task_0060(self) -> None:
        from tests import test_loss_fit as pure

        document = json.loads(gzip.decompress(_FIXTURE.read_bytes()))
        stats = document["cache"]["stats"]
        last = max(datetime.fromisoformat(row["start"]) for row in stats[STANDBY_ID]["rows"])
        now = last + timedelta(minutes=125, seconds=30)
        storage = FakeStorage(FakeClock(now))
        observed = document["cache"]["observed"]
        storage.units.update(observed["units"])
        storage.state_classes.update(observed["state_classes"])
        for sid, series in stats.items():
            for row in series["rows"]:
                start = datetime.fromisoformat(row["start"])
                storage.rows.setdefault(sid, {})[start] = (
                    {"start": start, "mean": row.get("mean")},
                    start,
                )
        levels = {pv: _calc.NoiseLevels(gate=c, offset=c) for pv, c in _CEILINGS.items()}
        state = await _history.async_update_loss(
            ExecutorHass(),
            document["config"],
            _calc.LossState(),
            now,
            _calc.DrainState(),
            levels,
            window=timedelta(days=30),
            storage=storage,
        )
        expected = pure._calculation.loss_feed(pure._calculation.LossState(), pure._fixture_slots())
        names = {f"pv{n}": f"sensor.pv_string_{n}_power" for n in range(1, 5)} | {
            "grid": "sensor.grid_import_energy",
            "discharge": "sensor.battery_discharge_energy",
            "charge": "sensor.battery_charge_energy",
            "export": "sensor.grid_export_energy",
        }

        def renamed(key: str) -> str:
            kind, _, element = key.partition(":")
            return f"{kind}:{names[element]}" if element else names[kind]

        for stage, wanted_stage in ((state.non_pv, expected.non_pv), (state.pv, expected.pv)):
            assert dict(stage.counts) == {renamed(k): v for k, v in wanted_stage.counts.items()}
        assert state.pv_inputs == tuple(sorted(renamed(pv) for pv in expected.pv_inputs))
        fit, wanted = _calc.loss_fit(state), pure._calculation.loss_fit(expected)
        assert fit.parameters == pytest.approx(
            {renamed(k): v for k, v in wanted.parameters.items()}, rel=1e-6, abs=1e-6
        )
        assert fit.at_bound == {renamed(k) for k in wanted.at_bound}
        assert any(v < 1.0 for name, v in fit.parameters.items() if name.startswith("a:"))
