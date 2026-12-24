"""The export of 2026-12-21 replayed through the real code (ADR-030, TASK-0053 to TASK-0066).

28 days of the real system (four PV strings, a BMS with grid import, charge, discharge and grid
export counters, December, the switch on). Everything is computed once per module from the
fixture's cache alone (a read the file does not hold raises), the way the button's run did it,
and each test pins one figure of it. The fixture records the levels and the standby estimate the
rebuilds took in ``inputs``; this one, exported before they were recorded, has neither, so the
levels are learned again from the cache and the estimate is that of Effy's own standby statistic
(``tests/replay.py::replay_rebuild_inputs``). The first tests show both reproduce the export.
Its standby statistic holds a burst (``TestTheStandbyStatisticOfABurst``): the figures are those
with it judged against the held estimate; the ones the export recorded are pinned next to them.
"""

from __future__ import annotations

import asyncio
import functools
import gzip
import json
import time
from collections.abc import Awaitable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.fixture_support import compare_values
from tests.replay import (
    replay,
    replay_rebuild_inputs,
    written_rows,
    rebuild_time,
    with_bridged_raw_reads,
    with_estimated_soc_states,
    with_installed_capacity,
)
from tests.support import ExecutorHass, RaisingStorage
from tests.harness.history_recent_equivalence import _MODULES, _history
from tests.harness.history_write_only_changed import StoredRecorder, _install_ha_api

_calc, _inputs = _MODULES["calculation"], _MODULES["inputs"]
SLOT = timedelta(minutes=5)
STANDBY = "sensor.effy_standby_power"
_FIXTURE = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "debug_export"
    / "curated"
    / "history_20261221.json.gz"
)
PV = [f"sensor.pv_string_{n}_power" for n in range(1, 5)]
GRID_IMPORT = "sensor.grid_import_energy"
GRID_EXPORT = "sensor.grid_export_energy"
CHARGE = "sensor.battery_charge_energy"
DISCHARGE = "sensor.battery_discharge_energy"


@functools.cache
def _document() -> dict[str, Any]:
    """The fixture, read once for the module; no test changes it."""
    document: dict[str, Any] = json.loads(gzip.decompress(_FIXTURE.read_bytes()))
    return document


@dataclass
class Computed:
    """What the real code makes of the fixture, with the seconds each step took."""

    levels: dict[str, Any] = field(default_factory=dict)
    reference: float | None = None
    standby: dict[bool, Any] = field(default_factory=dict)  # by the switch
    kept: dict[bool, Any] = field(default_factory=dict)  # the same with the held estimate kept
    believed: dict[bool, Any] = field(default_factory=dict)  # efficiency, every standby believed
    believed_loss: Any = None
    believed_pinned: Any = None
    efficiency: dict[bool, Any] = field(default_factory=dict)
    pure: dict[bool, dict[str, tuple[int, int]]] = field(default_factory=dict)
    loss: Any = None
    pinned: Any = None
    published: Any = None
    offset: dict[str, Any] = field(default_factory=dict)
    offset_slots: list[Any] = field(default_factory=list)
    replayed: Any = None
    seconds: dict[str, float] = field(default_factory=dict)


def _config(switch: bool) -> dict[str, Any]:
    return {**_document()["config"], "pv_noise_deduction": switch}


async def _pure_slots(
    cache: Any,
    config: dict[str, Any],
    levels: dict[str, Any],
    switch: bool,
    standby_estimate: float | None = None,
) -> dict[str, tuple[int, int]]:
    """``{kind: (pure slots, pure slots that count)}`` over every slot of the window, through
    the activity reader and the efficiency machine's own rule: a slot counts when it has a
    standby value and its input energy is above it."""
    rows = _document()["cache"]["stats"][STANDBY]["rows"]
    start = datetime.fromisoformat(rows[0]["start"])
    end = datetime.fromisoformat(rows[-1]["start"]) + SLOT
    activity = await _history.async_read_drain_activity(
        object(), config, start, end, storage=cache, noise=levels if switch else None
    )
    energy, standby = await _history.async_read_efficiency_energy(
        object(), config, start, end, standby_estimate=standby_estimate, storage=cache
    )
    roles = _history.efficiency_roles(config)
    configured = [roles.grid_import, roles.discharge, roles.charge, roles.grid_export]
    found: dict[str, list[int]] = {"charging": [0, 0], "discharging": [0, 0]}
    for slot in sorted(activity):
        known = energy.get(slot, {})
        if any(eid not in known for eid in configured):
            continue
        eff_slot = _calc.EffSlot(
            start=slot,
            active=activity[slot],
            grid_import_kwh=known[roles.grid_import],
            discharge_kwh=known[roles.discharge],
            charge_kwh=known[roles.charge],
            grid_export_kwh=known[roles.grid_export],
            standby_kwh=standby.get(slot),
        )
        kind = _calc.classify_slot(_calc._significant_flow(eff_slot, roles), roles)
        if kind is None:
            continue
        found[kind][0] += 1
        record = _calc._eff_record(eff_slot, kind)
        if record.standby_kwh is not None and record.energy_in > record.standby_kwh:
            found[kind][1] += 1
    return {kind: (pure, counted) for kind, (pure, counted) in found.items()}


async def _compute(mp: pytest.MonkeyPatch) -> Computed:
    document = _document()
    ran_at = rebuild_time(document)
    cached = with_bridged_raw_reads(with_installed_capacity(with_estimated_soc_states(document)))
    recorder = StoredRecorder()
    _install_ha_api(mp, recorder)
    mp.setattr(_history, "get_recorder", lambda _hass: recorder)

    def cache_of(snapshot: dict[str, Any]) -> Any:
        return _history.Cache.from_snapshot(
            snapshot, RaisingStorage(), clock=lambda: ran_at, settle=_history.RECORDER_SETTLE
        )

    out = Computed()

    async def timed(name: str, step: Awaitable[Any]) -> Any:
        began = time.perf_counter()
        result = await step
        out.seconds[name] = time.perf_counter() - began
        return result

    cache = cache_of(cached["cache"])
    levels, out.reference = await timed("learn", replay_rebuild_inputs(cached, cache, ran_at))
    assert levels is not None
    out.levels = levels
    for switch in (False, True):
        config = _config(switch)
        replayed = await timed(
            f"standby_{switch}",
            _history.async_rebuild_standby(
                object(), config, ran_at, storage=cache, reference=out.reference, noise=levels
            ),
        )
        out.standby[switch] = replayed
        # the coordinator keeps the held estimate when the replay counted nothing, and hands that
        # one on (ADR-018 Amendment 2026-12-21)
        kept = _calc.drain_keep_estimate(replayed, _history.DrainState(estimate=out.reference))
        out.kept[switch] = kept
        out.efficiency[switch] = await timed(
            f"efficiency_{switch}",
            _history.async_rebuild_efficiency(
                object(),
                config,
                ran_at,
                storage=cache,
                noise=levels,
                standby_estimate=kept.estimate,
            ),
        )
        # the same believing every recorded standby, which is what the export's run did
        out.believed[switch] = await timed(
            f"believed_{switch}",
            _history.async_rebuild_efficiency(
                object(), config, ran_at, storage=cache, noise=levels
            ),
        )
        out.pure[switch] = await timed(
            f"pure_{switch}", _pure_slots(cache, config, levels, switch, kept.estimate)
        )
    config = _config(True)
    out.loss = await timed(
        "loss",
        _history.async_rebuild_loss(
            ExecutorHass(), config, ran_at, out.kept[True], levels, storage=cache
        ),
    )
    out.believed_loss = await timed(
        "believed_loss",
        _history.async_rebuild_loss(
            ExecutorHass(), config, ran_at, out.standby[True], levels, storage=cache
        ),
    )
    out.pinned = _calc.loss_pinned_fit(out.loss)
    out.believed_pinned = _calc.loss_pinned_fit(out.believed_loss)
    scales = await _history.async_read_pv_scales(object(), config, storage=cache)
    out.published = await timed(
        "loss_published",
        asyncio.to_thread(
            _calc.loss_published,
            out.loss,
            levels,
            [config["charge_sensor"], config["grid_export_sensor"]],
            ran_at.date().isoformat(),
            scales=scales,
        ),
    )
    # The scoring is a slot job's, not the button's: it reads the standby statistic up to the last
    # completed slot and finds nothing in the two hours after its last row. The export did not
    # read that far, so that read is declared empty.
    end = datetime.fromtimestamp(ran_at.timestamp() // 300 * 300, tz=ran_at.tzinfo)
    stats = cached["cache"]["stats"]
    scoring = {
        **cached["cache"],
        "stats": {**stats, STANDBY: {**stats[STANDBY], "obtained": end.isoformat()}},
    }
    out.offset_slots = await timed(
        "offset_slots",
        _history.async_read_offset_scoring_slots(
            object(), config, ran_at, storage=cache_of(scoring), reference=out.reference
        ),
    )
    out.offset = await timed(
        "offset_search",
        asyncio.to_thread(
            _calc.noise_offset_published,
            out.offset_slots,
            _inputs.noise_offset_search(config),
            _inputs.noise_offset_percentile(config),
            ran_at.date().isoformat(),
            _inputs.noise_offset_score(config),
        ),
    )
    out.replayed = await timed("history_recalculation", replay(document, mp, noise=levels))
    return out


@functools.cache
def _computed() -> Computed:
    with pytest.MonkeyPatch.context() as mp:
        return asyncio.run(_compute(mp))


class TestTheExportAsWritten:
    def test_the_options_are_those_of_the_source_export(self) -> None:
        config = _document()["config"]
        assert _inputs.pv_noise_deduction_on(config) is True
        assert _inputs.noise_offset_percentile(config) == 20
        assert _inputs.noise_offset_search(config) == "wider_gap"
        assert _inputs.noise_offset_score(config) == "pv_slots"
        assert config["max_history_days"] == 28.0
        assert config["pv_input_sensors"] == PV

    def test_28_days_of_five_minute_slots_with_the_raw_maximum_of_the_pv_strings(self) -> None:
        stats = _document()["cache"]["stats"]
        for pv in PV:
            rows = stats[pv]["rows"]
            assert len(rows) == 8026  # of 8089 slots: eight gaps of an outage each
            assert all(row["max"] >= row["mean"] for row in rows)
        assert len(stats["sensor.effy_battery_discharge_energy_power"]["rows"]) == 8089

    def test_the_learned_levels_and_the_standby_estimate_reproduce_the_rebuilds_it_recorded(
        self,
    ) -> None:
        computed = _computed()
        summary = _history.run_feed.__globals__["rebuild_summary"]
        stored = _document()["result"]["rebuilds"]
        assert compare_values(stored["standby"], summary(computed.standby[True])) == []
        # the stored efficiency was regenerated with the standby judged (ADR-018 Amendment
        # 2026-12-21); what the export first recorded is pinned in
        # ``TestTheStandbyStatisticOfABurst``
        assert compare_values(stored["efficiency"], summary(computed.efficiency[True])) == []

    def test_the_history_recalculation_reproduces_every_row_it_wrote(self) -> None:
        # the anonymized fixture lost the record of which rows were unchanged, so the replay
        # writes all of them: the rows the live run wrote (2,386, among them the effective PV
        # sum with the learned levels) are a subset of them, to the value
        replayed = _computed().replayed
        expected = written_rows(_document())
        assert len(expected) == 2386
        assert len(replayed.actual) > 200_000
        assert [key for key in expected if key not in replayed.actual] == []
        for key, row in expected.items():
            assert replayed.actual[key]["mean"] == pytest.approx(row["mean"], rel=1e-9, abs=1e-9)
            assert replayed.actual[key]["state"] == pytest.approx(row["state"], rel=1e-9, abs=1e-9)


class TestTheLearnedNoiseLevels:
    """The maximum of an awake silent slot is the gate (its mode in the histogram), the p20 of
    the silent slots' means is the offset: ADR-030 decisions 2 and 6."""

    GATES = (17.0, 16.0, 10.0, 10.0)
    OFFSETS = (12.5513, 12.1554, 7.7618, 7.4734)
    SILENT_SLOTS = (873, 897, 913, 801)

    def test_the_gates_are_the_live_ceilings_and_the_offsets_sit_below_them(self) -> None:
        levels = _computed().levels
        assert list(levels) == PV
        for pv, gate, offset in zip(PV, self.GATES, self.OFFSETS, strict=True):
            assert levels[pv].gate == gate
            assert levels[pv].offset == pytest.approx(offset, abs=1e-3)
            assert 0.0 < levels[pv].offset < levels[pv].gate

    def test_every_gate_is_the_mode_of_the_histogram_it_was_read_from(self) -> None:
        for pv, gate, silent in zip(PV, self.GATES, self.SILENT_SLOTS, strict=True):
            histogram = _computed().levels[pv].histogram
            assert sum(histogram) == silent
            assert histogram.index(max(histogram)) == gate  # one bin per watt, bin 0 is 0 W

    def test_the_window_is_full(self) -> None:
        ran_at = rebuild_time(_document())
        first = min(
            datetime.fromisoformat(r["start"]) for r in _document()["cache"]["stats"][PV[0]]["rows"]
        )
        assert ran_at - first >= timedelta(days=28)


class TestThePureSlots:
    """Pure slots: only the two counters of one process flow. The switch moves slots between
    "a PV string is active" and "none is", so charging gains a little and daytime discharge a
    great deal."""

    def test_with_the_switch_off(self) -> None:
        assert _computed().pure[False] == {"charging": (1044, 897), "discharging": (995, 842)}

    def test_with_the_switch_on_discharging_has_more_than_twice_as_many(self) -> None:
        assert _computed().pure[True] == {"charging": (1111, 964), "discharging": (2424, 2099)}

    def test_the_standby_machine_counts_no_interval_against_the_held_estimate(self) -> None:
        for switch in (False, True):
            assert _computed().standby[switch].count == 0
            assert _computed().standby[switch].estimate is None


class TestTheLossFit:
    """Stage 1 fits the slots without a PV contribution, stage 2 the slots with one, pinned at
    the stage 1 values (ADR-030 decision 5, Amendment 2026-12-21)."""

    def _inputs(self) -> dict[str, dict[str, Any]]:
        inputs: dict[str, dict[str, Any]] = _computed().published.attributes["inputs"]
        return inputs

    def test_stage_1_has_seven_times_the_slots_of_stage_2_in_december(self) -> None:
        attributes = _computed().published.attributes
        assert (attributes["stage_1_slots"], attributes["stage_2_slots"]) == (3833, 591)
        assert attributes["stage_2_pinned"] == sorted([GRID_IMPORT, DISCHARGE, CHARGE, GRID_EXPORT])
        assert _computed().loss.pv_inputs == tuple(PV)

    def test_stage_1_factors_of_the_four_counters(self) -> None:
        inputs, outputs = self._inputs(), _computed().published.attributes["outputs"]
        assert inputs[GRID_IMPORT]["a"] == pytest.approx(0.9209, abs=1e-3)
        assert inputs[GRID_IMPORT]["a_interval"] == pytest.approx([0.914, 0.9246], abs=0.01)
        assert inputs[GRID_IMPORT]["slots"] == 1602
        assert inputs[DISCHARGE]["a"] == pytest.approx(0.9565, abs=1e-3)
        assert not inputs[DISCHARGE]["a_at_bound"]
        assert inputs[DISCHARGE]["a_interval"] == pytest.approx([0.946, 0.9702], abs=0.01)
        assert inputs[DISCHARGE]["slots"] == 3242
        # only the product of an input's and an output's factor is identified: the solver puts
        # it on the input, so the outputs sit at their bound (Amendment 2026-12-21)
        assert outputs[CHARGE]["a"] == 1.0 and outputs[CHARGE]["slots"] == 1681
        assert outputs[GRID_EXPORT]["a"] == 1.0 and outputs[GRID_EXPORT]["slots"] == 2243
        for element in (GRID_IMPORT, DISCHARGE):
            assert inputs[element]["c"] == 0.0 and inputs[element]["c_at_bound"]
            assert inputs[element]["stage"] == 1

    def test_stage_2_factors_per_pv_string_and_how_few_slots_the_last_two_rest_on(self) -> None:
        inputs = self._inputs()
        assert [(inputs[pv]["stage"], inputs[pv]["slots"]) for pv in PV] == [
            (2, 506),
            (2, 585),
            (2, 83),
            (2, 1),
        ]
        assert [inputs[pv]["a"] for pv in PV] == pytest.approx([0.8118, 1.0, 0.9362, 0.0], abs=1e-3)
        assert [inputs[pv]["a_at_bound"] for pv in PV] == [False, True, False, True]
        assert inputs[PV[2]]["a_interval"] == [0.0, 1.0]  # nothing is known of string 3's factor
        assert all("c" not in inputs[pv] for pv in PV)

    def test_the_fitted_offsets_next_to_the_learned_ones(self) -> None:
        inputs = self._inputs()
        fitted = [inputs[pv]["noise_offset_fitted"] for pv in PV]
        assert fitted == pytest.approx([14.3685, 4.7493, 5.5815, 7.4734], abs=1e-3)
        learned = [inputs[pv]["noise_level_offset"] for pv in PV]
        assert learned == pytest.approx([12.5513, 12.1554, 7.7618, 7.4734], abs=1e-3)
        assert [inputs[pv]["noise_offset_fitted_at_bound"] for pv in PV] == [False] * 4
        # string 4's single slot gives no information: its fitted offset is its learned one
        assert inputs[PV[3]]["noise_offset_fitted_interval"] == [fitted[3], fitted[3]]

    def test_the_noise_levels_are_published_with_the_histogram_they_were_read_from(self) -> None:
        inputs = self._inputs()
        for pv in PV:
            assert inputs[pv]["noise_level_gate"] == _computed().levels[pv].gate
            assert inputs[pv]["noise_histogram"] == list(_computed().levels[pv].histogram)


class TestTheEfficiencies:
    """Measured by the pure runs, and with the switch on read from the pinned stage 1 factors of
    the path."""

    def _reading(self, kind: str, *, switch: bool) -> Any:
        run = _computed().efficiency[switch]
        charging = kind == "charging"
        path = (GRID_IMPORT, CHARGE) if charging else (DISCHARGE, GRID_EXPORT)
        return _calc.efficiency_reading(
            run.charge if charging else run.discharge, _computed().pinned, path, switch
        )

    def test_the_measured_efficiencies_with_the_switch_off_and_on(self) -> None:
        summary = _history.run_feed.__globals__["rebuild_summary"]
        off, on = summary(_computed().efficiency[False]), summary(_computed().efficiency[True])
        assert (off["charging_percent"], off["charging_counted_runs"]) == (93.021173, 58)
        assert (off["discharging_percent"], off["discharging_counted_runs"]) == (96.992863, 20)
        assert (on["charging_percent"], on["charging_counted_runs"]) == (92.961393, 59)
        assert (on["discharging_percent"], on["discharging_counted_runs"]) == (95.849768, 35)
        assert on["discharging_counted_kwh"] == pytest.approx(22.0480, abs=1e-3)

    def test_with_the_switch_on_the_charge_is_the_product_of_the_stage_1_factors(self) -> None:
        reading = self._reading("charging", switch=True)
        assert reading.basis == "loss_fit"
        assert reading.factors == pytest.approx({GRID_IMPORT: 0.92089, CHARGE: 1.0}, abs=1e-4)
        assert reading.value == pytest.approx(0.92089, abs=1e-4)
        assert reading.measured == pytest.approx(0.929614, abs=1e-5)
        assert reading.slots == 1602

    def test_the_discharge_by_the_loss_fit_is_below_100_percent_and_off_the_bound(self) -> None:
        reading = self._reading("discharging", switch=True)
        assert reading.basis == "loss_fit"
        assert reading.factors == pytest.approx({DISCHARGE: 0.95648, GRID_EXPORT: 1.0}, abs=1e-4)
        assert reading.value == pytest.approx(0.956476, abs=1e-5)
        assert reading.measured == pytest.approx(0.958498, abs=1e-5)
        assert reading.slots == 2243

    def test_with_the_switch_off_the_measurement_stays(self) -> None:
        for kind, measured in (("charging", 0.930212), ("discharging", 0.969929)):
            reading = self._reading(kind, switch=False)
            assert reading.basis == "measured"
            assert reading.value == pytest.approx(measured, abs=1e-5)


class TestTheStandbyStatisticOfABurst:
    """Why the discharge efficiency was above 100 % (ADR-018 Amendment 2026-12-21): from the
    export's 2.4 days after a heating burst the recorded standby is 233 W where the machine
    holds 1.8 W (the Effy of that day counted the burst: ADR-018 Amendment 2026-12-08). Believed,
    it nets most of a low-power slot's discharge away; judged against the held estimate, the
    slots are left out."""

    def test_the_recorded_standby_sits_at_233_w_for_715_slots_against_a_held_1_8_w(self) -> None:
        rows = _document()["cache"]["stats"][STANDBY]["rows"]
        burst = [row for row in rows if row["mean"] > 5.0]
        assert len(burst) == 715
        assert (burst[0]["start"], burst[-1]["start"]) == (
            "2026-02-28T19:25:00+00:00",
            "2026-03-03T06:55:00+00:00",
        )
        assert sum(row["mean"] == 233.0 for row in burst) == 679
        assert _computed().kept[True].estimate == 1.8

    def test_believing_it_gives_what_the_export_first_recorded_and_more_than_100_percent(
        self,
    ) -> None:
        # the fixture's stored rebuilds were regenerated with the standby judged; the figures
        # the live run of 2026-12-21 recorded were 100.741105 % (41 runs, 23.9185 kWh)
        summary = _history.run_feed.__globals__["rebuild_summary"]
        believed = summary(_computed().believed[True])
        assert (believed["discharging_percent"], believed["discharging_counted_runs"]) == (
            100.741105,
            41,
        )
        assert believed["discharging_counted_kwh"] == pytest.approx(23.9185, abs=1e-3)
        off = summary(_computed().believed[False])
        assert (off["charging_percent"], off["discharging_percent"]) == (96.625464, 101.791945)

    def test_believing_it_pins_the_loss_fit_of_the_discharge_at_its_bound(self) -> None:
        run = _computed().believed[True]
        reading = _calc.efficiency_reading(
            run.discharge, _computed().believed_pinned, (DISCHARGE, GRID_EXPORT), True
        )
        assert (reading.basis, reading.value) == ("loss_fit", 1.0)
        assert reading.measured == pytest.approx(1.00741, abs=1e-4)
        assert reading.factors == {DISCHARGE: 1.0, GRID_EXPORT: 1.0}
        charge = _calc.efficiency_reading(
            run.charge, _computed().believed_pinned, (GRID_IMPORT, CHARGE), True
        )
        assert charge.value == pytest.approx(0.94927, abs=1e-4)

    def test_judged_the_slots_of_the_burst_are_left_out_and_nothing_else(self) -> None:
        judged, believed = _computed().efficiency[True], _computed().believed[True]
        assert judged.discharge.counted_kwh < believed.discharge.counted_kwh
        assert judged.charge.counted_kwh < believed.charge.counted_kwh
        assert judged.first_slot == believed.first_slot


class TestTheOffsetScoring:
    """The walk-forward scoring of the offset percentile candidates (ADR-030 decision 6,
    Amendment 2026-12-18), "wider gap" on the PV slots."""

    def test_the_slots_it_works_on(self) -> None:
        # the fit slots are without the 715 slots of the standby burst, like the loss fit
        # (ADR-018 Amendment 2026-12-21); the silent ones among them still teach the levels
        slots = _computed().offset_slots
        assert len(slots) == 7445
        assert sum(not slot.fit for slot in slots) == 320
        assert sum(slot.silent for slot in slots) == 3075
        assert {pv for slot in slots for pv in slot.pv_maxima} == set(PV)

    def test_the_search_ends_at_p22_and_the_percentile_in_use_scores_almost_as_well(self) -> None:
        offset = _computed().offset
        assert (offset["algorithm"], offset["score_slots"]) == ("wider_gap", "pv_slots")
        assert (offset["in_use"], offset["best"]) == (20, 22)
        assert (offset["days"], offset["slots"]) == (16, 1086)
        scores = dict(offset["candidates"])
        assert list(scores) == [0, 12, 18, 19, 20, 21, 22, 23, 25, 31, 37, 50, 75, 100]
        assert scores[22] == min(scores.values()) == pytest.approx(72785.9, rel=1e-6)
        assert scores[20] == pytest.approx(72868.9, rel=1e-6)
        assert scores[100] == pytest.approx(301288.5, rel=1e-6)
        # p18 to p50 differ by 0.5 % at most: December cannot tell them apart
        spread = max(scores[d] for d in (18, 19, 20, 21, 22, 23, 25, 31, 37, 50))
        assert spread < 1.006 * scores[22]


class TestTheCost:
    def test_no_step_over_28_days_takes_longer_than_half_a_minute(self) -> None:
        # about 10 s for the 200 resamples of the loss fit's intervals, 5 s for the whole
        # history recalculation (212,000 rows), under a second for each of the others
        seconds = _computed().seconds
        assert set(seconds) >= {"learn", "loss", "loss_published", "offset_search"}
        assert max(seconds.values()) < 30.0, seconds
