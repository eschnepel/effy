"""TASK-0055 — the live noise-deducted series of a PV input (ADR-030 decisions 4 and 7).

The pure slot means on ``calculation.py``, the write on ``history.async_update_noise_deducted``
against the faked recorder of ``tests.support``, the slot job on the real coordinator in
``test_coordinator_noise_deducted.py`` and the entity in ``test_noise_deducted_sensor.py``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from tests.support import FakeClock, FakeStorage, role_options
from tests.test_history_recent_equivalence import _history

# The pure functions live in the private calculation module history.py loaded.
_calc = SimpleNamespace(**_history.drain_feed.__globals__)
NoiseLevels = _calc.NoiseLevels

UTC = timezone.utc
SLOT = timedelta(minutes=5)
START = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
LEVELS = NoiseLevels(gate=17.0, offset=12.5)


def _at(minutes: float) -> datetime:
    return START + timedelta(minutes=minutes)


def _means(
    states: list[tuple[datetime, str]],
    levels: Any = LEVELS,
    end: datetime | None = None,
) -> dict[datetime, float]:
    result: dict[datetime, float] = _calc.noise_deducted_slot_means(
        states, levels, START, end or _at(10), 5
    )
    return result


class TestSlotMeans:
    @pytest.mark.parametrize(("reading", "expected"), [("9", 0.0), ("17", 0.0), ("30", 17.5)])
    def test_a_steady_reading_at_or_below_the_gate_is_0_and_above_it_less_the_offset(
        self, reading: str, expected: float
    ) -> None:
        means = _means([(START, reading)])
        assert means == {START: pytest.approx(expected), _at(5): pytest.approx(expected)}

    def test_every_reading_is_gated_before_the_slot_is_averaged_time_weighted(self) -> None:
        # 2 min at 30 W (17.5 deducted), 3 min toggling at the ceiling (0), not the 5-min mean
        states = [(START, "30"), (_at(2), "17"), (_at(3), "0"), (_at(4), "17")]
        means = _means(states, end=_at(5))
        assert means == {START: pytest.approx(17.5 * 2 / 5)}

    def test_a_string_toggling_between_0_and_its_ceiling_is_0_though_its_raw_mean_is_not(
        self,
    ) -> None:
        states = [(_at(i), "0" if i % 2 else "17") for i in range(5)]
        assert _means(states, end=_at(5)) == {START: 0.0}

    def test_an_input_without_levels_gives_its_source_mean(self) -> None:
        states = [(START, "30"), (_at(2), "10")]
        assert _means(states, None, end=_at(5)) == {START: pytest.approx((30 * 2 + 10 * 3) / 5)}

    def test_a_state_carries_across_the_slots_until_the_next_change(self) -> None:
        means = _means([(START, "30"), (_at(7.5), "5")], end=_at(10))
        assert means == {START: pytest.approx(17.5), _at(5): pytest.approx(17.5 * 2.5 / 5)}

    def test_time_without_a_number_has_no_weight_and_a_slot_with_none_has_no_row(self) -> None:
        states = [(START, "30"), (_at(1), "unavailable"), (_at(5), "30")]
        means = _means(states, end=_at(10))
        assert means == {START: pytest.approx(17.5), _at(5): pytest.approx(17.5)}
        only_gap = [(START, "unavailable"), (_at(5), "30")]
        assert _means(only_gap, end=_at(10)) == {_at(5): pytest.approx(17.5)}

    @pytest.mark.parametrize("state", ["nan", "inf", "unknown", ""])
    def test_a_state_that_is_not_a_finite_number_counts_as_none(self, state: str) -> None:
        assert _means([(START, state)]) == {}

    def test_no_states_gives_no_rows(self) -> None:
        assert _means([]) == {}

    def test_a_first_state_after_the_start_leaves_the_head_of_the_slot_unweighted(self) -> None:
        assert _means([(_at(2.5), "30")], end=_at(5)) == {START: pytest.approx(17.5)}

    def test_only_slots_in_the_range_get_a_row(self) -> None:
        states = [(_at(-5), "30"), (_at(12), "30")]
        assert sorted(_means(states, end=_at(10))) == [START, _at(5)]


NOW = datetime(2026, 12, 16, 12, 2, 30, tzinfo=UTC)  # the slot 12:00 is open
PV_A, PV_B = "sensor.pv_a", "sensor.pv_b"
ID_A, ID_B = "sensor.effy_pv_a_noise_deducted", "sensor.effy_pv_b_noise_deducted"


def _rig(monkeypatch: pytest.MonkeyPatch) -> tuple[FakeStorage, list[dict[str, Any]]]:
    """A recorder with two PV strings and the series the writer was handed, per call."""
    storage = FakeStorage(FakeClock(NOW))
    storage.units = {PV_A: "W", PV_B: "W"}
    written: list[dict[str, Any]] = []

    async def write(hass: Any, store: Any, series: dict[str, Any], **options: Any) -> int:
        written.append({sid: dict(info) for sid, info in series.items()})
        assert options == {"include_long_term": False}  # the hour is rewritten by the slot job
        return sum(len(info["slot_values"]) for info in series.values())

    monkeypatch.setattr(_history, "_write_and_forget", write)
    return storage, written


async def _update(
    storage: FakeStorage,
    levels: dict[str, Any] | None = None,
    pv: tuple[str, ...] = (PV_A, PV_B),
    now: datetime = NOW,
) -> dict[str, tuple[float, str]]:
    result: dict[str, tuple[float, str]] = await _history.async_update_noise_deducted(
        object(), role_options(pv, [], ["sensor.export"]), levels or {}, now, storage=storage
    )
    return result


class TestWriteOfTheLiveSlots:
    async def test_the_completed_slots_are_written_gated_and_deducted_per_input(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        storage, written = _rig(monkeypatch)
        slot = datetime(2026, 12, 16, 11, 55, tzinfo=UTC)
        storage.add_state(PV_A, slot - timedelta(minutes=30), "9")  # at the gate: 0
        storage.add_state(PV_A, slot, "30")
        storage.add_state(PV_B, slot - timedelta(minutes=30), "30")
        levels = {PV_A: NoiseLevels(17.0, 12.5), PV_B: NoiseLevels(10.0, 7.8)}

        last = await _update(storage, levels)

        [series] = written
        assert set(series) == {ID_A, ID_B}
        a = dict(series[ID_A]["slot_values"])
        assert a[slot - SLOT] == 0.0 and a[slot] == pytest.approx(17.5)
        assert dict(series[ID_B]["slot_values"])[slot] == pytest.approx(22.2)
        assert series[ID_A]["unit"] == "W"
        assert max(dict(series[ID_A]["slot_values"])) == slot  # the open slot has no row
        assert last[ID_A][0] == pytest.approx(17.5) and last[ID_A][1] == "W"
        assert last[ID_B][0] == pytest.approx(22.2) and last[ID_B][1] == "W"
        assert set(last) == {ID_A, ID_B}

    async def test_an_input_without_levels_has_its_source_reading(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        storage, written = _rig(monkeypatch)
        storage.add_state(PV_A, NOW - timedelta(hours=1), "9")
        last = await _update(storage, {}, pv=(PV_A,))
        assert last == {ID_A: (9.0, "W")}
        assert set(written[0]) == {ID_A}

    async def test_the_means_come_from_the_raw_states_not_from_the_recorders_statistics(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        storage, _written = _rig(monkeypatch)
        storage.add_state(PV_A, NOW - timedelta(hours=1), "30")
        await _update(storage, {PV_A: LEVELS}, pv=(PV_A,))
        reads = {call[0] for call in storage.calls}
        assert "raw_states" in reads and "statistics" not in reads

    async def test_the_unit_is_the_one_the_statistics_are_stored_in(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        storage, _written = _rig(monkeypatch)
        storage.units[PV_A] = "kW"
        storage.add_state(PV_A, NOW - timedelta(hours=1), "0.03")
        last = await _update(storage, {PV_A: NoiseLevels(0.017, 0.0125)}, pv=(PV_A,))
        assert last[ID_A][0] == pytest.approx(0.0175) and last[ID_A][1] == "kW"

    async def test_an_input_with_no_state_and_an_energy_counter_have_no_series(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        storage, written = _rig(monkeypatch)
        storage.state_classes[PV_B] = "total_increasing"
        storage.live_units[PV_B] = "kWh"
        storage.units[PV_B] = "kWh"
        storage.add_state(PV_B, NOW - timedelta(hours=1), "12")
        assert await _update(storage) == {}  # PV_A has no state at all
        assert written == []

    async def test_without_a_pv_input_nothing_is_read(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        storage, written = _rig(monkeypatch)
        assert await _update(storage, pv=()) == {}
        assert storage.calls == [] and written == []

    async def test_rows_that_are_stored_as_they_are_are_not_written_again(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        storage, written = _rig(monkeypatch)
        storage.add_state(PV_A, NOW - timedelta(hours=1), "30")
        await _update(storage, {PV_A: LEVELS}, pv=(PV_A,))
        marked = written[0][ID_A]
        assert marked["unchanged_short"] == frozenset()  # ADR-024: the stored rows were compared
        assert ("unchanged_rows", ID_A, "W", 4, 0) in storage.calls
