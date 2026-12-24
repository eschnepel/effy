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
from tests.harness.history_recent_equivalence import _history
from tests.harness.history_write_only_changed import REAL_WRITE, StoredRecorder, _install_ha_api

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


# The past (TASK-0056): window start = the recorder's retention (10 days here) before the last
# completed slot, 2026-12-06 12:00; the slot of NOW (12:00) is open and left to the live job.
WINDOW_START = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
LAST_SETTLED = datetime(2026, 12, 16, 11, 55, tzinfo=UTC)
BEFORE = WINDOW_START - timedelta(hours=1)  # the recorder gives the state held at the start


class _Past:
    """The rows and the options of every write of a push, and what it was asked to do."""

    def __init__(self) -> None:
        self.writes: list[tuple[dict[str, Any], dict[str, Any]]] = []


def _rig_past(monkeypatch: pytest.MonkeyPatch) -> tuple[FakeStorage, _Past]:
    storage = FakeStorage(FakeClock(NOW))
    storage.units = {PV_A: "W", PV_B: "W"}
    past = _Past()

    async def write(hass: Any, store: Any, series: dict[str, Any], **options: Any) -> int:
        past.writes.append(({sid: dict(info) for sid, info in series.items()}, options))
        return sum(len(info["slot_values"]) for info in series.values())

    monkeypatch.setattr(_history, "_write_and_forget", write)
    return storage, past


async def _push(
    storage: FakeStorage,
    levels: dict[str, Any] | None = None,
    pv: tuple[str, ...] = (PV_A, PV_B),
    *,
    force: bool = False,
    **options: Any,
) -> int:
    count: int = await _history.async_push_noise_deducted_history(
        object(),
        {**role_options(pv, [], ["sensor.export"]), **options},
        levels or {},
        NOW,
        storage=storage,
        force=force,
    )
    return count


class TestThePastSeries:
    async def test_the_raw_states_of_the_window_are_gated_deducted_and_written_as_a_one_time_write(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        storage, past = _rig_past(monkeypatch)
        storage.add_state(PV_A, WINDOW_START - timedelta(hours=1), "9")
        storage.add_state(PV_A, WINDOW_START + timedelta(hours=1), "30")
        storage.add_state(PV_B, WINDOW_START + timedelta(hours=1, minutes=2.5), "30")
        levels = {PV_A: NoiseLevels(17.0, 12.5), PV_B: NoiseLevels(10.0, 7.8)}

        written = await _push(storage, levels)

        [(series, options)] = past.writes
        assert set(series) == {ID_A, ID_B}  # nothing else is touched
        assert options == {"include_long_term": True}
        a = dict(series[ID_A]["slot_values"])
        assert min(a) == WINDOW_START and max(a) == LAST_SETTLED
        assert a[WINDOW_START] == 0.0
        assert a[WINDOW_START + timedelta(hours=1)] == pytest.approx(17.5)
        b = dict(series[ID_B]["slot_values"])
        assert min(b) == WINDOW_START + timedelta(hours=1)  # no state before: no row
        assert b[WINDOW_START + timedelta(hours=1)] == pytest.approx(22.2)  # the 2.5 min held
        assert series[ID_A]["unit"] == "W"
        assert series[ID_A]["settled_before"] == datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
        assert written == len(a) + len(b)

    async def test_the_rows_are_the_slot_means_of_the_function_the_live_job_uses(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        storage, past = _rig_past(monkeypatch)
        states = [
            (BEFORE, "30"),
            (WINDOW_START + timedelta(minutes=7), "17"),
            (WINDOW_START + timedelta(minutes=9), "0"),
        ]
        for ts, state in states:
            storage.add_state(PV_A, ts, state)
        await _push(storage, {PV_A: LEVELS}, pv=(PV_A,))
        # the recorder hands over the state held at the start, stamped with it
        held = [(WINDOW_START, "30"), *states[1:]]
        expected = _calc.noise_deducted_slot_means(
            held, LEVELS, WINDOW_START, datetime(2026, 12, 16, 12, 0, tzinfo=UTC), 5
        )
        [(series, _options)] = past.writes
        assert dict(series[ID_A]["slot_values"]) == {
            slot: mean for slot, mean in expected.items() if slot <= LAST_SETTLED
        }

    @pytest.mark.parametrize(
        ("days", "start"), [(3, datetime(2026, 12, 13, 12, 0, tzinfo=UTC)), (28, WINDOW_START)]
    )
    async def test_nothing_before_the_history_days_or_the_recorders_retention_is_read(
        self, monkeypatch: pytest.MonkeyPatch, days: int, start: datetime
    ) -> None:
        storage, _past = _rig_past(monkeypatch)
        storage.add_state(PV_A, NOW - timedelta(days=20), "30")
        await _push(storage, {PV_A: LEVELS}, pv=(PV_A,), max_history_days=days)
        [(_name, _eid, read_start, read_end)] = [c for c in storage.calls if c[0] == "raw_states"]
        assert read_start == start and read_end == datetime(2026, 12, 16, 12, 0, tzinfo=UTC)

    async def test_the_start_is_a_whole_hour_so_that_no_hour_is_averaged_from_part_of_its_slots(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        storage, _past = _rig_past(monkeypatch)
        storage.retention = 10
        storage.add_state(PV_A, NOW - timedelta(days=20), "30")
        late = NOW.replace(minute=32)  # the last completed slot is 12:30, ten days before 12:30
        count = await _history.async_push_noise_deducted_history(
            object(),
            role_options((PV_A,), [], ["sensor.export"]),
            {PV_A: LEVELS},
            late,
            storage=storage,
        )
        assert count > 0
        [(_n, _e, read_start, _end)] = [c for c in storage.calls if c[0] == "raw_states"]
        assert read_start == datetime(2026, 12, 6, 13, 0, tzinfo=UTC)

    async def test_a_window_without_a_whole_hour_reads_and_writes_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        storage, past = _rig_past(monkeypatch)
        storage.add_state(PV_A, NOW - timedelta(days=1), "30")
        assert await _push(storage, {PV_A: LEVELS}, pv=(PV_A,), max_history_days=0) == 0
        assert past.writes == []
        assert not [c for c in storage.calls if c[0] in ("raw_states", "statistics")]

    async def test_a_series_that_already_covers_the_window_is_used_and_nothing_more_is_read(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        storage, past = _rig_past(monkeypatch)
        storage.add_row(ID_A, WINDOW_START, 4.0)
        storage.add_row(ID_B, WINDOW_START + timedelta(minutes=30), 4.0)
        storage.add_state(PV_A, BEFORE, "30")
        storage.add_state(PV_B, BEFORE, "30")
        assert await _push(storage, {PV_A: LEVELS, PV_B: LEVELS}) == 0
        assert past.writes == []
        assert [c for c in storage.calls if c[0] == "raw_states"] == []

    async def test_only_the_input_whose_series_does_not_cover_the_window_is_read(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        storage, past = _rig_past(monkeypatch)
        storage.add_row(ID_A, WINDOW_START, 4.0)
        storage.add_row(ID_B, WINDOW_START + timedelta(days=3), 4.0)  # since the install
        storage.add_state(PV_A, BEFORE, "30")
        storage.add_state(PV_B, BEFORE, "30")
        await _push(storage, {PV_A: LEVELS, PV_B: LEVELS})
        assert [c[1] for c in storage.calls if c[0] == "raw_states"] == [PV_B]
        assert set(past.writes[0][0]) == {ID_B}

    async def test_a_forced_push_writes_the_window_again_whatever_is_stored(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        storage, past = _rig_past(monkeypatch)
        storage.add_row(ID_A, WINDOW_START, 4.0)
        storage.add_state(PV_A, BEFORE, "30")
        await _push(storage, {PV_A: LEVELS}, pv=(PV_A,), force=True)
        assert set(past.writes[0][0]) == {ID_A}
        assert [c for c in storage.calls if c[0] == "statistics"] == []

    async def test_an_energy_counter_an_input_with_no_state_and_no_input_have_no_series(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        storage, past = _rig_past(monkeypatch)
        storage.state_classes[PV_B] = "total_increasing"
        storage.live_units[PV_B] = "kWh"
        storage.units[PV_B] = "kWh"
        storage.add_state(PV_B, BEFORE, "12")
        assert await _push(storage) == 0  # PV_A has no state at all
        assert past.writes == []
        storage.calls.clear()
        assert await _push(storage, pv=()) == 0
        assert storage.calls == []

    async def test_an_input_without_levels_has_its_source_reading(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        storage, past = _rig_past(monkeypatch)
        storage.add_state(PV_A, BEFORE, "9")
        await _push(storage, {}, pv=(PV_A,))
        assert dict(past.writes[0][0][ID_A]["slot_values"])[WINDOW_START] == 9.0


class _StoredStorage(FakeStorage):
    """A storage whose ``unchanged_rows`` compares with the rows the recorder was given."""

    recorder: StoredRecorder

    async def unchanged_rows(
        self,
        statistic_id: str,
        unit: str,
        short: list[tuple[datetime, float]],
        hourly: dict[datetime, tuple[float, float]],
        notes: dict[str, str] | None = None,
    ) -> dict[str, frozenset[datetime]]:
        stored_short, stored_hourly = (
            self.recorder.short(statistic_id),
            self.recorder.hourly(statistic_id),
        )
        return {
            "short": frozenset(ts for ts, v in short if stored_short.get(ts, {}).get("mean") == v),
            "hourly": frozenset(
                ts
                for ts, (mean, _s) in hourly.items()
                if stored_hourly.get(ts, {}).get("mean") == mean
            ),
        }


class TestTheOneTimeWrite:
    def _rig(self, monkeypatch: pytest.MonkeyPatch) -> tuple[_StoredStorage, StoredRecorder]:
        recorder = StoredRecorder()
        _install_ha_api(monkeypatch, recorder)
        monkeypatch.setattr(_history, "get_recorder", lambda _hass: recorder)
        monkeypatch.setattr(_history, "_write_recorder_statistics", REAL_WRITE)
        storage = _StoredStorage(FakeClock(NOW))
        storage.recorder = recorder
        storage.units = {PV_A: "W"}
        storage.add_state(PV_A, BEFORE, "30")
        storage.add_state(PV_A, WINDOW_START + timedelta(days=4, minutes=2.5), "5")
        return storage, recorder

    async def test_the_short_term_and_the_hourly_rows_of_the_window_are_written(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        storage, recorder = self._rig(monkeypatch)
        written = await _push(storage, {PV_A: LEVELS}, pv=(PV_A,))
        short, hourly = recorder.short(ID_A), recorder.hourly(ID_A)
        assert written == len(short) == 10 * 288  # to 11:55; the open slot is left out
        assert short[WINDOW_START]["mean"] == pytest.approx(17.5)
        assert hourly[WINDOW_START]["mean"] == pytest.approx(17.5)
        assert max(hourly) == datetime(2026, 12, 16, 11, 0, tzinfo=UTC)
        assert set(recorder.units) == {ID_A}  # no other series is written

    async def test_rows_already_stored_and_equal_are_not_written_again(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        storage, recorder = self._rig(monkeypatch)
        await _push(storage, {PV_A: LEVELS}, pv=(PV_A,))
        before = {key: dict(row) for key, row in recorder.rows.items()}
        recorder.imports.clear()
        assert await _push(storage, {PV_A: LEVELS}, pv=(PV_A,), force=True) == 0
        assert recorder.imports == [] and recorder.rows == before

    async def test_a_row_that_differs_is_written_and_the_others_are_not(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        storage, recorder = self._rig(monkeypatch)
        await _push(storage, {PV_A: LEVELS}, pv=(PV_A,))
        recorder.imports.clear()
        slot = WINDOW_START + timedelta(days=2)
        recorder.rows[("5minute", ID_A, slot)]["mean"] = 99.0
        assert await _push(storage, {PV_A: LEVELS}, pv=(PV_A,), force=True) == 1
        assert recorder.short(ID_A)[slot]["mean"] == pytest.approx(17.5)
