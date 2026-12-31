"""Moved from ``test_pv_noise_replay.py``."""

from __future__ import annotations
import gzip
import json
from pathlib import Path
from typing import Any
import pytest
from tests.replay import replay
from tests.harness.history_recent_equivalence import patch_history, _MODULES, _const, _history

__all__ = ["NoiseLevels", "_FIXTURE", "_GATES", "_OFFSETS", "_figures"]

NoiseLevels = _MODULES["calculation"].NoiseLevels
_FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "debug_export"
    / "curated"
    / "history_20261204.json.gz"
)
_GATES = (17.5, 17.5, 9.5, 9.5)
_OFFSETS = (12.40, 11.72, 4.95, 7.29)


async def _figures(monkeypatch: pytest.MonkeyPatch, *, on: bool) -> tuple[float, float, float]:
    """``(effective PV kWh, Loss kWh, mean PV share %)`` of the replay with the switch ``on``
    or off, over every slot the run computed (the open slots are not written, but computed)."""
    document = json.loads(gzip.decompress(_FIXTURE.read_bytes()))
    config = {**document["config"], _const.CONF_PV_NOISE_DEDUCTION: on}
    document = {**document, "config": config}
    levels = {
        pv: NoiseLevels(gate, offset)
        for pv, gate, offset in zip(config["pv_input_sensors"], _GATES, _OFFSETS, strict=True)
    }
    losses: list[float] = []
    computed: list[Any] = []
    real_waterfall, real_compute = _history.distribute_loss, _history._compute_effective_slots

    def waterfall(inputs: Any, outputs: Any) -> Any:
        result = real_waterfall(inputs, outputs)
        losses.append(result.total_loss_w)
        return result

    async def compute(*args: Any, **kwargs: Any) -> Any:
        computed.append(await real_compute(*args, **kwargs))
        return computed[-1]

    patch_history(monkeypatch, "distribute_loss", waterfall)
    patch_history(monkeypatch, "_compute_effective_slots", compute)
    await replay(document, monkeypatch, noise=levels)
    per_sensor = computed[0][0]
    pv_sum = per_sensor[_const.PV_SUM_ENTITY_ID]["slot_values"]
    share = per_sensor[_const.PV_SHARE_ENTITY_ID]
    active = [value for slot, value in share["slot_values"] if share["weights"][slot] > 0]
    return (
        sum(value for _slot, value in pv_sum) * 5 / 60 / 1000,
        sum(losses) * 5 / 60 / 1000,
        sum(active) / len(active),
    )
