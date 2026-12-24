"""CAP-16 acceptance: the PV noise levels, the noise-deducted series, the loss fit and the
switch (TASK-0064, ADR-030).

The pieces are tested one by one in the modules named below; this module checks that they add up,
on the real recalculation of the curated fixture (28 days of a real system, four PV strings) and
on the documents that describe the capability. Acceptance criteria of TASK-0064 and where each is
demonstrated:

1. *A fresh install with a PV input: the discovery runs once, the levels exist, the
   noise-deducted series has a history, ``sensor.effy_loss_fit`` shows the fit, and with the
   switch off no existing value differs from before CAP-16.*
   The discovery, the levels and their keeping: ``test_pv_noise_learning``,
   ``test_coordinator_noise_levels``. The series and its history: ``test_noise_deducted_sensor``,
   ``test_coordinator_noise_deducted``, ``test_pv_noise_deducted_series``. The fit and its
   sensor: ``test_loss_fit``, ``test_loss_publication``, ``test_coordinator_loss_fit``,
   ``test_offset_scoring*``. *No existing value differs with the switch off*:
   ``TestTheSwitchOff`` here, over every row the recalculation stores.
2. *The switch on and Re-calculate History pressed: the effective PV, the Loss and the PV share
   follow the noise-deducted values, the PV delta integrals take one negative step, and the
   standby, efficiency and battery machines use the same rule.*
   ``TestTheSwitchOn`` here (which series move, and the figures); the negative step:
   ``test_pv_noise_rewrite``, ``test_pv_noise_waterfall``; the machines:
   ``test_pv_noise_activity`` (1,344 pure slots rise to 2,064 on the fixture).
3. *ADR-018 decision 7, ADR-019 decision 2 and ADR-023 decision 12 say "with the switch off";
   ADR-023 decision 4 carries the switch-on rule.* ``TestTheAdrs``.
4. *The README, the glossary, the ADR index and the summary.* ``TestTheDocuments``.
5. *The whole suite passes.*
"""

from __future__ import annotations

import gzip
import json
import re
from pathlib import Path
from typing import Any

import pytest

from tests.replay import Replayed, replay
from tests.harness.history_recent_equivalence import _MODULES, _const
from tests.harness.pv_noise_replay import _FIXTURE, _GATES, _OFFSETS, _figures

NoiseLevels = _MODULES["calculation"].NoiseLevels
_ROOT = Path(__file__).resolve().parent.parent
_BASE = _ROOT / "custom_components" / "effy"


async def _run(
    monkeypatch: pytest.MonkeyPatch, *, switch: bool | None, levels: bool = True
) -> Replayed:
    """The fixture's history recalculation with the switch ``on``, ``off`` or absent from the
    configuration (what an entry saved before CAP-16 has), given the noise levels or not."""
    document = json.loads(gzip.decompress(_FIXTURE.read_bytes()))
    config = {k: v for k, v in document["config"].items() if k != _const.CONF_PV_NOISE_DEDUCTION}
    if switch is not None:
        config[_const.CONF_PV_NOISE_DEDUCTION] = switch
    document = {**document, "config": config}
    given = (
        {
            pv: NoiseLevels(gate, offset)
            for pv, gate, offset in zip(config["pv_input_sensors"], _GATES, _OFFSETS, strict=True)
        }
        if levels
        else None
    )
    return await replay(document, monkeypatch, noise=given)


def _moved(on: Replayed, off: Replayed) -> set[str]:
    """The statistic IDs of which at least one stored row differs between the two runs."""
    assert set(on.actual) == set(off.actual)
    return {
        key[1]
        for key, row in on.actual.items()
        if abs(row["mean"] - off.actual[key]["mean"]) > 1e-9
        or abs(row["state"] - off.actual[key]["state"]) > 1e-9
    }


class TestTheSwitchOff:
    async def test_no_stored_value_differs_from_the_version_before_cap16(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An entry without the switch and without levels is the version before CAP-16; the
        switch off, given the learned levels, must give the same bytes: every 5-minute and
        hourly row of the 28 days."""
        before = await _run(monkeypatch, switch=None, levels=False)
        off = await _run(monkeypatch, switch=False, levels=True)
        assert len(off.actual) == len(before.actual) > 100_000
        assert off.actual == before.actual
        assert off.result == before.result

    async def test_the_default_of_a_fresh_entry_is_off(self) -> None:
        constants: Any = _const
        assert constants.DEFAULT_PV_NOISE_DEDUCTION is False


class TestTheSwitchOn:
    # what the switch moves: the effective PV, the PV share and, through the loss they now take
    # a different share of, the BMS inputs; nothing else
    PV = {
        "sensor.effy_pv_string_1_power",
        "sensor.effy_pv_string_2_power",
        "sensor.effy_pv_string_3_power",
        "sensor.effy_pv_string_4_power",
    }
    SUM_AND_SHARE = {"sensor.effy_effective_pv_sum_now", "sensor.effy_pv_share_now"}
    BMS_INPUTS = {"sensor.effy_battery_discharge_energy", "sensor.effy_grid_import_energy"}

    async def test_only_the_pv_the_share_and_the_bms_inputs_follow_the_noise_deducted_values(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        off = await _run(monkeypatch, switch=False)
        on = await _run(monkeypatch, switch=True)
        moved = _moved(on, off)
        assert moved == self.PV | self.SUM_AND_SHARE | self.BMS_INPUTS
        kept = {key[1] for key in on.actual} - moved
        # the series the switch must leave alone: every smoothed and derived power, the outputs,
        # the EPS port and the household
        for expected in (
            "sensor.effy_pv_string_1_power_smoothed",
            "sensor.effy_battery_charge_energy_power",
            "sensor.effy_grid_export_energy_power",
            "sensor.effy_battery_discharge_energy_power",
            "sensor.effy_grid_import_energy_power",
            "sensor.effy_eps_power",
            "sensor.effy_household_consumption_now",
        ):
            assert expected in kept, expected
        assert all(
            sid.endswith("_smoothed") or "_power" in sid or "household" in sid or "eps" in sid
            for sid in kept
            if sid not in self.PV | self.SUM_AND_SHARE | self.BMS_INPUTS
        )

    async def test_the_loss_halves_and_the_pv_share_falls_to_about_a_tenth(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pv_off, loss_off, share_off = await _figures(monkeypatch, on=False)
        pv_on, loss_on, share_on = await _figures(monkeypatch, on=True)
        assert pv_on < 0.6 * pv_off
        assert 0.4 * loss_off < loss_on < 0.55 * loss_off
        assert 0.35 * share_off < share_on < 0.45 * share_off
        assert 9.0 <= share_on <= 10.0  # ADR-030 decision 6: about a tenth of the PV share


def _normalised(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("**", "")).lower()


def _section(path: str, heading: str) -> str:
    """The text of the ``### <heading>`` section of an ADR, up to the next heading."""
    text = (_ROOT / path).read_text("utf-8")
    start = text.index(heading)
    end = re.search(r"\n#{2,3} ", text[start + len(heading) :])
    return text[start : start + len(heading) + (end.start() if end else len(text))]


class TestTheAdrs:
    SWITCH_OFF = "with the pv noise switch of adr-030 off (the default)"

    def test_adr_018_decision_7_holds_with_the_switch_off(self) -> None:
        text = _normalised(_section("adr/018-standby-power-sensor.md", "### 7. The loss model"))
        assert "with the pv noise switch of adr-030 off" in text
        assert "with the switch on" in text and "noise-deducted value" in text

    def test_adr_019_decision_2_holds_with_the_switch_off(self) -> None:
        text = _normalised((_ROOT / "adr/019-input-sensors-split-by-role.md").read_text("utf-8"))
        assert "the calculation does not change (human), " + self.SWITCH_OFF in text

    def test_adr_023_decision_12_holds_with_the_switch_off(self) -> None:
        text = _normalised(
            _section("adr/023-battery-system-efficiency-sensors.md", "### 12. The loss model")
        )
        assert self.SWITCH_OFF in text

    def test_adr_023_decision_4_carries_the_switch_on_rule(self) -> None:
        text = _normalised(
            _section("adr/023-battery-system-efficiency-sensors.md", "### 4. Pure slots")
        )
        assert "with the pv noise switch of adr-030 off" in text
        assert "noise-deducted value is above 0 w" in text

    @pytest.mark.parametrize(
        "path",
        [
            "adr/018-standby-power-sensor.md",
            "adr/019-input-sensors-split-by-role.md",
            "adr/023-battery-system-efficiency-sensors.md",
        ],
    )
    def test_each_carries_a_dated_amendment_naming_adr_030(self, path: str) -> None:
        text = (_ROOT / path).read_text("utf-8")
        amendment = text[text.rindex("## Amendment — 2026-12-19") :]
        assert "ADR-030" in amendment and "Decided by:** human" in amendment


class TestTheDocuments:
    def test_the_readme_describes_the_options_the_sensors_and_the_button(self) -> None:
        readme = (_ROOT / "README.md").read_text("utf-8")
        for option in (
            "**Deduct the PV noise**",
            "**Noise level offset percentile**",
            "**Offset percentile search**",
            "**Offset percentile scoring slots**",
        ):
            assert option in readme, option
        for sensor in ("sensor.effy_loss_fit", "sensor.effy_<name>_noise_deducted"):
            assert sensor in readme, sensor
        for heading in (
            "### PV noise-deducted series",
            "### Which offset percentile fits your site?",
            "### The button and the PV noise (ADR-030)",
        ):
            assert heading in readme, heading
        assert "**With the noise switch on** (ADR-030 decision 8)" in readme
        assert "noise-reduced series" not in readme.lower()  # the glossary's avoided term

    def test_the_readme_lists_adr_030_in_its_adr_table(self) -> None:
        readme = (_ROOT / "README.md").read_text("utf-8")
        assert (
            "| [030](adr/030-pv-noise-gate-and-learned-deduction.md) | PV noise: a noise level "
            "per string and a noise-deducted series |"
        ) in readme
        assert (_ROOT / "adr/030-pv-noise-gate-and-learned-deduction.md").is_file()

    @pytest.mark.parametrize(
        "term",
        [
            "Noise level gate",
            "Noise level offset",
            "Silent slot",
            "Loss factor",
            "Constant loss",
            "Virtual output",
            "Noise-deducted series",
            "Noise-deducted value",
            "Source reading",
        ],
    )
    def test_the_glossary_defines_every_term_of_adr_030(self, term: str) -> None:
        glossary = (_ROOT / "GLOSSARY.md").read_text("utf-8")
        assert re.search(rf"^\*\*{re.escape(term)}\*\*:", glossary, re.MULTILINE), term

    def test_the_adr_summary_lists_adr_030_and_its_amendments(self) -> None:
        summary = (_ROOT / "tasks/adr-summary.md").read_text("utf-8")
        entry = summary[summary.index("- **ADR-030 (Accepted") :]
        entry = " ".join(entry[: entry.index("\n- **ADR-029")].split())
        for needle in (
            "amended 2026-12-17, 2026-12-18, 2026-12-19, 2026-12-20 and 2026-12-21",
            "noise level gate",
            "off by default",
            "`noise_offset_score`",
            "`noise_offset_search`",
            'hold "with the switch off"',
        ):
            assert needle in entry, needle

    def test_the_capability_is_marked_delivered(self) -> None:
        capability = (_ROOT / "tasks/adr-capability.md").read_text("utf-8")
        heading = next(line for line in capability.splitlines() if line.startswith("## CAP-16"))
        assert "delivered 2026-12-19" in heading and "TASK-0052 to TASK-0064" in heading

    def test_numpy_is_listed_once_with_the_task_that_added_it(self) -> None:
        dependencies = (_ROOT / "tasks/DEPENDENCIES.md").read_text("utf-8")
        assert len(re.findall(r"^## numpy\b", dependencies, re.MULTILINE)) == 1
        block = dependencies[dependencies.index("## numpy") :]
        assert "TASK-0060" in block[: block.index("\n## ", 5) if "\n## " in block[5:] else None]

    @pytest.mark.parametrize("language", ["en", "de"])
    def test_the_translations_name_every_option_in_both_flows(self, language: str) -> None:
        data = json.loads((_BASE / "translations" / f"{language}.json").read_text("utf-8"))
        for section, step in (("config", "user"), ("options", "init")):
            labels = data[section]["step"][step]["data"]
            for key in (
                "pv_noise_deduction",
                "noise_offset_percentile",
                "noise_offset_search",
                "noise_offset_score",
            ):
                assert labels[key], (language, section, key)
