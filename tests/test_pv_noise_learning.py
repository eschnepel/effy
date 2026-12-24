"""TASK-0054 — learn and keep the noise levels per config entry (ADR-030 decisions 2 and 3).

The pure rules (which slots a PV input's rows count in, when the window is full, when the daily
refit is due, what is stored) are tested on ``calculation.py``; the read of the recorder's
``max`` and ``mean`` on ``history.async_learn_noise_levels`` against the faked recorder of
``tests.support``; the daily refit, the freeze and the restore on the real coordinator in
``test_coordinator_noise_levels.py``.
"""

from __future__ import annotations

import gzip
import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.support import FakeClock, FakeStorage, role_options
from tests.harness.history_recent_equivalence import _history

# The pure functions live in the private calculation module history.py loaded.
_calc = SimpleNamespace(**_history.drain_feed.__globals__)
NoiseLearned = _calc.NoiseLearned
NoiseLevels = _calc.NoiseLevels

UTC = timezone.utc
SLOT = timedelta(minutes=5)
NOW = datetime(2026, 12, 16, 12, 0, 30, tzinfo=UTC)
END = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)  # the end of the last completed slot
TODAY = date(2026, 12, 16)


def _row(start: datetime, maximum: float | None, mean: float | None) -> dict[str, Any]:
    return {"start": start, "max": maximum, "mean": mean}


class TestInputSlots:
    A = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)

    def test_only_silent_slots_with_a_max_and_a_mean_count(self) -> None:
        rows = [
            _row(self.A, 17.0, 12.0),
            _row(self.A + SLOT, 30.0, 25.0),  # not silent
            _row(self.A + 2 * SLOT, None, 5.0),  # no maximum
            _row(self.A + 3 * SLOT, 9.0, None),  # no mean
            _row(self.A + 4 * SLOT, 0.0, 0.0),  # asleep: kept, noise_levels drops it
        ]
        silent = {self.A, self.A + 2 * SLOT, self.A + 3 * SLOT, self.A + 4 * SLOT}
        assert _calc.noise_input_slots(silent, rows) == [(17.0, 12.0), (0.0, 0.0)]

    def test_a_row_without_the_max_key_is_no_reading(self) -> None:
        assert _calc.noise_input_slots({self.A}, [{"start": self.A, "mean": 4.0}]) == []


class TestWindowComplete:
    START = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)

    @pytest.mark.parametrize(
        ("offset", "expected"),
        [
            (timedelta(0), True),
            (timedelta(minutes=5), True),
            (timedelta(hours=1), True),
            (timedelta(hours=1, minutes=5), False),
            (timedelta(days=3), False),
        ],
    )
    def test_the_oldest_row_must_reach_back_to_the_window_start(
        self, offset: timedelta, expected: bool
    ) -> None:
        assert _calc.noise_window_complete(self.START + offset, self.START) is expected

    def test_no_row_at_all_is_not_complete(self) -> None:
        assert _calc.noise_window_complete(None, self.START) is False


class TestRefitDue:
    LEARNED = NoiseLearned(
        levels={"sensor.pv": NoiseLevels(17.0, 12.0)}, discovered=date(2026, 12, 15)
    )

    def test_never_discovered_is_due(self) -> None:
        assert _calc.noise_refit_due(NoiseLearned(), False, TODAY) is True

    def test_once_a_day_with_the_switch_off(self) -> None:
        assert _calc.noise_refit_due(self.LEARNED, False, TODAY) is True
        today = NoiseLearned(levels=self.LEARNED.levels, discovered=TODAY)
        assert _calc.noise_refit_due(today, False, TODAY) is False

    def test_a_full_window_stops_the_daily_refit(self) -> None:
        full = NoiseLearned(levels=self.LEARNED.levels, discovered=date(2026, 12, 1), complete=True)
        assert _calc.noise_refit_due(full, False, TODAY) is False

    def test_the_switch_on_freezes_the_levels_at_any_fill_level(self) -> None:
        assert _calc.noise_refit_due(self.LEARNED, True, TODAY) is False
        assert _calc.noise_refit_due(self.LEARNED, True, TODAY, ["sensor.pv"]) is False

    @pytest.mark.parametrize("switch_on", [False, True])
    def test_an_input_without_levels_is_due_once_a_day_even_when_frozen(
        self, switch_on: bool
    ) -> None:
        full = replace(self.LEARNED, complete=True)
        assert _calc.noise_refit_due(NoiseLearned(), switch_on, TODAY, ["sensor.pv"]) is True
        assert _calc.noise_refit_due(full, switch_on, TODAY, ["sensor.pv", "sensor.new"]) is True
        tried = replace(full, discovered=TODAY)
        assert _calc.noise_refit_due(tried, switch_on, TODAY, ["sensor.new"]) is False


class TestKilowattInput:
    def test_the_gate_of_a_kilowatt_input_is_binned_in_watts(self) -> None:
        levels = _calc.noise_levels([(0.016, 0.009)] * 3, scale=1000.0)
        assert levels == NoiseLevels(0.016, 0.009)
        assert levels.histogram[16] == 3
        assert _calc.noise_deducted(0.016, levels) == 0.0
        assert _calc.noise_deducted(0.8, levels) == pytest.approx(0.791)

    def test_a_scaled_maximum_on_a_bin_edge_stays_in_its_bin(self) -> None:
        # 0.057 * 1000 is 57.00000000000001
        assert _calc.noise_levels([(0.057, 0.03)], scale=1000.0).gate == 0.057


class TestStoredData:
    def test_the_levels_and_the_date_round_trip(self) -> None:
        learned = NoiseLearned(
            levels={"sensor.a": NoiseLevels(17.0, 12.5), "sensor.b": NoiseLevels(10.0, 7.8)},
            discovered=TODAY,
            complete=True,
        )
        data = _calc.noise_learned_to_data(learned)
        assert json.loads(json.dumps(data)) == data  # plain data, as an entry stores it
        assert _calc.noise_learned_from_data(data) == learned

    def test_the_histogram_of_the_gate_is_kept_with_the_levels(self) -> None:
        levels = _calc.noise_levels([(17.0, 12.0), (17.0, 13.0), (9.5, 7.0)])
        assert levels.histogram[17] == 2 and levels.histogram[10] == 1
        data = _calc.noise_learned_to_data(NoiseLearned(levels={"sensor.a": levels}))
        assert _calc.noise_learned_from_data(data).levels["sensor.a"].histogram == levels.histogram

    @pytest.mark.parametrize("histogram", [[1, 2], "x", [None] * 62])
    def test_a_histogram_that_cannot_be_read_is_empty_and_the_levels_stay(
        self, histogram: Any
    ) -> None:
        data = {"levels": {"sensor.a": {"gate": 1, "offset": 2, "histogram": histogram}}}
        assert _calc.noise_learned_from_data(data).levels["sensor.a"] == NoiseLevels(1.0, 2.0)
        assert _calc.noise_learned_from_data(data).levels["sensor.a"].histogram == ()

    @pytest.mark.parametrize(
        "data",
        [
            None,
            "x",
            {},
            {"discovered": "not a date", "levels": {"sensor.a": {"gate": 1, "offset": 2}}},
            {"discovered": "2026-12-16", "levels": {"sensor.a": {"gate": "x"}, "b": 3}},
        ],
    )
    def test_unusable_data_gives_what_can_be_read(self, data: Any) -> None:
        learned = _calc.noise_learned_from_data(data)
        assert learned.complete is False
        assert all(isinstance(v, NoiseLevels) for v in learned.levels.values())
        if not isinstance(data, dict) or data.get("discovered") != "2026-12-16":
            assert learned.discovered is None


PV_1, PV_2 = "sensor.pv_1", "sensor.pv_2"
GRID_IN, DISCHARGE = "sensor.grid_in", "sensor.discharge"
CHARGE, EXPORT = "sensor.charge", "sensor.export"
OPTIONS = role_options([PV_1, PV_2], [GRID_IN, DISCHARGE], [CHARGE, EXPORT], max_history_days=2)


def _put(
    storage: Any, statistic_id: str, start: datetime, mean: float, maximum: float | None = None
) -> None:
    row: dict[str, Any] = {"start": start, "mean": mean, "change": mean / 10}
    if maximum is not None:
        row["max"] = maximum
    visible = start + SLOT + timedelta(seconds=10)
    storage.rows.setdefault(statistic_id, {})[start] = (row, visible)


# What a slot is by its index: a silent slot of the string at 17 W (A), a silent slot at 25 W
# that is a heating burst (B), or a slot with a flow (the charge counter) and 40 W.
def _kind(start: datetime) -> str:
    position = int(start.timestamp() // 300) % 10
    return "A" if position < 2 else "B" if position < 6 else "busy"


def _storage(hours: int = 48, pv_2: tuple[float | None, float] = (0.0, 0.0)) -> Any:
    """The faked recorder with ``hours`` of 5-minute rows ending at ``END``."""
    storage = FakeStorage(FakeClock(NOW))
    for sid in (PV_1, PV_2, GRID_IN, DISCHARGE, CHARGE, EXPORT):
        storage.state_classes[sid] = "measurement"
    first = END - timedelta(hours=hours)
    for index in range(hours * 12):
        start = first + index * SLOT
        kind = _kind(start)
        pv_1 = {"A": (17.0, 12.0), "B": (25.0, 20.0), "busy": (40.0, 30.0)}[kind]
        _put(storage, PV_1, start, pv_1[1], pv_1[0])
        _put(storage, PV_2, start, pv_2[1], pv_2[0])
        for sid in (GRID_IN, DISCHARGE):
            _put(storage, _history._effy_smoothed_entity_id(sid), start, 0.0)
        _put(storage, CHARGE, start, 500.0 if kind == "busy" else 0.0)
        _put(storage, EXPORT, start, 0.0)
    return storage


@pytest.fixture
def standby_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The replay of the standby machine that finds the bursts: recorded, and it finds none."""
    calls: list[dict[str, Any]] = []

    async def update(
        hass: Any, options: Any, state: Any, now: Any, storage: Any = None, window: Any = None
    ) -> Any:
        calls.append({"state": state, "now": now, "window": window})
        return state

    monkeypatch.setattr(_history, "async_update_standby", update)
    return calls


def _bursts(monkeypatch: pytest.MonkeyPatch, kinds: str) -> None:
    first = END - timedelta(hours=48)
    slots = frozenset(
        start
        for start in (first + index * SLOT for index in range(48 * 12))
        if _kind(start) in kinds
    )
    monkeypatch.setattr(_history, "drain_burst_slots", lambda state: slots)


async def _learn(storage: Any, **kwargs: Any) -> Any:
    return await _history.async_learn_noise_levels(
        object(), OPTIONS, NOW, storage=storage, **kwargs
    )


class TestLearnFromTheRecorder:
    async def test_the_levels_come_from_the_awake_silent_slots_of_each_input(
        self, standby_calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _bursts(monkeypatch, "B")
        levels, _complete = await _learn(_storage())
        # slots with a flow (40 W) and the burst slots (25 W) do not count; the input that
        # never woke has no levels yet
        assert levels == {PV_1: NoiseLevels(17.0, 12.0), PV_2: None}

    async def test_without_the_burst_slots_the_bursts_would_set_the_gate(
        self, standby_calls: list[dict[str, Any]]
    ) -> None:
        levels, _complete = await _learn(_storage())
        assert levels[PV_1] == NoiseLevels(25.0, pytest.approx(12.0))

    async def test_the_standby_replay_that_finds_the_bursts_starts_empty_over_the_window(
        self, standby_calls: list[dict[str, Any]]
    ) -> None:
        await _learn(_storage(), reference=12.5)
        [call] = standby_calls
        assert call["state"] == _calc.DrainState(reference=12.5)
        assert call["window"] == timedelta(days=2)
        assert call["now"] == NOW

    async def test_no_minimum_number_of_readings(
        self, standby_calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _bursts(monkeypatch, "B")
        storage = _storage(hours=1)  # twelve slots, no burst slot among the silent ones
        levels, _complete = await _learn(storage)
        assert levels[PV_1] == NoiseLevels(17.0, 12.0)

    async def test_the_offset_is_the_percentile_of_the_options(
        self, standby_calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _bursts(monkeypatch, "B")
        storage = _storage()
        first = END - timedelta(hours=48)
        for index in range(48 * 12):  # half of the A slots are cooler
            start = first + index * SLOT
            if _kind(start) == "A" and start.minute % 10 == 0:
                _put(storage, PV_1, start, 8.0, 17.0)
        low, _ = await _learn(storage)
        assert low[PV_1] == NoiseLevels(17.0, 8.0)  # p20, the default: in the cool half
        options = {**OPTIONS, "noise_offset_percentile": 100}
        high, _ = await _history.async_learn_noise_levels(object(), options, NOW, storage=storage)
        assert high[PV_1] == NoiseLevels(17.0, 12.0)

    async def test_rows_without_a_maximum_give_no_levels(
        self, standby_calls: list[dict[str, Any]]
    ) -> None:
        storage = _storage()
        for index in range(48 * 12):
            _put(storage, PV_1, END - timedelta(hours=48) + index * SLOT, 12.0)
        levels, _complete = await _learn(storage)
        assert levels[PV_1] is None


class TestWindowFill:
    async def test_the_window_is_complete_when_the_recorder_reaches_back_to_the_history_days(
        self, standby_calls: list[dict[str, Any]]
    ) -> None:
        _levels, complete = await _learn(_storage(hours=48))
        assert complete is True

    async def test_fewer_days_than_the_history_days_is_not_complete(
        self, standby_calls: list[dict[str, Any]]
    ) -> None:
        levels, complete = await _learn(_storage(hours=30))
        assert complete is False
        assert levels[PV_1] is not None  # what is available is used

    async def test_the_rows_are_read_for_the_history_days_up_to_the_last_completed_slot(
        self, standby_calls: list[dict[str, Any]]
    ) -> None:
        storage = _storage()
        await _learn(storage)
        reads = [call for call in storage.calls if call[0] == "statistics" and PV_1 in call[1]]
        assert reads
        assert min(call[2] for call in reads) == END - timedelta(days=2)
        assert max(call[3] for call in reads) == END


_FIXTURE = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "debug_export"
    / "curated"
    / "history_20261204.json.gz"
)


async def _fixture_levels(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, bool]:
    document = json.loads(gzip.decompress(_FIXTURE.read_bytes()))
    options = document["config"]
    stats = document["cache"]["stats"]
    last = max(
        datetime.fromisoformat(r["start"]) for r in stats["sensor.pv_string_1_power"]["rows"]
    )
    now = last + SLOT + timedelta(seconds=30)
    storage = FakeStorage(FakeClock(now))
    observed = document["cache"]["observed"]
    storage.units.update(observed["units"])
    storage.state_classes.update(observed["state_classes"])
    pv_ids = set(options["pv_input_sensors"])
    for sid, series in stats.items():
        for row in series["rows"]:
            start = datetime.fromisoformat(row["start"])
            # the fixture holds the means only: the maximum of a slot is taken to be its mean
            entry = {"start": start, "mean": row.get("mean")}
            if sid in pv_ids:
                entry["max"] = row.get("mean")
            storage.rows.setdefault(sid, {})[start] = (entry, start)

    async def no_bursts(hass: Any, opts: Any, state: Any, at: Any, **kwargs: Any) -> Any:
        return state

    monkeypatch.setattr(_history, "async_update_standby", no_bursts)
    result: tuple[Any, bool] = await _history.async_learn_noise_levels(
        object(), options, now, storage=storage
    )
    return result


class TestCuratedFixture:
    """The replay of the real battery's 28 days: the means of the four strings, the derived
    series for the silent slots. TASK-0052 got 1,756 silent slots and offsets 12.4 / 11.7 /
    5.0 / 7.3 W (the ADR: 12.3 / 11.6 / 4.9 / 7.2) from the same rows."""

    async def test_the_levels_of_the_pure_functions_and_a_full_window(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        levels, complete = await _fixture_levels(monkeypatch)
        assert complete is True  # the recorder holds the 28 history days
        offsets = [levels[f"sensor.pv_string_{n}_power"].offset for n in range(1, 5)]
        assert offsets == pytest.approx([12.40, 11.72, 4.95, 7.29], abs=0.01)
        assert offsets == pytest.approx([12.3, 11.6, 4.9, 7.2], abs=0.15)  # ADR-030 decision 2
