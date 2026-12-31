"""The curated fixture replayed with the noise switch off and on (TASK-0057, ADR-030 decision 8).

The 28 days of the real system through the real history recalculation. The figures are pinned
from this replay (the ADR gives ranges). The noise levels are those of ADR-030 decision 6, the
variant "gate at the live ceiling, deduct p20": the screenshot's ceilings as the gates and the
p20 of the silent-slot means as the offsets (``test_pv_noise_learning`` learns the offsets from
the same rows). The PV share is the mean over the slots in which something fed an output (a
slot with no effective input has a share of 0 and no weight).
"""

from __future__ import annotations
import gzip
import json
from datetime import datetime, timedelta, timezone
from typing import Any
import pytest
from tests.support import FakeClock, FakeStorage
from tests.harness.history_recent_equivalence import patch_history, _history
from tests.harness.pv_noise_replay import (
    NoiseLevels,
    _FIXTURE,
    _GATES,
    _OFFSETS,
    _figures,
)


class TestTheCuratedFixture:
    async def test_with_the_switch_off_the_figures_are_those_of_the_raw_waterfall(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        effective_pv, loss, share = await _figures(monkeypatch, on=False)
        assert effective_pv == pytest.approx(5.93, abs=0.01)  # ADR-030: 5.96 kWh
        assert loss == pytest.approx(17.84, abs=0.01)  # ADR-030: 17.95 kWh
        assert share == pytest.approx(23.03, abs=0.05)  # ADR-030: 23.2 %

    async def test_with_the_switch_on_the_loss_halves_and_the_pv_share_falls_to_about_a_tenth(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        effective_pv, loss, share = await _figures(monkeypatch, on=True)
        assert effective_pv == pytest.approx(3.26, abs=0.01)  # ADR-030 decision 6: 3.28 kWh
        assert loss == pytest.approx(8.51, abs=0.01)  # ADR-030 decision 6: 8.34 kWh
        assert share == pytest.approx(9.54, abs=0.05)  # ADR-030 decision 6: 9.7 %
        assert 9.0 <= share <= 10.0


def _pv_readings(document: dict[str, Any]) -> dict[str, list[tuple[datetime, str]]]:
    """Raw states of the four strings, made from the fixture's 5-minute means (it holds no raw
    PV states): three readings per slot, built on the slot's mean but not constant, so the time
    weighting counts. The same states are what both the live and the past code read."""
    states: dict[str, list[tuple[datetime, str]]] = {}
    for pv in document["config"]["pv_input_sensors"]:
        readings: list[tuple[datetime, str]] = []
        for row in document["cache"]["stats"][pv]["rows"]:
            start = datetime.fromisoformat(row["start"])
            mean = row["mean"]
            for seconds, factor in ((1, 1.2), (101, 0.7), (221, 1.0)):
                readings.append((start + timedelta(seconds=seconds), f"{mean * factor:.1f}"))
        states[pv] = readings
    return states


class TestThePastSeriesOnTheCuratedFixture:
    async def test_the_past_slot_means_equal_what_the_live_code_gives_for_the_same_readings(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        document = json.loads(gzip.decompress(_FIXTURE.read_bytes()))
        config = document["config"]
        ran_at = datetime.fromisoformat(document["inputs"]["ran_at"])
        levels = {
            pv: NoiseLevels(gate, offset)
            for pv, gate, offset in zip(config["pv_input_sensors"], _GATES, _OFFSETS, strict=True)
        }
        storage = FakeStorage(FakeClock(ran_at))
        storage.retention = 60
        for pv, readings in _pv_readings(document).items():
            storage.units[pv] = "W"
            storage.events[pv] = [(ts, state, ts) for ts, state in readings]
        written: list[dict[str, dict[str, Any]]] = []

        async def write(hass: Any, store: Any, series: dict[str, Any], **options: Any) -> int:
            written.append({sid: dict(info) for sid, info in series.items()})
            return 0

        patch_history(monkeypatch, "_write_and_forget", write)

        await _history.async_push_noise_deducted_history(
            object(), config, levels, ran_at, storage=storage, force=True
        )
        [past] = written
        written.clear()
        last = ran_at - timedelta(hours=3)
        for minutes in range(0, 3 * 60, 5):  # the slot jobs of the last three hours
            now = last + timedelta(minutes=minutes, seconds=7)
            await _history.async_update_noise_deducted(
                object(), config, levels, now, storage=storage
            )
        live: dict[str, dict[datetime, float]] = {}
        for call in written:
            for sid, info in call.items():
                for slot, value in info["slot_values"]:
                    assert (
                        live.setdefault(sid, {}).setdefault(slot, value) == value
                    )  # every job agrees

        assert set(past) == {_history._effy_noise_deducted_entity_id(pv) for pv in levels}
        for sid, slots in live.items():
            assert len(slots) >= 34
            past_slots = dict(past[sid]["slot_values"])
            assert slots == pytest.approx({slot: past_slots[slot] for slot in slots})
        # the whole 28 days of the window: from the first whole hour to the last completed slot
        rows = {sid: dict(info["slot_values"]) for sid, info in past.items()}
        for slots in rows.values():
            assert len(slots) == 28 * 288 - 7  # from 16:00, the first whole hour of the window
            assert min(slots) == datetime(2026, 2, 15, 16, 0, tzinfo=timezone.utc)
            assert max(slots) == datetime(2026, 3, 15, 15, 20, tzinfo=timezone.utc)
