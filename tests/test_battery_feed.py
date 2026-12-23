"""TASK-0025 — the battery efficiency machine fed from the recorder (ADR-023 decisions 6, 9).

``history.async_update_battery`` and ``async_rebuild_battery`` against the faked recorder
of ``test_history_recent_equivalence`` (statistics, raw states), on a simulated battery whose
slots become what the recorder would hold: the SoC's recorded ``mean`` and the raw states of
the SoC sensor and of the two counters. The chain is proved against the pure machine fed the
same slots directly: the raw states reach the bands (units, outages bridged), the missing
SoC, a restart in the middle of an episode, the 3-day catch-up and the episodes that are
longer than it, and what is read when.
"""

from __future__ import annotations

import json
import math
from bisect import bisect_left, bisect_right
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

import pytest

from tests.support import role_options
from tests.test_history_recent_equivalence import (
    _energy_world,
    _history,
    _install,
    _SensorStateClass,
    _World,
)
from tests.test_battery_bands import (
    T0,
    WALK,
    minute,
    when,
)

SLOT = timedelta(minutes=5)
MINUTE = timedelta(minutes=1)
CH, DIS = "sensor.charge", "sensor.discharge"
SOC = "sensor.soc"
DELAY = timedelta(minutes=125)

BatteryState = _history.BatteryState
BatSlot = _history.BatSlot
battery_feed = _history.battery_feed
_calc = _history.battery_feed.__globals__  # the calculation module history.py itself uses
battery_restore_data = _calc["battery_restore_data"]
battery_state_from_restore = _calc["battery_state_from_restore"]


@pytest.fixture(autouse=True)
def ten_point_bands(monkeypatch: pytest.MonkeyPatch) -> None:
    """The scenarios below are written for ten bands of 10 points; the plumbing they check
    does not depend on the width."""
    monkeypatch.setitem(_calc, "EFFICIENCY_BAND_WIDTH", 10.0)
    monkeypatch.setitem(_calc, "EFFICIENCY_BAND_COUNT", 10)


def _opts(**extra: Any) -> dict[str, Any]:
    options: dict[str, Any] = role_options([], [], [CH], discharge_sensor=DIS)
    options.update(soc_sensor=SOC, max_history_days=5)
    options.update(extra)
    return options


@dataclass(frozen=True)
class _Slot:
    """A slot of the simulated battery: its mean SoC (``None`` for a slot without one) and the
    energy the two counters count in it."""

    start: datetime
    soc: float | None
    charge_kwh: float = 1.0
    discharge_kwh: float = 0.5


def _slots_of(
    socs: Sequence[float | None], charge: float = 1.0, discharge: float = 0.5
) -> list[_Slot]:
    return [_Slot(when(i), soc, charge, discharge) for i, soc in enumerate(socs)]


@dataclass
class _Rig:
    """The faked recorder and a log of what was asked of it."""

    world: _World
    stat_calls: list[tuple[list[str], datetime, datetime]] = field(default_factory=list)


def _install_rig(
    monkeypatch: pytest.MonkeyPatch,
    slots: list[_Slot],
    *,
    without_soc: Collection[int] = (),
    empty_soc: Collection[int] = (),
) -> _Rig:
    """What the recorder would hold for ``slots``, minus the indexes left out.

    The raw states are those of ``_expected``: the SoC steps to a slot's mean a minute into it
    (``unavailable`` from its start when it has none), and each counter, cumulative, ticks half
    of the slot's energy a minute into it and the rest four minutes into it. The statistics
    hold the SoC's mean per slot."""
    world = _energy_world(**{CH: [], DIS: [], SOC: []})
    soc_times: list[datetime] = []
    soc_means: list[float | None] = []
    charged = discharged = 0.0
    for i, slot in enumerate(slots):
        if slot.soc is not None and i not in without_soc:
            soc_times.append(slot.start)
            # a row the recorder compiled without a mean (a sensor that was unavailable)
            soc_means.append(None if i in empty_soc else float(slot.soc))
        # the raw states: the level of the slot a minute into it, or ``unavailable`` from its start
        missing = slot.soc is None or i in without_soc or i in empty_soc
        if missing:
            world.energy[SOC].append((slot.start, "unavailable"))
        else:
            world.energy[SOC].append((slot.start + MINUTE, repr(float(slot.soc or 0.0))))
        for counter, total, kwh in (
            (CH, charged, slot.charge_kwh),
            (DIS, discharged, slot.discharge_kwh),
        ):
            world.energy[counter] += [
                (slot.start + MINUTE, repr(total + kwh / 2)),
                (slot.start + 4 * MINUTE, repr(total + kwh)),
            ]
        charged += slot.charge_kwh
        discharged += slot.discharge_kwh
    rig = _Rig(world=world)
    _install(monkeypatch, world)

    def fetch_stats(
        _hass: Any, eids: list[str], start: datetime, end: datetime
    ) -> dict[str, list[dict[str, Any]]]:
        rig.stat_calls.append((list(eids), start, end))
        lo, hi = bisect_left(soc_times, start), bisect_right(soc_times, end - SLOT)
        rows = [{"start": t, "mean": v} for t, v in zip(soc_times[lo:hi], soc_means[lo:hi])]
        return {eid: rows if eid == SOC else [] for eid in eids}

    monkeypatch.setattr(_history, "_fetch_statistics", fetch_stats)
    return rig


def _now_of(index: int) -> datetime:
    """The ``now`` at which slot ``index`` is the last one the machine may take."""
    return when(index) + DELAY


def _close(a: Any, b: Any, path: str = "") -> None:
    """Two dumps are equal; numbers within the rounding of floats.

    ``first_slot`` is where a machine began, not what it measured: two machines that end in
    the same state may have begun at different slots, so it is the one key left out.
    """
    if isinstance(a, dict) and isinstance(b, dict):
        assert a.keys() == b.keys(), path
        for key in a:
            if key == "first_slot":
                continue
            _close(a[key], b[key], f"{path}.{key}")
    elif isinstance(a, list) and isinstance(b, list):
        assert len(a) == len(b), path
        for n, (x, y) in enumerate(zip(a, b)):
            _close(x, y, f"{path}[{n}]")
    elif isinstance(a, float) and isinstance(b, float):
        assert a == pytest.approx(b, rel=1e-9, abs=1e-12), path
    else:
        assert a == b, path


def _changes(level: float | None, states: list[tuple[datetime, float]]) -> Any:
    """The steps of a slot that begins at ``level`` and meets ``states`` (what the raw read keeps:
    a state that repeats the level is no change)."""
    events = []
    for at, value in states:
        if value != level:
            events.append((at, value))
            level = value
    return tuple(events)


def _expected(slots: list[_Slot]) -> list[Any]:
    """``slots`` as the machine gets them through the chain: with the steps of the raw states
    that ``_install_rig`` holds for them (no outage the machine would bridge among them)."""
    result = []
    charged = discharged = 0.0
    for i, s in enumerate(slots):
        missing = s.soc is None
        # the level in effect at the start of the slot: the previous slot's, if it had one
        soc_level = None if missing or i == 0 or slots[i - 1].soc is None else slots[i - 1].soc
        soc_events = (
            () if missing else _changes(soc_level, [(s.start + MINUTE, float(s.soc or 0.0))])
        )
        charge = [
            (s.start + MINUTE, charged + s.charge_kwh / 2),
            (s.start + 4 * MINUTE, charged + s.charge_kwh),
        ]
        discharge = [
            (s.start + MINUTE, discharged + s.discharge_kwh / 2),
            (s.start + 4 * MINUTE, discharged + s.discharge_kwh),
        ]
        first = i == 0  # nothing before the first slot's first state
        charge_level = None if first else charged
        discharge_level = None if first else discharged
        result.append(
            BatSlot(
                s.start,
                s.soc,
                soc_level=None if soc_level is None else float(soc_level),
                soc_events=soc_events,
                charge_level=charge_level,
                charge_events=_changes(charge_level, charge),
                discharge_level=discharge_level,
                discharge_events=_changes(discharge_level, discharge),
            )
        )
        charged += s.charge_kwh
        discharged += s.discharge_kwh
    return result


def _direct(slots: list[_Slot]) -> Any:
    """The pure machine fed the same slots directly: what the chain must give."""
    return battery_feed(BatteryState(), _expected(slots), when(len(slots) - 1) + DELAY)


def _episodes(state: Any) -> int:
    return sum(band.episodes for band in state.bands)


async def _update(state: Any, now: datetime, options: dict[str, Any] | None = None) -> Any:
    return await _history.async_update_battery(object(), options or _opts(), state, now)


# ---------------------------------------------------------------------------
# What is enabled
# ---------------------------------------------------------------------------


class TestEnabled:
    def test_the_machine_needs_charge_discharge_and_soc(self) -> None:
        assert _history.battery_enabled(_opts())
        for key in ("charge_sensor", "discharge_sensor", "soc_sensor"):
            options = _opts()
            del options[key]
            assert not _history.battery_enabled(options), key
            options[key] = ""  # an emptied picker is unset too
            assert not _history.battery_enabled(options), key

    def test_a_charge_discharge_pair_and_efficiency_do_not_make_a_battery(self) -> None:
        options = role_options([], [], [CH], discharge_sensor=DIS, grid_export_sensor="sensor.go")
        assert not _history.battery_enabled(options)  # no SoC


# ---------------------------------------------------------------------------
# What is read, and when
# ---------------------------------------------------------------------------


class TestWhatIsRead:
    def _slots(self, n: int = 40) -> list[_Slot]:
        return _slots_of([10] * n)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("missing", ["soc_sensor", "charge_sensor", "discharge_sensor"])
    async def test_nothing_is_read_when_the_machine_is_not_configured(
        self, monkeypatch: pytest.MonkeyPatch, missing: str
    ) -> None:
        rig = _install_rig(monkeypatch, self._slots())
        options = _opts()
        del options[missing]
        state = BatteryState()
        assert await _update(state, _now_of(39), options) is state
        assert rig.stat_calls == [] and rig.world.raw_calls == []

    @pytest.mark.asyncio
    async def test_it_reads_the_soc_statistics_and_the_raw_states_of_the_three_sensors(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rig = _install_rig(monkeypatch, self._slots())
        await _update(BatteryState(), _now_of(39))
        # the statistics of the SoC only: the counters' statistics are not read
        asked = {eid for ids, _s, _e in rig.stat_calls for eid in ids}
        assert asked == {SOC}
        # the raw states of the SoC and of the two counters, once each, to five minutes beyond the
        # last slot (an outage at its end may be one that is bridged)
        assert sorted(eid for eid, _s, _e in rig.world.raw_calls) == sorted([SOC, CH, DIS])
        assert {end for _eid, _s, end in rig.world.raw_calls} == {when(40) + SLOT}

    @pytest.mark.asyncio
    async def test_the_grid_counters_are_not_read_even_when_they_are_configured(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # a full system: the efficiency machines read these, the battery machine does not
        rig = _install_rig(monkeypatch, self._slots())
        for eid in ("sensor.grid_in", "sensor.grid_out"):
            rig.world.units[eid] = "kWh"
        options = _opts(grid_import_sensor="sensor.grid_in", grid_export_sensor="sensor.grid_out")
        await _update(BatteryState(), _now_of(39), options)
        asked = {eid for ids, _s, _e in rig.stat_calls for eid in ids}
        assert asked == {SOC}
        assert {eid for eid, _s, _e in rig.world.raw_calls} == {SOC, CH, DIS}

    @pytest.mark.asyncio
    async def test_only_settled_slots_are_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _install_rig(monkeypatch, self._slots())
        state = await _update(BatteryState(), _now_of(30))
        assert state.last_slot == when(30)
        assert max(end for _ids, _s, end in rig.stat_calls) == when(31)

    @pytest.mark.asyncio
    async def test_a_slot_that_is_not_125_minutes_old_is_not_taken(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_rig(monkeypatch, self._slots())
        state = await _update(BatteryState(), _now_of(30) - timedelta(seconds=1))
        assert state.last_slot == when(29)

    @pytest.mark.asyncio
    async def test_nothing_is_read_when_there_is_no_new_slot(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rig = _install_rig(monkeypatch, self._slots())
        state = await _update(BatteryState(), _now_of(30))
        rig.stat_calls.clear()
        rig.world.raw_calls.clear()
        again = await _update(state, _now_of(30) + timedelta(minutes=4))
        assert again is state
        assert rig.stat_calls == [] and rig.world.raw_calls == []

    @pytest.mark.asyncio
    async def test_the_next_job_reads_only_the_new_slots(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rig = _install_rig(monkeypatch, self._slots())
        state = await _update(BatteryState(), _now_of(30))
        rig.stat_calls.clear()
        rig.world.raw_calls.clear()
        state = await _update(state, _now_of(31))
        assert state.last_slot == when(31)
        assert {start for _ids, start, _end in rig.stat_calls} == {when(31)}
        # the raw states begin five minutes before it: where an outage that is open at its start
        # began (a read stamps its first state with its own start)
        assert {start for _eid, start, _end in rig.world.raw_calls} == {when(31) - SLOT}

    @pytest.mark.asyncio
    async def test_a_first_start_catches_up_three_days_at_most(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rig = _install_rig(monkeypatch, self._slots())
        now = when(39) + DELAY + timedelta(days=10)
        await _update(BatteryState(), now)
        floor = now - DELAY - timedelta(days=3)
        assert all(start >= floor - SLOT for _ids, start, _end in rig.stat_calls)
        assert all(start >= floor - SLOT for _eid, start, _end in rig.world.raw_calls)
        assert _history.EFFICIENCY_CATCHUP_MAX == timedelta(days=3)

    @pytest.mark.asyncio
    async def test_the_feed_only_reads(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _install_rig(monkeypatch, _slots_of(WALK))
        await _update(BatteryState(), _now_of(len(WALK) - 1))
        assert rig.world.write_calls == [] and rig.world.write_flags == []
        assert rig.world.store == {}

    @pytest.mark.asyncio
    async def test_a_failing_read_raises_and_the_callers_state_is_not_touched(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_rig(monkeypatch, _slots_of(WALK))

        def boom(*_a: Any) -> Any:
            raise RuntimeError("recorder gone")

        monkeypatch.setattr(_history, "_fetch_statistics", boom)
        state = BatteryState()
        with pytest.raises(RuntimeError):
            await _update(state, _now_of(len(WALK) - 1))
        assert state == BatteryState()


# ---------------------------------------------------------------------------
# The slots the machine gets
# ---------------------------------------------------------------------------


class TestTheSlotsTheMachineGets:
    @pytest.mark.asyncio
    async def test_the_chain_gives_what_the_machine_gives_for_the_same_slots(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slots = _slots_of(WALK)
        _install_rig(monkeypatch, slots)
        state = await _update(BatteryState(), _now_of(len(WALK) - 1))
        assert _episodes(state) > 5
        _close(battery_restore_data(state), battery_restore_data(_direct(slots)))

    @staticmethod
    def _counter(
        rate: float, scale: float = 1.0, outage: tuple[float, float] | None = None
    ) -> list[tuple[datetime, str]]:
        """A cumulative counter that is 100 at the start and ticks by ``rate`` every minute,
        half a minute in; during ``outage`` (minutes) it is unavailable and does not tick."""
        states = [(T0, repr(scale * 100.0))]
        for k in range(200):
            if not (outage and outage[0] < k + 0.5 < outage[1]):
                states.append((minute(k + 0.5), repr(scale * (100.0 + rate * (k + 1)))))
        if outage:
            ticks = math.floor(outage[1] - 0.5) + 1
            states.append((minute(outage[0]), "unavailable"))
            states.append((minute(outage[1]), repr(scale * (100.0 + rate * ticks))))
        return sorted(states, key=lambda state: state[0])

    @staticmethod
    def _soc(*changes: tuple[float, str]) -> list[tuple[datetime, str]]:
        return [(T0, "45"), *((minute(m), state) for m, state in changes)]

    def _rig(
        self,
        monkeypatch: pytest.MonkeyPatch,
        soc: list[tuple[datetime, str]],
        charge: list[tuple[datetime, str]],
        discharge: list[tuple[datetime, str]],
    ) -> _Rig:
        # the slots' means are of no matter here (they only tell that a slot has a SoC): the
        # bands read the raw states
        rig = _install_rig(monkeypatch, _slots_of([50.0] * 40))
        rig.world.energy[SOC], rig.world.energy[CH], rig.world.energy[DIS] = soc, charge, discharge
        return rig

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("unit", "scale"), [("kWh", 1.0), ("Wh", 1000.0)])
    async def test_the_raw_counter_and_soc_states_reach_the_bands_by_their_time(
        self, monkeypatch: pytest.MonkeyPatch, unit: str, scale: float
    ) -> None:
        soc = self._soc((7, "55"), (27, "45"))
        rig = self._rig(monkeypatch, soc, self._counter(0.2, scale), self._counter(0.18, scale))
        rig.world.units[CH] = rig.world.units[DIS] = unit
        state = await _update(BatteryState(), _now_of(39))
        # the SoC is in band 5 from minute 7 to minute 27: 20 ticks of 0.2 kWh in, 0.18 out
        assert [b.episodes for b in state.bands] == [0, 0, 0, 0, 0, 1, 0, 0, 0, 0]
        assert state.bands[5].counted_kwh == pytest.approx(4.0)
        assert state.bands[5].ratio.num == pytest.approx(3.6)
        assert state.bands[5].value == pytest.approx(0.9)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("sensor", ["soc", "charge", "discharge"])
    @pytest.mark.parametrize(("minutes", "episodes"), [(2, 1), (6, 0)])
    async def test_an_outage_of_up_to_five_minutes_is_bridged_and_a_longer_one_ends_the_episode(
        self, monkeypatch: pytest.MonkeyPatch, sensor: str, minutes: int, episodes: int
    ) -> None:
        outage = (15.2, 15.2 + minutes)
        soc = self._soc((7, "55"), (27, "45"))
        if sensor == "soc":
            soc = self._soc((7, "55"), (12, "unavailable"), (12 + minutes, "55"), (27, "45"))
        counters = {
            "charge": self._counter(0.2, outage=outage if sensor == "charge" else None),
            "discharge": self._counter(0.18, outage=outage if sensor == "discharge" else None),
        }
        self._rig(monkeypatch, soc, counters["charge"], counters["discharge"])
        state = await _update(BatteryState(), _now_of(39))
        assert state.bands[5].episodes == episodes
        if episodes:
            assert state.bands[5].counted_kwh == pytest.approx(4.0)
            assert state.bands[5].ratio.num == pytest.approx(3.6)

    @pytest.mark.asyncio
    async def test_an_outage_across_the_end_of_an_update_is_bridged_by_the_next_slot_job(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # unavailable from minute 13 to minute 16: the slot job of the slot 10-15 does not yet
        # know where it ends, the machine would take its start for an outage that lasts
        soc = self._soc((7, "55"), (13, "unavailable"), (16, "55"), (27, "45"))
        self._rig(monkeypatch, soc, self._counter(0.2), self._counter(0.18))
        live = await _live(BatteryState(), 0, 39)
        assert live.bands[5].episodes == 1
        assert live.bands[5].counted_kwh == pytest.approx(4.0)
        once = await _update(BatteryState(), _now_of(39))
        _close(battery_restore_data(live), battery_restore_data(once))

    @pytest.mark.asyncio
    async def test_a_charge_sensor_that_is_not_a_counter_has_no_episodes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rig = self._rig(
            monkeypatch, self._soc((7, "55"), (27, "45")), self._counter(0.2), self._counter(0.18)
        )
        rig.world.units[CH] = "kW"
        rig.world.state_classes[CH] = _SensorStateClass.MEASUREMENT
        state = await _update(BatteryState(), _now_of(39))
        assert _episodes(state) == 0
        assert {eid for eid, _s, _e in rig.world.raw_calls} == {SOC, DIS}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", ["no row", "no mean"])
    async def test_a_missing_soc_slot_reaches_the_machine_as_missing(
        self, monkeypatch: pytest.MonkeyPatch, kind: str
    ) -> None:
        slots = _slots_of(WALK)
        missing = {10}
        _install_rig(
            monkeypatch,
            slots,
            without_soc=missing if kind == "no row" else (),
            empty_soc=missing if kind == "no mean" else (),
        )
        state = await _update(BatteryState(), _now_of(len(WALK) - 1))
        assert _episodes(state) > 0
        slots[10] = replace(slots[10], soc=None)
        _close(battery_restore_data(state), battery_restore_data(_direct(slots)))

    @pytest.mark.asyncio
    async def test_slots_that_have_nothing_at_all_are_gaps_that_reset(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # the first slots of the window are before the recorder knew anything
        slots = _slots_of(WALK)
        _install_rig(monkeypatch, slots)
        now = _now_of(len(WALK) - 1) + timedelta(days=2)
        state = await _update(BatteryState(), now)
        assert state.last_slot == now - DELAY
        # the empty slots before and after the data did no harm; the last of them left no episode
        assert state.bands == _direct(slots).bands and _episodes(state) > 5
        assert not any(run.open for run in state.band_runs) and state.band_soc is None


# ---------------------------------------------------------------------------
# A simulated battery: restart, catch-up, episodes that are lost
# ---------------------------------------------------------------------------

ETA = 0.92
CAPACITY = 10.0
DAYS = 10
PER_DAY = 288
_SIM: list[Any] = []  # [(slots, baseline state)], computed once: the run is deterministic


def _sim_slots() -> list[_Slot]:
    """A battery of known efficiency whose SoC (a whole number of points) goes up and down
    through the bands, a day cycle and a faster one: charging counts the energy stored, and
    discharging ``ETA`` of what is taken out of the store."""
    slots = []
    previous: float | None = None
    for i in range(DAYS * PER_DAY):
        wave = 30 * math.sin(2 * math.pi * i / PER_DAY) + 12 * math.sin(2 * math.pi * i / 97)
        soc = float(round(min(95.0, max(5.0, 50.0 + wave))))
        stored = 0.0 if previous is None else (soc - previous) * CAPACITY / 100
        slots.append(_Slot(when(i), soc, max(stored, 0.0), max(-stored, 0.0) * ETA))
        previous = soc
    return slots


async def _live(state: Any, first: int, last: int, options: dict[str, Any] | None = None) -> Any:
    """The slot job every 5 minutes: the update at the time slot ``n`` has just settled."""
    for n in range(first, last + 1):
        state = await _history.async_update_battery(object(), options or _opts(), state, _now_of(n))
    return state


async def _baseline(monkeypatch: pytest.MonkeyPatch) -> tuple[list[_Slot], Any]:
    if not _SIM:
        slots = _sim_slots()
        _install_rig(monkeypatch, slots)
        _SIM.append((slots, await _live(BatteryState(), 0, len(slots) - 1)))
    slots, state = _SIM[0]
    _install_rig(monkeypatch, slots)
    return slots, state


class TestTheSimulatedBattery:
    @pytest.mark.asyncio
    async def test_the_chain_measures_the_efficiency_in_the_right_units(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _slots, whole = await _baseline(monkeypatch)
        assert _episodes(whole) >= 40
        assert _calc["band_efficiency"](whole.bands) == pytest.approx(ETA, abs=0.05)
        assert whole.last_slot == when(DAYS * PER_DAY - 1)

    @pytest.mark.asyncio
    async def test_live_operation_equals_the_machine_fed_the_slots_directly(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slots, whole = await _baseline(monkeypatch)
        # the live run began with an empty 3-day window of nothing before the data; the
        # direct feed gets the data only: the same machine, so the same state
        direct = _direct(slots)
        _close(battery_restore_data(whole), battery_restore_data(direct))
        # ... and the live one says it began where its window did, the direct one at the data
        assert direct.first_slot == when(0)
        assert whole.first_slot is not None and whole.first_slot < when(0)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "cut_slot",
        [3 * PER_DAY + 150, 4 * PER_DAY + 40, 6 * PER_DAY + 100, 8 * PER_DAY + 200],
    )
    async def test_a_restart_in_the_middle_equals_uninterrupted_operation(
        self, monkeypatch: pytest.MonkeyPatch, cut_slot: int
    ) -> None:
        slots, whole = await _baseline(monkeypatch)
        first_half = await _live(BatteryState(), 0, cut_slot)
        assert any(run.open for run in first_half.band_runs)  # the cut is in an episode
        # the sensor stored it as JSON, Home Assistant restarted, the sensor restored it
        data = json.loads(json.dumps(battery_restore_data(first_half)))
        restored = battery_state_from_restore(data)
        assert restored == first_half
        resumed = await _live(restored, cut_slot + 1, len(slots) - 1)
        assert resumed == whole

    @pytest.mark.asyncio
    async def test_a_restart_with_an_older_state_catches_up_to_the_same_result(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slots, whole = await _baseline(monkeypatch)
        older = await _live(BatteryState(), 0, 7 * PER_DAY + 30)  # two days and more behind
        caught_up = await _update(older, _now_of(len(slots) - 1))
        assert caught_up == whole

    @pytest.mark.asyncio
    async def test_a_first_start_catches_up_what_the_last_three_days_hold(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slots, _whole = await _baseline(monkeypatch)
        fresh = await _update(BatteryState(), _now_of(len(slots) - 1))
        window = _expected(slots)[len(slots) - 1 - 3 * PER_DAY :]
        expected = battery_feed(BatteryState(), window, _now_of(len(slots) - 1))
        _close(battery_restore_data(fresh), battery_restore_data(expected))
        assert _episodes(fresh) >= 10

    @pytest.mark.asyncio
    async def test_episodes_longer_than_the_catch_up_window_are_lost_and_nothing_is_corrupted(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slots, _whole = await _baseline(monkeypatch)
        cut = 3 * PER_DAY + 150
        before = await _live(BatteryState(), 0, cut)
        assert any(run.open for run in before.band_runs) and _episodes(before) >= 10
        # the machine was off for six days: the state is restored, the window reaches back
        # three days, and the episodes that were open then have no end left to find
        now = _now_of(len(slots) - 1)
        assert (now - DELAY) - before.last_slot > timedelta(days=3)
        lost = await _update(before, now)
        fresh = await _update(BatteryState(), now)
        # what it knows of the present is what a first start knows ...
        assert lost.band_runs == fresh.band_runs
        assert (lost.band_soc, lost.last_slot) == (fresh.band_soc, fresh.last_slot)
        # ... plus what was measured before (the lost episodes are in neither)
        for old, new, both in zip(before.bands, fresh.bands, lost.bands):
            assert both.episodes == old.episodes + new.episodes
            assert both.counted_kwh == pytest.approx(old.counted_kwh + new.counted_kwh)
        assert _calc["band_efficiency"](lost.bands) == pytest.approx(ETA, abs=0.05)


class TestTheRebuild:
    @pytest.mark.asyncio
    async def test_a_rebuild_replays_the_whole_history_window_from_empty(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slots, _whole = await _baseline(monkeypatch)
        rig = _install_rig(monkeypatch, slots)
        now = _now_of(len(slots) - 1)
        rebuilt = await _history.async_rebuild_battery(object(), _opts(), now)
        # max_history_days is 5 and the recorder keeps 10: five days
        floor = now - DELAY - timedelta(days=5)
        assert min(start for _ids, start, _end in rig.stat_calls) >= floor - SLOT
        window = _expected(slots)[len(slots) - 1 - 5 * PER_DAY :]
        expected = battery_feed(BatteryState(), window, now)
        _close(battery_restore_data(rebuilt), battery_restore_data(expected))
        assert _episodes(rebuilt) >= 15

    @pytest.mark.asyncio
    async def test_the_next_slot_job_is_idempotent_over_what_the_rebuild_replayed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slots, _whole = await _baseline(monkeypatch)
        rig = _install_rig(monkeypatch, slots)
        now = _now_of(len(slots) - 1)
        rebuilt = await _history.async_rebuild_battery(object(), _opts(), now)
        rig.stat_calls.clear()
        # the job of the same slot reads nothing and changes nothing
        assert await _update(rebuilt, now) is rebuilt
        assert rig.stat_calls == []
        # the job of the next slot takes that one slot on
        again = await _update(rebuilt, now + SLOT)
        assert again.last_slot == rebuilt.last_slot + SLOT
        assert {start for _ids, start, _end in rig.stat_calls} == {now - DELAY + SLOT}

    @pytest.mark.asyncio
    async def test_the_rebuild_window_is_the_one_of_the_charge_and_discharge_efficiency(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slots, _whole = await _baseline(monkeypatch)
        rig = _install_rig(monkeypatch, slots)
        now = _now_of(len(slots) - 1)
        assert _history.efficiency_rebuild_window(_opts(), 10) == timedelta(days=5)
        await _history.async_rebuild_battery(object(), _opts(max_history_days=2), now)
        assert (
            min(start for _ids, start, _end in rig.stat_calls)
            >= now - DELAY - timedelta(days=2) - SLOT
        )

    @pytest.mark.asyncio
    async def test_a_rebuild_without_a_battery_reads_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rig = _install_rig(monkeypatch, _slots_of(WALK))
        options = _opts()
        del options["soc_sensor"]
        rebuilt = await _history.async_rebuild_battery(object(), options, _now_of(len(WALK) - 1))
        assert rebuilt == BatteryState()
        assert rig.stat_calls == [] and rig.world.raw_calls == []


def test_the_float_helpers_of_this_file_are_not_the_thing_under_test() -> None:
    # _close is a test tool: it must reject a real difference
    with pytest.raises(AssertionError):
        _close({"a": 1.0}, {"a": 1.1})
    with pytest.raises(AssertionError):
        _close({"a": [1, 2]}, {"a": [1, 3]})
    _close({"a": [1.0, math.pi]}, {"a": [1.0 + 1e-12, math.pi]})


# ---------------------------------------------------------------------------
# The calculated capacity in the feed (TASK-0051, ADR-023 decision 15)
# ---------------------------------------------------------------------------

INSTALLED = "sensor.installed_capacity"


class TestTheCapacityInTheFeed:
    @pytest.mark.asyncio
    async def test_the_installed_sensor_gives_each_slot_its_level_at_the_start(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slots = _slots_of([50.0] * 5)
        rig = _install_rig(monkeypatch, slots)
        # 2.0 before the data, 6.0 a minute into slot 3: slot 3 still starts at 2.0, slot 4 at 6.0
        rig.world.energy[INSTALLED] = [
            (when(0) - MINUTE, "2.0"),
            (when(3) + MINUTE, "6.0"),
        ]
        options = _opts(installed_capacity_sensor=INSTALLED)
        before = await _update(BatteryState(), _now_of(3), options)
        assert (before.installed, before.installed_entity) == (2.0, INSTALLED)
        after = await _update(before, _now_of(4), options)
        assert (after.installed, after.installed_entity) == (6.0, INSTALLED)

    @pytest.mark.asyncio
    async def test_unavailable_states_of_the_installed_sensor_change_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slots = _slots_of([50.0] * 8)
        rig = _install_rig(monkeypatch, slots)
        rig.world.energy[INSTALLED] = [
            (when(0) - MINUTE, "2.11"),
            (when(2) + MINUTE, "unavailable"),
            (when(5) + MINUTE, "2.11"),
        ]
        state = await _update(
            BatteryState(), _now_of(7), _opts(installed_capacity_sensor=INSTALLED)
        )
        assert state.installed == 2.11  # recorded once, never rescaled by the outage
        assert all(band.counted_kwh == 0.0 for band in state.capacity)

    @pytest.mark.asyncio
    async def test_without_the_option_the_sensor_is_not_read_and_nothing_is_recorded(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_rig(monkeypatch, _slots_of([50.0] * 4))  # the world has no installed sensor
        state = await _update(BatteryState(), _now_of(3))
        assert (state.installed, state.installed_entity) == (None, None)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("resolution", [None, {}, {CH: 0.01, DIS: 0.02}])
    async def test_the_machine_gets_the_counters_resolution_and_the_installed_entity(
        self, monkeypatch: pytest.MonkeyPatch, resolution: dict[str, float] | None
    ) -> None:
        rig = _install_rig(monkeypatch, _slots_of([50.0] * 4))
        rig.world.energy[INSTALLED] = [(when(0) - MINUTE, "2.0")]
        seen: list[Any] = []
        real = _history.battery_feed

        def spy(state: Any, slots: Any, now: Any, *args: Any, **kwargs: Any) -> Any:
            seen.append(kwargs["context"])
            return real(state, slots, now, *args, **kwargs)

        monkeypatch.setattr(_history, "battery_feed", spy)
        await _history.async_update_battery(
            object(),
            _opts(installed_capacity_sensor=INSTALLED),
            BatteryState(),
            _now_of(3),
            resolution=resolution,
        )
        (context,) = seen
        known = resolution or {}
        assert context.charge_resolution == known.get(CH)
        assert context.discharge_resolution == known.get(DIS)
        assert context.installed_entity == INSTALLED

    @pytest.mark.asyncio
    async def test_a_rebuild_passes_the_resolution_on(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_rig(monkeypatch, _slots_of([50.0] * 4))
        seen: list[Any] = []
        real = _history.battery_feed

        def spy(state: Any, slots: Any, now: Any, *args: Any, **kwargs: Any) -> Any:
            seen.append(kwargs["context"])
            return real(state, slots, now, *args, **kwargs)

        monkeypatch.setattr(_history, "battery_feed", spy)
        await _history.async_rebuild_battery(
            object(), _opts(), _now_of(3), resolution={CH: 0.01, DIS: 0.01}
        )
        assert [(c.charge_resolution, c.discharge_resolution) for c in seen] == [(0.01, 0.01)]
