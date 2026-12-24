"""With the switch on, the pure-slot test and the standby activity test read the noise-deducted
PV values (TASK-0058, ADR-030 decision 10, amending ADR-023 decision 4).

One reader gives both machines their activity (``history.async_read_drain_activity``): the
rule lives there. The reader is tested directly, the two machines end to end on the simulations
of ``test_standby_glue`` and ``test_efficiency_feed`` with a toggling PV string added, the
rebuilds against the live feed, the battery machine for not reading PV activity at all, and the
curated fixture for the count of pure slots.
"""

from __future__ import annotations

import gzip
import json
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.harness.battery_feed import _install_rig as _battery_rig
from tests.harness.battery_feed import _now_of as _battery_now
from tests.harness.battery_feed import _opts as _battery_opts
from tests.harness.battery_feed import _sim_slots as _battery_slots
from tests.harness.efficiency_feed import ETA_C, ETA_D, GI
from tests.harness.efficiency_feed import FIRST as EFF_FIRST
from tests.harness.efficiency_feed import LAST as EFF_LAST
from tests.harness.efficiency_feed import _world as _eff_world
from tests.harness.history_recent_equivalence import (
    _const,
    _history,
    _install,
    _options,
    _SensorStateClass,
    _World,
)
from tests.harness.standby import T0, _simulate_counter
from tests.harness.standby_glue import BMS, OUT, PV
from tests.harness.standby_glue import FIRST as SB_FIRST
from tests.harness.standby_glue import LAST as SB_LAST
from tests.harness.standby_glue import _world as _sb_world

SLOT = timedelta(minutes=5)
PV_W = "sensor.pv_string_w"  # a power-family PV input, the one that toggles
PV_KW = "sensor.pv_string_kw"
NoiseLevels = _history.NoiseLevels
RunState, DrainState = _history.RunState, _history.DrainState
_calc = _history.run_feed.__globals__  # the private calculation module history.py loaded
# a string that toggles between 0 W and about 9 W: its slot mean is 4.5 W, under the gate
LEVELS = {PV_W: NoiseLevels(gate=9.5, offset=4.5)}
TOGGLING = 4.5


def _on(options: dict[str, Any], on: bool = True) -> dict[str, Any]:
    return {**options, _const.CONF_PV_NOISE_DEDUCTION: on}


def _add_pv(
    world: _World,
    value_at: Callable[[datetime], float],
    *,
    entity_id: str = PV_W,
    unit: str = "W",
    hours: float = 10.0,
) -> None:
    """A power-family PV input's recorder statistic: one ``mean`` per slot from ``value_at``."""
    world.units[entity_id] = unit
    world.state_classes[entity_id] = _SensorStateClass.MEASUREMENT
    rows: dict[datetime, float] = {}
    slot = T0
    while slot < T0 + timedelta(hours=hours):
        rows[slot] = value_at(slot)
        slot += SLOT
    world.power_means[entity_id] = rows


def _rig(monkeypatch: pytest.MonkeyPatch, world: _World) -> None:
    """The faked recorder serving a power-family *source* from ``power_means`` and every
    statistic Effy wrote (and the standby) from ``store``."""
    _install(monkeypatch, world)

    def fetch(
        _hass: Any, eids: list[str], start: datetime, end: datetime
    ) -> dict[str, list[dict[str, Any]]]:
        world.stats_calls.append((start, end))
        served: dict[str, list[dict[str, Any]]] = {}
        for eid in eids:
            source = world.power_means.get(eid)
            rows = source if source is not None else world.store.get(eid, {})
            served[eid] = [
                {"start": s, "mean": v}
                for s, v in sorted(rows.items())
                if start <= s and s + SLOT <= end
            ]
        return served

    monkeypatch.setattr(_history, "_fetch_statistics", fetch)


# ---------------------------------------------------------------------------
# The reader
# ---------------------------------------------------------------------------


class TestTheActivityRead:
    START = T0
    END = T0 + timedelta(minutes=30)

    def _serve(self, monkeypatch: pytest.MonkeyPatch, rows: dict[str, list[float | None]]) -> None:
        """Serve the given statistic ids, one ``mean`` per slot from ``START``."""

        def fetch(_h: Any, eids: list[str], _s: datetime, _e: datetime) -> Any:
            return {
                eid: [
                    {"start": self.START + i * SLOT, "mean": mean}
                    for i, mean in enumerate(rows.get(eid, []))
                ]
                for eid in eids
            }

        monkeypatch.setattr(_history, "_fetch_statistics", fetch)

    def _world(self, **units: str) -> _World:
        world = _sb_world(discharge=[(T0, "100.00")])
        for eid, unit in units.items():
            world.units[eid] = unit
            world.state_classes[eid] = _SensorStateClass.MEASUREMENT
        return world

    @staticmethod
    def _slots(activity: dict[datetime, frozenset[str]]) -> list[frozenset[str]]:
        return [activity[slot] for slot in sorted(activity)]

    async def _read(
        self,
        monkeypatch: pytest.MonkeyPatch,
        smoothed: list[float | None],
        *,
        on: bool,
        noise: Any = LEVELS,
        outputs: tuple[str, ...] = (),
        extra: dict[str, list[float | None]] | None = None,
        options: dict[str, Any] | None = None,
    ) -> list[frozenset[str]]:
        _install(monkeypatch, self._world(**{PV_W: "W"}))
        self._serve(
            monkeypatch, {_history._effy_smoothed_entity_id(PV_W): smoothed, **(extra or {})}
        )
        activity = await _history.async_read_drain_activity(
            object(),
            _on(options or _options([PV_W], list(outputs), [BMS]), on),
            self.START,
            self.END,
            noise=noise,
        )
        return self._slots(activity)

    async def test_with_the_switch_off_any_non_zero_pv_reading_is_flow(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slots = await self._read(monkeypatch, [TOGGLING, 0.0, 30.0], on=False)
        assert slots == [frozenset({PV_W}), frozenset(), frozenset({PV_W})]

    async def test_with_the_switch_on_a_reading_at_or_below_the_gate_is_no_flow(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slots = await self._read(monkeypatch, [TOGGLING, 9.5, 9.6, 30.0, 0.0], on=True)
        # 9.5 W is the gate itself (exactly 0 at or below), 9.6 W is above it
        assert slots == [
            frozenset(),
            frozenset(),
            frozenset({PV_W}),
            frozenset({PV_W}),
            frozenset(),
        ]

    async def test_a_slot_the_deduction_leaves_quiet_is_known_not_unknown(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install(monkeypatch, self._world(**{PV_W: "W"}))
        self._serve(monkeypatch, {_history._effy_smoothed_entity_id(PV_W): [TOGGLING, None]})
        activity = await _history.async_read_drain_activity(
            object(), _on(_options([PV_W], [], [BMS])), self.START, self.END, noise=LEVELS
        )
        assert activity == {self.START: frozenset()}  # known and quiet; the empty row stays out

    async def test_an_input_without_levels_keeps_its_reading(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slots = await self._read(monkeypatch, [TOGGLING, 0.0], on=True, noise={})
        assert slots == [frozenset({PV_W}), frozenset()]

    async def test_without_noise_levels_the_reading_is_raw_even_with_the_switch_on(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The learning of the levels reads the activity without them (a level cannot depend on
        itself)."""
        slots = await self._read(monkeypatch, [TOGGLING, 0.0], on=True, noise=None)
        assert slots == [frozenset({PV_W}), frozenset()]

    async def test_only_a_pv_input_is_deducted_outputs_and_the_eps_sensor_stay_raw(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        eps = "sensor.eps_w"
        world = self._world(**{PV_W: "W", OUT: "W", eps: "W"})
        _install(monkeypatch, world)
        levels = {**LEVELS, OUT: NoiseLevels(9.5, 4.5), eps: NoiseLevels(9.5, 4.5)}
        self._serve(
            monkeypatch,
            {
                _history._effy_smoothed_entity_id(PV_W): [TOGGLING],
                _history._effy_smoothed_entity_id(eps): [TOGGLING],
                OUT: [TOGGLING],  # a power-family output reads its own mean
            },
        )
        options = {**_options([PV_W], [OUT], [BMS]), _const.CONF_EPS_SENSOR: eps}
        activity = await _history.async_read_drain_activity(
            object(), _on(options), self.START, self.END, noise=levels
        )
        assert activity == {self.START: frozenset({eps, OUT})}  # the PV string alone is quiet

    @pytest.mark.parametrize(
        ("reading", "flows"), [(0.0045, False), (0.0095, False), (0.012, True)]
    )
    async def test_the_levels_are_in_the_unit_of_the_sensor(
        self, monkeypatch: pytest.MonkeyPatch, reading: float, flows: bool
    ) -> None:
        _install(monkeypatch, self._world(**{PV_KW: "kW"}))
        self._serve(monkeypatch, {_history._effy_smoothed_entity_id(PV_KW): [reading]})
        activity = await _history.async_read_drain_activity(
            object(),
            _on(_options([PV_KW], [], [BMS])),
            self.START,
            self.END,
            noise={PV_KW: NoiseLevels(gate=0.0095, offset=0.0045)},
        )
        assert activity == {self.START: frozenset({PV_KW} if flows else ())}


# ---------------------------------------------------------------------------
# The standby machine, end to end
# ---------------------------------------------------------------------------


async def _standby_cycles(world: _World, options: dict[str, Any], noise: Any) -> Any:
    """The slot job: recent recalculation then standby update every 5 minutes, with the noise
    levels the coordinator holds."""
    cache: dict[str, tuple[datetime, str]] = {}
    previous: datetime | None = None
    state = DrainState()
    now = SB_FIRST
    while now <= SB_LAST:
        await _history.async_recalculate_recent(
            object(),
            options,
            now,
            energy_reading_cache=cache,
            trigger_since=_history.recent_trigger_since(previous, now),
            noise=noise,
        )
        previous = now
        state = await _history.async_update_standby(object(), options, state, now, noise=noise)
        now += SLOT
    return state


class TestStandbyMachine:
    @staticmethod
    def _night(value_at: Callable[[datetime], float]) -> _World:
        end = T0 + timedelta(hours=8)
        world = _sb_world(discharge=_simulate_counter([(T0, end, 12)], T0, end))
        _add_pv(world, value_at)
        return world

    @staticmethod
    def _options(on: bool) -> dict[str, Any]:
        return _on(_options([PV, PV_W], [OUT], [BMS]), on)

    async def _state(
        self, monkeypatch: pytest.MonkeyPatch, value_at: Callable[[datetime], float], *, on: bool
    ) -> Any:
        world = self._night(value_at)
        _rig(monkeypatch, world)
        return await _standby_cycles(world, self._options(on), LEVELS)

    async def test_with_the_switch_off_a_toggling_string_breaks_every_drain_interval(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        state = await self._state(monkeypatch, lambda _slot: TOGGLING, on=False)
        assert state.estimate is None and state.count == 0

    async def test_with_the_switch_on_a_toggling_string_no_longer_breaks_them(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        state = await self._state(monkeypatch, lambda _slot: TOGGLING, on=True)
        assert state.estimate == pytest.approx(12.0)
        assert state.count >= 4
        assert state.last_source == BMS  # a PV string is never a drain source

    async def test_a_string_above_the_gate_still_breaks_the_intervals_it_touches(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        control = await self._state(monkeypatch, lambda _slot: TOGGLING, on=True)
        first, last = T0 + timedelta(hours=3), T0 + timedelta(hours=4)
        state = await self._state(
            monkeypatch, lambda s: 40.0 if first <= s < last else TOGGLING, on=True
        )
        assert 0 < state.count < control.count
        assert state.estimate == pytest.approx(12.0)

    async def test_the_rebuild_reads_the_activity_by_the_rule_of_the_live_feed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = self._night(lambda _slot: TOGGLING)
        _rig(monkeypatch, world)
        options = self._options(True)
        live = await _standby_cycles(world, options, LEVELS)
        now = SB_LAST
        rebuilt = await _history.async_rebuild_standby(object(), options, now, noise=LEVELS)
        raw = await _history.async_rebuild_standby(
            object(), self._options(False), now, noise=LEVELS
        )
        assert rebuilt.estimate == pytest.approx(live.estimate)
        assert rebuilt.count >= 4
        assert raw.estimate is None and raw.count == 0  # the switch off: as before

    async def test_a_rebuild_without_levels_is_raw(self, monkeypatch: pytest.MonkeyPatch) -> None:
        world = self._night(lambda _slot: TOGGLING)
        _rig(monkeypatch, world)
        options = self._options(True)
        await _standby_cycles(world, options, LEVELS)
        rebuilt = await _history.async_rebuild_standby(object(), options, SB_LAST)
        assert rebuilt.estimate is None and rebuilt.count == 0


# ---------------------------------------------------------------------------
# The efficiency machine, end to end
# ---------------------------------------------------------------------------


async def _efficiency_cycles(world: _World, options: dict[str, Any], noise: Any) -> Any:
    """The slot job: recent recalculation, standby update and efficiency update every 5
    minutes, with the noise levels the coordinator holds."""
    cache: dict[str, tuple[datetime, str]] = {}
    previous: datetime | None = None
    efficiency, standby = RunState(), DrainState()
    now = EFF_FIRST
    while now <= EFF_LAST:
        await _history.async_recalculate_recent(
            object(),
            options,
            now,
            energy_reading_cache=cache,
            trigger_since=_history.recent_trigger_since(previous, now),
            noise=noise,
        )
        previous = now
        standby = await _history.async_update_standby(object(), options, standby, now, noise=noise)
        efficiency = await _history.async_update_efficiency(
            object(), options, efficiency, now, noise=noise
        )
        now += SLOT
    return efficiency


class TestEfficiencyMachine:
    @staticmethod
    def _options(on: bool) -> dict[str, Any]:
        return _on(
            _options([PV_W], ["sensor.charge", "sensor.grid_out"], [GI, "sensor.discharge"]), on
        )

    async def _state(
        self,
        monkeypatch: pytest.MonkeyPatch,
        value_at: Callable[[datetime], float],
        *,
        on: bool,
    ) -> Any:
        world = _eff_world()
        _add_pv(world, value_at)
        _rig(monkeypatch, world)
        return await _efficiency_cycles(world, self._options(on), LEVELS)

    async def test_with_the_switch_off_a_toggling_string_leaves_no_pure_slot(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        state = await self._state(monkeypatch, lambda _slot: TOGGLING, on=False)
        assert state.charge.counted_runs == 0 and state.discharge.counted_runs == 0

    async def test_with_the_switch_on_a_toggling_string_changes_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plain = await self._state(monkeypatch, lambda _slot: 0.0, on=False)
        toggling = await self._state(monkeypatch, lambda _slot: TOGGLING, on=True)
        assert plain.charge.counted_runs == toggling.charge.counted_runs == 1
        assert plain.discharge.counted_runs == toggling.discharge.counted_runs == 1
        assert toggling.charge.counted_kwh == pytest.approx(plain.charge.counted_kwh)
        assert toggling.discharge.counted_kwh == pytest.approx(plain.discharge.counted_kwh)
        assert toggling.charge.value == pytest.approx(ETA_C, abs=0.02)
        assert toggling.discharge.value == pytest.approx(ETA_D, abs=0.02)

    async def test_a_string_above_the_gate_leaves_no_pure_slot_during_its_stretch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plain = await self._state(monkeypatch, lambda _slot: TOGGLING, on=True)
        first, last = T0 + timedelta(hours=1.5), T0 + timedelta(hours=2.5)
        state = await self._state(
            monkeypatch, lambda s: 40.0 if first <= s < last else TOGGLING, on=True
        )
        assert 0.0 < state.charge.counted_kwh < plain.charge.counted_kwh
        assert state.discharge.counted_kwh == pytest.approx(plain.discharge.counted_kwh)

    async def test_the_rebuild_applies_the_rule_of_the_live_feed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = _eff_world()
        _add_pv(world, lambda _slot: TOGGLING)
        _rig(monkeypatch, world)
        live = await _efficiency_cycles(world, self._options(True), LEVELS)
        rebuilt = await _history.async_rebuild_efficiency(
            object(), self._options(True), EFF_LAST, noise=LEVELS
        )
        assert rebuilt.charge.counted_runs == live.charge.counted_runs == 1
        assert rebuilt.charge.counted_kwh == pytest.approx(live.charge.counted_kwh)
        assert rebuilt.discharge.counted_kwh == pytest.approx(live.discharge.counted_kwh)
        off = await _history.async_rebuild_efficiency(
            object(), self._options(False), EFF_LAST, noise=LEVELS
        )
        assert off.charge.counted_runs == 0 and off.discharge.counted_runs == 0


# ---------------------------------------------------------------------------
# The battery machine reads no PV activity
# ---------------------------------------------------------------------------


class TestBatteryMachine:
    async def test_its_purity_is_the_counters_and_never_reads_pv_activity(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """ADR-023 decision 15: a crossing is pure when the other counter did not rise by more
        than one resolution step. No PV reading enters, so there is no rule to change; the
        battery rebuild follows the same rule as the live feed because it is the same."""
        slots = _battery_slots()[:300]
        _battery_rig(monkeypatch, slots)

        async def refuse(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("the battery machine must not read the PV activity")

        monkeypatch.setattr(_history, "async_read_drain_activity", refuse)
        now = _battery_now(299)
        results = []
        for on in (False, True):
            options = _on(_battery_opts(), on)
            live = await _history.async_update_battery(
                object(), options, _history.BatteryState(), now
            )
            rebuilt = await _history.async_rebuild_battery(object(), options, now)
            results.append((live, rebuilt))
        assert results[0] == results[1]


# ---------------------------------------------------------------------------
# The curated fixture
# ---------------------------------------------------------------------------

_FIXTURE = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "debug_export"
    / "curated"
    / "history_20261204.json.gz"
)
_GATES = (17.5, 17.5, 9.5, 9.5)
_OFFSETS = (12.40, 11.72, 4.95, 7.29)


class TestTheCuratedFixture:
    """28 days of the real system: the slots the efficiency machine takes as pure with the
    switch off and on, read through the real reader and the machine's own rule."""

    async def _pure(
        self, monkeypatch: pytest.MonkeyPatch, *, on: bool
    ) -> dict[str, tuple[int, int]]:
        """``{kind: (pure slots, pure slots that count)}``: a slot counts when it has a standby
        value and its input energy is above it, as ``_eff_count`` has it."""
        document = json.loads(gzip.decompress(_FIXTURE.read_bytes()))
        config = document["config"]
        stats = {
            statistic_id: {
                datetime.fromisoformat(row["start"]): row.get("mean") for row in series["rows"]
            }
            for statistic_id, series in document["cache"]["stats"].items()
        }
        world = _World()
        counters = (
            config["grid_import_sensor"],
            config["discharge_sensor"],
            config["charge_sensor"],
            config["grid_export_sensor"],
        )
        for eid in counters:
            world.units[eid] = "kWh"
            world.state_classes[eid] = _SensorStateClass.TOTAL_INCREASING
        for eid in (*config["pv_input_sensors"], config["eps_sensor"]):
            world.units[eid] = "W"
            world.state_classes[eid] = _SensorStateClass.MEASUREMENT
        _install(monkeypatch, world)

        def fetch(_h: Any, eids: list[str], start: datetime, end: datetime) -> Any:
            return {
                eid: [
                    {"start": s, "mean": v}
                    for s, v in sorted(stats.get(eid, {}).items())
                    if start <= s and s + SLOT <= end
                ]
                for eid in eids
            }

        monkeypatch.setattr(_history, "_fetch_statistics", fetch)
        options = _on(
            {
                key: config[key]
                for key in (
                    "pv_input_sensors",
                    "grid_import_sensor",
                    "discharge_sensor",
                    "charge_sensor",
                    "grid_export_sensor",
                    "eps_sensor",
                )
            },
            on,
        )
        levels = {
            pv: NoiseLevels(gate, offset)
            for pv, gate, offset in zip(config["pv_input_sensors"], _GATES, _OFFSETS, strict=True)
        }
        start = min(stats["sensor.effy_battery_discharge_energy_power"])
        end = max(stats["sensor.effy_battery_discharge_energy_power"]) + SLOT
        activity = await _history.async_read_drain_activity(
            object(), options, start, end, noise=levels
        )
        energy, standby = await _history.async_read_efficiency_energy(object(), options, start, end)
        roles = _history.efficiency_roles(options)
        configured = [eid for eid in counters if eid]
        found: dict[str, list[int]] = {"charging": [0, 0], "discharging": [0, 0]}
        for slot in sorted(activity):
            known = energy.get(slot, {})
            if any(eid not in known for eid in configured):
                continue
            eff_slot = _calc["EffSlot"](
                start=slot,
                active=activity[slot],
                grid_import_kwh=known[roles.grid_import],
                discharge_kwh=known[roles.discharge],
                charge_kwh=known[roles.charge],
                grid_export_kwh=known[roles.grid_export],
                standby_kwh=standby.get(slot),
            )
            kind = _calc["classify_slot"](_calc["_significant_flow"](eff_slot, roles), roles)
            if kind is None:
                continue
            found[kind][0] += 1
            record = _calc["_eff_record"](eff_slot, kind)
            if record.standby_kwh is not None and record.energy_in > record.standby_kwh:
                found[kind][1] += 1
        return {kind: (pure, counted) for kind, (pure, counted) in found.items()}

    async def test_the_pure_slots_with_the_switch_off(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert await self._pure(monkeypatch, on=False) == {
            "charging": (1121, 1121),
            "discharging": (1382, 1380),
        }

    async def test_the_pure_slots_with_the_switch_on_mostly_daytime_discharge(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # ADR-030 reports 1,344 rising to about 2,064 by its own count; the real rule on this
        # fixture gives these figures, the rise being in discharge
        assert await self._pure(monkeypatch, on=True) == {
            "charging": (1277, 1277),
            "discharging": (3183, 3157),
        }
