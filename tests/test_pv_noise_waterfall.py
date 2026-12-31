"""
With the noise switch on, the waterfall and its consumers read the noise-deducted values
(TASK-0057, CAP-16, ADR-030 decisions 8 and 9).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from tests.harness.history_recent_equivalence import (
    patch_history,
    _reads,
    patch_get_recorder,
    _MODULES,
    _const,
    _equivalent,
    _FrozenDatetime,
    _history,
    _install,
    _options,
    _power_world,
    _run_full_recalc,
    _run_timer_cycles,
    _ts,
)
from tests.harness.history_write_only_changed import (
    REAL_UNITS,
    REAL_WRITE,
    StoredRecorder,
    _install_ha_api,
)
from tests.harness.pv_delta_values import _deltas, _energy, _rows

NoiseLevels = _MODULES["calculation"].NoiseLevels

PV1, PV2, GRID, CHARGE = "sensor.pv1", "sensor.pv2", "sensor.grid_in", "sensor.charge"
EFF1, EFF2 = _history._effy_entity_id(PV1), _history._effy_entity_id(PV2)
SHARE = _const.PV_SHARE_ENTITY_ID
SWITCH = _const.CONF_PV_NOISE_DEDUCTION
LEVELS = {PV1: NoiseLevels(gate=17.0, offset=12.0)}  # PV2 has no levels yet
FIRST, LAST = _ts(9, 0), _ts(13, 25)

# slot kind -> (PV1, PV2, grid, charge) in W: a string at its noise ceiling (A), real power
# above the gate (B) and a string at 60 W with the output short of it (C)
_KINDS = {
    0: (15.0, 50.0, 100.0, 150.0),
    1: (100.0, 50.0, 100.0, 238.0),
    2: (60.0, 0.0, 100.0, 140.0),
}
# what the waterfall gives per kind: (effective PV1, effective PV2, loss) without the deduction
# and with it (PV1 is then 0 W, 88 W or 48 W)
_OFF = {0: (10.0, 45.0, 15.0), 1: (96.0, 46.0, 12.0), 2: (50.0, 0.0, 20.0)}
_ON = {0: (0.0, 50.0, 0.0), 1: (88.0, 50.0, 0.0), 2: (44.0, 0.0, 8.0)}


def _slots() -> list[datetime]:
    slots, slot = [], FIRST
    while slot <= LAST:
        slots.append(slot)
        slot += timedelta(minutes=5)
    return slots


def _world() -> Any:
    means = {
        sensor: {s: _KINDS[i % 3][column] for i, s in enumerate(_slots())}
        for column, sensor in enumerate((PV1, PV2, GRID, CHARGE))
    }
    return _power_world(**means)


def _entry(on: bool) -> dict[str, Any]:
    return {**_options([PV1, PV2], [CHARGE], bms=[GRID]), SWITCH: on}


def _expected(table: dict[int, tuple[float, float, float]], column: int) -> dict[datetime, float]:
    return {s: table[i % 3][column] for i, s in enumerate(_slots())}


def _losses(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The total loss of every waterfall call, in call order (the slots, ascending)."""
    calls: list[float] = []
    real = _history.distribute_loss

    def spy(inputs: Any, outputs: Any) -> Any:
        result = real(inputs, outputs)
        calls.append(result.total_loss_w)
        return result

    patch_history(monkeypatch, "distribute_loss", spy)
    return calls


AT = _ts(13, 30, 5)


class TestTheSlotLoop:
    async def test_with_the_switch_off_the_levels_change_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = _world()
        _install(monkeypatch, world)
        losses = _losses(monkeypatch)
        without = await _run_full_recalc(world, _entry(False), AT)
        with_levels = await _run_full_recalc(world, _entry(False), AT, noise=LEVELS)
        assert with_levels == without
        assert without[EFF1] == pytest.approx(_expected(_OFF, 0))
        assert without[EFF2] == pytest.approx(_expected(_OFF, 1))
        assert losses[: len(_slots())] == pytest.approx(
            [_OFF[i % 3][2] for i in range(len(_slots()))]
        )

    async def test_with_the_switch_on_each_string_is_gated_and_deducted_before_the_waterfall(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = _world()
        _install(monkeypatch, world)
        losses = _losses(monkeypatch)
        result = await _run_full_recalc(world, _entry(True), AT, noise=LEVELS)
        assert result[EFF1] == pytest.approx(_expected(_ON, 0))
        assert result[EFF2] == pytest.approx(_expected(_ON, 1))  # no levels: used as it is
        assert losses == pytest.approx([_ON[i % 3][2] for i in range(len(_slots()))])

    async def test_the_combined_pv_series_and_the_share_follow_the_effective_values(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = _world()
        _install(monkeypatch, world)
        result = await _run_full_recalc(world, _entry(True), AT, noise=LEVELS)
        assert result[_const.PV_SUM_ENTITY_ID] == pytest.approx(
            {s: _ON[i % 3][0] + _ON[i % 3][1] for i, s in enumerate(_slots())}
        )
        grid = {0: 100.0, 1: 100.0, 2: 96.0}  # the grid input's effective value of the kind
        pv = {kind: _ON[kind][0] + _ON[kind][1] for kind in _ON}
        assert result[SHARE] == pytest.approx(
            {s: 100 * pv[i % 3] / (pv[i % 3] + grid[i % 3]) for i, s in enumerate(_slots())}
        )

    async def test_the_switch_on_without_levels_is_the_switch_off(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = _world()
        _install(monkeypatch, world)
        off = await _run_full_recalc(world, _entry(False), AT)
        assert await _run_full_recalc(world, _entry(True), AT) == off
        assert await _run_full_recalc(world, _entry(True), AT, noise={}) == off

    async def test_the_derived_and_smoothed_series_stay_raw(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = _world()
        _install(monkeypatch, world)
        off = await _run_full_recalc(world, _entry(False), AT)
        on = await _run_full_recalc(world, _entry(True), AT, noise=LEVELS)
        smoothed = _history._effy_smoothed_entity_id(PV1)
        assert on[smoothed] == off[smoothed]
        assert on[smoothed] == pytest.approx({s: _KINDS[i % 3][0] for i, s in enumerate(_slots())})


class TestTheSlotJobEqualsTheFullRecalculation:
    @pytest.mark.parametrize("on", [False, True])
    async def test_the_same_rows_for_the_same_readings(
        self, monkeypatch: pytest.MonkeyPatch, on: bool
    ) -> None:
        world = _world()
        _install(monkeypatch, world)
        options = _entry(on)
        timer = await _run_timer_cycles(world, options, _ts(10, 0, 5), AT, noise=LEVELS)
        full = await _run_full_recalc(world, options, AT, noise=LEVELS)
        assert EFF1 in timer
        assert _equivalent(timer, full, _ts(10, 0), LAST)
        expected = _expected(_ON if on else _OFF, 0)
        assert {s: v for s, v in timer[EFF1].items() if s >= _ts(10, 0)} == pytest.approx(
            {s: v for s, v in expected.items() if s >= _ts(10, 0)}
        )


class TestTheHourRewrite:
    HOUR = _ts(11, 0)

    async def test_the_share_of_the_hour_is_the_one_of_the_noise_deducted_values(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slots = [self.HOUR + timedelta(minutes=5 * i) for i in range(12)]
        first = [i < 6 for i in range(12)]
        # PV1 100 W (88 W deducted) beside a 100 W grid input, then no PV beside 400 W of grid
        world = _power_world(
            **{
                PV1: {s: 100.0 if f else 0.0 for s, f in zip(slots, first, strict=True)},
                GRID: {s: 100.0 if f else 400.0 for s, f in zip(slots, first, strict=True)},
                CHARGE: {s: 188.0 if f else 400.0 for s, f in zip(slots, first, strict=True)},
            }
        )
        world.units[SHARE] = "%"
        world.power_means[SHARE] = {s: 0.0 for s in slots}
        _install(monkeypatch, world)
        written: list[dict[str, dict[str, Any]]] = []

        async def write(_hass: Any, per_sensor: dict[str, dict[str, Any]], **_kw: Any) -> int:
            written.append({sid: dict(info) for sid, info in per_sensor.items()})
            return 0

        monkeypatch.setattr(_history.writer, "_write_recorder_statistics", write)
        options = {**_options([PV1], [CHARGE], bms=[GRID]), SWITCH: True}

        await _history.async_rewrite_hourly(
            object(), {SHARE: "%"}, self.HOUR, entry_options=options, noise=LEVELS
        )

        info = written[0][SHARE]
        rows = _history.writer._hourly_rows(info["slot_values"], info["weights"])
        assert rows[self.HOUR][0] == pytest.approx(100 * 6 * 88 / (6 * 188 + 6 * 400))


def _stored_world(monkeypatch: pytest.MonkeyPatch) -> StoredRecorder:
    """The power world over a recorder that keeps what is written, as ``test_pv_delta_values``."""
    world = _world()
    _install(monkeypatch, world)
    recorder = StoredRecorder()
    _install_ha_api(monkeypatch, recorder)
    patch_get_recorder(monkeypatch, lambda _hass: recorder)
    monkeypatch.setattr(_history.writer, "_write_recorder_statistics", REAL_WRITE)
    monkeypatch.setattr(
        _reads,
        "_get_statistics_units",
        lambda hass, ids: {**world.units, **REAL_UNITS(hass, list(ids))},
    )
    _FrozenDatetime.frozen = AT
    return recorder


class TestThePvDelta:
    async def test_slots_written_from_the_switch_on_book_their_own_energy_and_no_correction(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        recorder = _stored_world(monkeypatch)
        result = await _history.async_recalculate_history(object(), _entry(True), noise=LEVELS)
        deltas = _deltas(result)
        assert deltas is not None
        rows = _rows(recorder, EFF1)
        assert rows[_ts(9, 0)] == 0.0 and rows[_ts(9, 5)] == pytest.approx(88.0)  # noise-deducted
        assert deltas[PV1][0] == pytest.approx(_energy(rows, {}))  # nothing stored to correct
        assert deltas[PV1][0] > 0

    async def test_recalculating_stored_raw_slots_books_one_negative_step(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        recorder = _stored_world(monkeypatch)
        await _history.async_recalculate_history(object(), _entry(False), noise=LEVELS)
        before = _rows(recorder, EFF1)
        assert before[_ts(9, 0)] == pytest.approx(10.0)  # the raw waterfall

        result = await _history.async_recalculate_history(object(), _entry(True), noise=LEVELS)

        deltas = _deltas(result)
        assert deltas is not None
        after = _rows(recorder, EFF1)
        assert after != before
        assert deltas[PV1][0] == pytest.approx(_energy(after, before))
        assert deltas[PV1][0] < 0
        again = _deltas(
            await _history.async_recalculate_history(object(), _entry(True), noise=LEVELS)
        )
        assert again is not None and again[PV1][0] == 0.0  # booked once
