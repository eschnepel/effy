"""Re-calculate History with the switch on rewrites the stored slots noise-deducted and books the
difference once (TASK-0059, ADR-030 decisions 3, 8 and 9, ADR-024, ADR-027 decision 1).

The REAL ``history.py`` against the stateful recorder of ``test_history_write_only_changed``:
the stored history of a switch-off run, then the button's run with the switch on and levels.
The power-family input of that world reads 300 W rising by 10 W per slot; its levels here put
every reading above the gate, so every one of its slots loses the offset. The world has no
loss (the outputs exceed the inputs), so the effective value of the input is its reading and
the deduction shows in the stored row. That the levels are relearned before the run is the
coordinator's (``test_coordinator_noise_levels``); that saving the switch starts no
recalculation is pinned by ``test_formula_signature``.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from tests.harness.history_phase_timing import NOW as NOW_FOR_JOB
from tests.harness.history_phase_timing import OUT, PV, PW, _readings
from tests.harness.history_phase_timing import _opts as _plain_options
from tests.harness.history_recent_equivalence import _const, _history, _options
from tests.harness.history_write_only_changed import StoredRecorder, _rig
from tests.harness.pv_delta_values import EFF_PV, EFF_PW, _energy, _rows

NoiseLevels = _history.NoiseLevels
OFFSET = 20.0
LEVELS = {PW: NoiseLevels(gate=100.0, offset=OFFSET)}
SLOT = timedelta(minutes=5)


def _lossless_rig(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, StoredRecorder]:
    world, recorder = _rig(monkeypatch)
    world.energy[PV] = _readings(100.0, 0.05)
    world.energy[OUT] = _readings(50.0, 0.5)
    return world, recorder


def _options_for(on: bool) -> dict[str, Any]:
    return {**_options([PV, PW], [OUT]), _const.CONF_PV_NOISE_DEDUCTION: on}


async def _run(on: bool, noise: Any = LEVELS) -> Any:
    """What the button runs: one full history recalculation with the levels the coordinator
    holds (it has just relearned them)."""
    return await _history.async_recalculate_history(object(), _options_for(on), noise=noise)


def _changed(recorder: StoredRecorder, before: dict[datetime, float], sid: str) -> list[datetime]:
    return sorted(ts for ts, value in _rows(recorder, sid).items() if before.get(ts) != value)


class TestAStoredHistoryOfTheSwitchOffThenTheButtonWithItOn:
    async def test_the_stored_slots_are_rewritten_noise_deducted(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _world, recorder = _lossless_rig(monkeypatch)
        await _run(False)
        before = _rows(recorder, EFF_PW)
        await _run(True)
        after = _rows(recorder, EFF_PW)
        assert set(after) == set(before)
        # a toggling-free string above its gate loses the offset in every slot it has a reading
        lowered = [ts for ts in before if after[ts] < before[ts]]
        assert len(lowered) >= 18
        assert all(before[ts] - after[ts] == pytest.approx(OFFSET, abs=1.0) for ts in lowered)

    async def test_the_difference_is_booked_once_as_a_negative_step_from_the_old_values(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _world, recorder = _lossless_rig(monkeypatch)
        await _run(False)
        before = _rows(recorder, EFF_PW)
        deltas = (await _run(True))[4]
        assert deltas is not None
        assert deltas[PW][1] == "Wh"
        assert deltas[PW][0] < 0
        assert deltas[PW][0] == pytest.approx(_energy(_rows(recorder, EFF_PW), before))
        lowered = [ts for ts, value in _rows(recorder, EFF_PW).items() if value < before[ts]]
        assert deltas[PW][0] == pytest.approx(-OFFSET * len(lowered) * 5 / 60)
        # a run on top books nothing more: the history already is what the switch says
        again = (await _run(True))[4]
        assert again is not None and again[PW][0] == 0.0

    async def test_rows_that_are_unchanged_are_not_written_again_and_the_run_says_from_when(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _world, recorder = _lossless_rig(monkeypatch)
        await _run(False)
        before = {sid: _rows(recorder, sid) for sid in (EFF_PV, EFF_PW)}
        written, recalculated_from, *_rest = await _run(True)
        changed = sorted(ts for sid in before for ts in _changed(recorder, before[sid], sid))
        assert written >= len(_changed(recorder, before[EFF_PW], EFF_PW)) > 0
        assert recalculated_from is not None
        first = changed[0]
        # the earliest change; a changed hourly row counts from the first slot of its hour
        assert first.replace(minute=0) <= recalculated_from <= first
        # the run on top rewrites nothing
        written_again, from_again, *_rest = await _run(True)
        assert written_again == 0 and from_again is None

    async def test_a_second_press_with_the_same_levels_changes_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _world, recorder = _lossless_rig(monkeypatch)
        await _run(False)
        await _run(True)
        stored = {key: dict(row) for key, row in recorder.rows.items()}
        await _run(True)
        assert {key: dict(row) for key, row in recorder.rows.items()} == stored


class TestWithoutThePress:
    async def test_with_the_switch_on_the_slot_job_leaves_the_older_history_as_it_is(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Only the slots it computes now are written noise-deducted (ADR-030 decision 9): the
        recent window and a counter jump's lookback, never the rest of the stored history."""
        _world, recorder = _lossless_rig(monkeypatch)
        await _run(False)
        before = _rows(recorder, EFF_PW)
        now = NOW_FOR_JOB
        await _history.async_recalculate_recent(object(), _options_for(True), now, noise=LEVELS)
        changed = _changed(recorder, before, EFF_PW)
        assert changed  # the slots it computes are noise-deducted from now on
        assert min(changed) >= now - timedelta(minutes=35)
        older = [ts for ts in before if ts < now - timedelta(minutes=35)]
        assert len(older) >= 15 and all(_rows(recorder, EFF_PW)[ts] == before[ts] for ts in older)


class TestTheButtonWithTheSwitchOff:
    async def test_the_run_is_todays_run_and_no_stored_row_differs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The levels are relearned with the switch off too, but the run ignores them."""
        _world, recorder = _lossless_rig(monkeypatch)
        await _run(False, noise=None)
        stored = {key: dict(row) for key, row in recorder.rows.items()}
        written, recalculated_from, _touched, _last, deltas = await _run(False)
        assert written == 0 and recalculated_from is None
        assert deltas is not None and deltas[PW][0] == 0.0
        assert {key: dict(row) for key, row in recorder.rows.items()} == stored

    async def test_the_options_of_the_world_are_the_plain_ones_with_the_switch_added(
        self,
    ) -> None:
        assert _options_for(False) == {**_plain_options(), _const.CONF_PV_NOISE_DEDUCTION: False}
