# ADR-030 – PV Noise: a Noise Level per String and a Noise-Deducted Series

**Date:** 2026-12-11 **Status:** Accepted by the human on 2026-12-14. Decisions
marked *(human)* were taken by the human in a grill session on 2026-12-11, in
review comments on 2026-12-12 and 2026-12-13, and in a second grill session on
2026-12-14 with live data. On the last turn of 2026-12-13 the human also
declared the remaining open questions settled; they are recorded as accepted as
proposed and marked *(human, as proposed)*. Decisions marked *(proposed)* are
the Lead Agent's recommendation. Evidence comes from the curated fixture
`tests/fixtures/debug_export/curated/history_20261204.json.gz` (28 days of
5-minute means, anonymised, real period November to early December), from one
screenshot of raw readings supplied by the human, and from the live recorder of
the human's site (28 days of 5-minute `mean`, `min` and `max`, 2026-11-16 to
2026-12-14; see *Live evidence* under decision 6). Terms follow `GLOSSARY.md`;
the new terms of decision 11 are in the glossary.

---

## Context

**What Effy does with a PV reading today.** A PV input is a power-family sensor
and goes through the smoothed series (gaps bridged). `distribute_loss`
(`calculation.py`) treats every input whose value is above exactly 0 W as
*active* and gives it an equal loss share (ADR-001). ADR-023 decision 4 made the
same choice for the pure-slot test: any non-zero PV or EPS reading disqualifies
a slot, "no new tolerance".

**What the strings report.** The human's screenshot of raw readings (one
morning) shows what the 5-minute means only hint at. Whenever its MPPT is awake,
a string with no real power toggles between 0 W and a ceiling: about 17 to 18 W
for strings 1 and 2, about 9 to 10 W for strings 3 and 4. A string that carries
real power rises smoothly above its ceiling (up to 66 W that morning) with no
toggling. Strings 3 and 4 keep toggling all the time, also while strings 1 and 2
carry real PV; during the morning one of strings 1 and 2 carried the load while
the other toggled. The 5-minute means of that toggling look like a constant
plateau.

| String | Plateau in 5-minute means, median / p95 of silent-slot readings | Raw ceiling (screenshot) | Real PV above it (fixture) |
| -- | -- | -- | -- |
| 1 | 14 W / 16.0 W | about 17–18 W | up to about 98 W |
| 2 | 13.5 W / 16.1 W | about 17–18 W | up to about 114 W |
| 3 | 8 W / 8.7 W (about 6 W at night on 11 % of slots) | about 9–10 W | up to about 24 W |
| 4 | 8.4 W / 8.9 W | about 9–10 W | never above about 11 W |

*Silent slot* (glossary): in the derived series no output has flow and the EPS
sensor is silent; the definition differs by the source it looks at. For the
noise logic (used here) the source is the PV inputs and at most one BMS input
(discharge, grid import) has flow; the standby logic uses the BMS inputs as its
source, requires exactly one of them to have flow and no PV input to be active,
and calls a span of such slots a drain interval. 1,734 of 8,089 slots (1,658
with all four series 0); the levels below change by at most 0.2 W between the
two definitions of the noise logic (derived series or counter jumps). A
percentile of the 5-minute means is below the raw ceiling, because a toggling
reading averages below its ceiling. The upper edge of the plateau is stable
within ±0.3 W from week to week; its extreme maximum is not (real PV in the
tail), so a percentile is used, not the maximum.

**The toggling has to be removed to close the energy balance.** In the 657 slots
where only PV feeds the outputs, `charge + export` against the PV sum crosses
zero at about 40 W (hinge fit 40.0 W, 95 % CI 38.5 to 41.0, slope 1.016).
Without a deduction the slope is 0.545 and the residual is four times larger.
All four strings contribute, including string 4. The screenshot suggests the
offset in the sum is mostly the toggling of the strings that do not carry power
at that moment, not an offset inside a string that does. That favours clipping
each string at its own noise level over deducting a fraction of it.

**Effect on Effy's own series if the rest of Effy reads the noise-deducted
values (verbatim waterfall, 28 days, 5-minute means).**

|  | Raw PV readings | Effective PV | Total loss | Mean PV share |
| -- | -- | -- | -- | -- |
| Today | 15.02 kWh | 5.96 kWh | 17.95 kWh | 23.2 % |
| Each string clipped at the p95 of its 5-minute means (16.0 / 16.1 / 8.7 / 8.9 W) |  | 2.85 kWh | 8.23 kWh | 9.3 % |
| Each string clipped at the live ceiling (screenshot proxy 17.5 / 17.5 / 9.5 / 9.5 W) |  | 2.68 kWh | 8.15 kWh | 8.9 % |

About half of today's Loss figure and more than half of today's effective PV
energy in this window is the toggling.

**Effect on the ADR-023 estimators.** With the noise level as the threshold,
their pure-slot test would count 720 more slots (2,064 instead of 1,344), mostly
daytime discharge. **The current implementation of these estimators is not
reliable** (they show efficiencies above 100 % that are not physically
explainable), so this is reported as an effect on the counting, not as a
validation. Once the loss fit of decision 5 is validated, it should replace the
ADR-023 estimators *(human, 2026-12-14)*; this ADR does not do the replacement.
Slots admitted 5 to 10 W above the plateau carry real PV (the export exceeds the
discharge by 16 %), which is why the threshold must not be set higher.

**Effect on the loss allocation.** The human states that the equal absolute
share of ADR-001 was introduced to mitigate this noise (ADR-001 itself records
it as a requirement). On the fixture (28 days, the same total loss to
distribute) the choice of allocation rule matters a lot with noisy inputs and
little with noise-deducted inputs:

| Inputs | Allocation | Effective PV | PV loss share |
| -- | -- | -- | -- |
| raw | equal absolute (ADR-001) | 5.96 kWh | 60 % |
| raw | proportional to input | 8.76 kWh | 42 % |
| noise-deducted | equal absolute | 2.85 kWh | 13 % |
| noise-deducted | proportional to input | 3.08 kWh | 6 % |

A third rule, weighted by each input's loss, was tested with the ADR-023
efficiencies and is left out because the human does not rely on them; it would
use the fitted `aᵢ` instead. Whether the equal rule is still needed is not
decided here; it is raised separately (open questions).

**Why the human wants it.** The noise-deducted PV is needed for the surplus
calculation anyway.

## Decision

**The logic in the human's words** *(human, 2026-12-13; where the numbered
decisions below differ from this, this wins; the notes in italics are the Lead
Agent's)*:

- **Silent slots:** slots without non-PV counter movements. *Defined on the
  derived (smoothed) series, in one glossary term whose source differs by use
  (the standby logic looks at the BMS inputs and needs exactly one with flow and
  no PV active; the noise logic looks at the PV inputs and allows at most one
  BMS input with flow): no output has flow, and the EPS sensor is silent.
  Defined on counter jumps instead, 2,437 more slots qualify in which the
  smoothed series show real flows between two jumps (683 of them above 20 W),
  and the gate of strings 1 and 2 rises from 16 W to 37 and 41 W because real PV
  is in the subset; the p20 hardly moves (12.7 against 12.3 W).*
- **Noise level gate:** take all PV raw readings of the silent slots, excluding
  slots with a heating burst. From that subset take the maximum reading per
  slot, of the slots in which the string is awake (maximum above 0). From all
  those maxima build a histogram in 1 W bins; the bin with the highest count is
  the noise level gate *(human, 2026-12-14)*. *Live data: 17 / 16 / 10 / 10 W,
  with 91 to 99 % of the awake silent slots in that bin.*
- **Noise level offset:** the p20 *(setting `d`, default 20)* of the per-slot
  **means** of the same slots *(human, 2026-12-14, on the live evidence of
  decision 6; the p20 of the per-slot maxima is rejected: they sit at the gate
  and over-deduct)*.
- **Noise-deducted series:** for the past, all raw PV readings are first gated,
  then deducted by the offset, aggregated per slot and pushed to the cache. Live
  readings are gated and deducted and aggregated per slot into the cache. The
  raw series needs only the two noise levels and the current raw reading; the HA
  recorder writes the short-term and long-term statistics.
- **When the levels are refitted** *(human, 2026-12-14)*: with the switch off,
  once a day, together with a push of the noise-deducted series, until the
  history days are available; once the switch is on, the levels freeze and are
  recalculated only on Re-calculate History (decisions 3 and 7).
- **Effectiveness fit:** take all derived power series, the PV noise-deducted
  series and a virtual standby output, and fit on all slots, silent and
  non-silent, excluding heating bursts. Fit `a` and `c` per series (not for the
  virtual one), constrained to what is physically possible. Fit on the slot
  aggregated mean values. Bootstrap with a random seed.

1. **Scope** *(human, as proposed; the loss fit extended by the human on
   2026-12-12)*. The noise levels apply to the **PV inputs** only (ADR-019). The
   loss fit of decision 5 applies to every PV string, **to the grid import and
   the battery discharge, and to the charge and the export**. The EPS input
   (ADR-026) and the additional sensors (ADR-028) are not covered; EPS was
   silent in the fixture.

1. **Two noise levels per PV input** *(human, 2026-12-13 and 2026-12-14)*. A
   string with no real power toggles between 0 W and a raw ceiling. Effy learns,
   per PV input, over a rolling window of the **history days** (the setting,
   default 28), from the **silent slots** (see above; heating-burst slots
   excluded) in which the string is awake, two **noise levels**: the **noise
   level gate**, the modal 1 W bin of the maxima of the raw readings per slot
   (the ceiling; a bin has the upper edge as its value, and a tie goes to the
   higher bin), and the **noise level offset**, the `d`-th percentile of the
   per-slot means of the raw readings. `d` is the only parameter of the site (an
   option in the config flow, next to the switch of decision 8); its default is
   20 (decision 6). There is no gate percentile. The levels are stored **per
   config entry** with the date of the last discovery, and are applied to the
   live readings and to the noise-deducted series of the calculation. The
   per-slot maximum and mean of the raw readings come from the recorder's
   statistics of the PV sensor (`max`, `mean`) for as long as the recorder keeps
   them (the human's setting is 60 days; the retention setting is the HA user's
   responsibility, and only long-term statistics, hourly, survive it). The
   fixture holds only means: their p95 is 16.0 / 16.1 / 8.7 / 8.9 W and their
   p20 12.3 / 11.6 / 4.9 / 7.2 W; the live recorder gives gates of 17 / 16 / 10
   / 10 W and offsets (p20 of the means) of 12.5 / 12.2 / 7.8 / 7.9 W. **There
   is no minimum number of readings: Effy takes what is available.** An input
   with no silent reading has no noise levels yet, and its noise-deducted value
   equals its source reading.

1. **Daily fit while the switch is off, frozen once it is on** *(human,
   2026-12-14)*. With the switch off (decision 8) and fewer than the history
   days available, both noise levels are refitted once a day from the days
   available, and the noise-deducted series is pushed for the whole available
   window, so it stays consistent with the current levels; the push touches only
   `sensor.effy_<slug>_noise_deducted` and nothing that Effy computes while the
   switch is off. When the window reaches the history days with the switch still
   off, the daily refit stops and the levels stay until Re-calculate History.
   When the switch is turned on, at any fill level, the levels freeze at their
   current values; from then on they change only when the human presses
   Re-calculate History, so the effective energy counters get no new noise. A
   level learned from a partial window stays until that recalculation.

1. **Gate, then deduct, per string** *(human: two live levels; the rule is
   proposed from the test of decision 6)*. A reading at or below the noise level
   gate of its string counts as exactly 0. A reading above it counts as
   `reading − noise level offset`, never below 0 *(human, 2026-12-18; the offset
   can exceed a reading just above the gate)*. The result is the
   **noise-deducted value**. What the deduction would give at or below the noise
   level gate does not matter.

1. **The loss is measured per input and per output, not deducted** *(human,
   settled; the per-string clip, the per-string loss, the extension to grid
   import and battery discharge, the standby as a virtual output, no resolution
   rule, the exclusion of heating bursts, the single diagnostic sensor and the
   constraints are the human's review comments of 2026-12-12; on 2026-12-13 the
   human clarified that there are only inputs and outputs, each with its own
   `a`, and no paths)*. The inputs are each PV string, the grid import and the
   battery discharge; the outputs are the charge and the export. PV is PV and
   discharge is discharge: an input has the same `a` whichever output it feeds.
   Each input i has a loss factor `aᵢ ≤ 1` and a constant loss `cᵢ ≥ 0`; each
   output o has a loss factor `a_o ≤ 1` and a constant loss `c_o ≥ 0` (*human*:
   "give it a try", 2026-12-13). The balance of a slot, in the system's internal
   energy: `Σᵢ (aᵢ·xᵢ − cᵢ) = Σ_o (y_o / a_o + c_o) + standby`. For a PV string
   `xᵢ` is the noise-deducted value of decision 4 (its own noise level gate and
   noise level offset). For the grid import and the discharge `xᵢ` is the
   derived power of the input, and `y_o` the derived power of the charge or the
   export; the grid import and the discharge have no noise level and no clip.
   `1 − aᵢ` is the proportional loss of input i's stage, `1 − a_o` that of
   output o's stage, and `cᵢ`, `c_o` the constant loss of input i or output o,
   which counts only in slots in which that element is active (a PV string above
   its noise level gate; a BMS input or an output above 0 W). The **standby** is
   a **virtual output**: the standby power of ADR-018 for the slot (W), which
   leaves the balance as the system's own consumption. It is part of the output
   of every slot and has no factor, so the constants `cᵢ` measure only the
   constant loss that the standby does not explain.

   **Which slots count.** Every slot in which at least one input is active
   counts, silent or not (the derived series are smoothed, so a silent slot
   still carries the smeared flows; on the fixture 2,378 of the 6,340 active
   slots are silent by the counters, and the fit is the same with and without
   them: grid import `a` 0.930 and 0.930, discharge 0.975 and 0.976). The fit is
   made on the slot aggregated mean values of the derived series, the
   noise-deducted PV series and the virtual standby. No slot is dropped for
   being at or below the counter resolution. **Heating bursts disqualify:** a
   slot covered by a drain interval that ADR-018 discards as a burst (a battery
   heater, for example: its power equivalent differs from the standby estimate
   by more than 50 %, `DRAIN_PLAUSIBLE_BAND`) does not count. The standby
   ignores the same bursts. Fixture: 19 quiet drain intervals, all bursts of
   about 300 W between 04:00 and 07:00 UTC, covering 25 slots (0.19 kWh).

   **How it is solved.** With `b_o = 1/a_o ≥ 1` the balance is linear in the
   unknowns:
   `Σᵢ aᵢ·xᵢ − Σᵢ cᵢ·[input i active] − Σ_o b_o·y_o − Σ_o c_o·[output o active] = standby`,
   with `0 ≤ aᵢ ≤ 1`, `cᵢ ≥ 0`, `b_o ≥ 1`, `c_o ≥ 0`: a bounded linear least
   squares. Effy accumulates the normal equations with decay like the other
   estimates (ADR-023 decision 7), with no minimum amount of evidence, and
   solves the small bounded problem on them. An input that was never active has
   no fit. The fits are **not applied** to any value. The standby is the only
   term with a fixed coefficient, so it sets the scale: without it only the
   products of an input's and an output's factor would be measured. *Amended
   2026-12-21 (see the end): the fit is made in two stages (the non-PV ports on
   the slots without a PV contribution, pinned, then the PV ports on the
   others), a PV port has no constant loss and its noise offset is optimised and
   published as a recommendation; the figures and the text of this decision
   describe the joint fit that this replaces.*

   **Intervals.** The interval of each parameter is a bootstrap over whole days
   with a random seed. The seed is derived from a hash of the date string of the
   run, so the interval can be reproduced from the date *(human, 2026-12-14)*.
   It resamples the per-day sufficient statistics (`X'X`, `X'z`), which Effy
   keeps per day next to the accumulated ones, and solves the bounded problem
   for each resample.

   **How it is published.** One diagnostic sensor carries all the fit parameters
   as structured attributes (entity `sensor.effy_loss_fit`, name *proposed*;
   state: the number of elements with a fit, *human, as proposed*; no
   unconstrained fit): per input its `a`, its `c`, the number of slots it rests
   on, the interval of each, and whether `a` or `c` sits at its bound; per
   output its `a` in the same way; for a PV string also its **noise level gate
   and noise level offset** (the noise levels go into this sensor, *human,
   review comment 2026-12-13*) and the **histogram of the per-slot maxima** of
   its awake silent slots (1 W bins from 0 to 60 W and one overflow bin, *human,
   as proposed*), from which the gate is taken. The fit, the levels and the
   histogram are refreshed on the schedule of decision 3 *(human, 2026-12-14)*.

   **Fixture** (6,340 slots; noise levels: the screenshot's ceilings 17.5 / 17.5
   / 9.5 / 9.5 W as the proxy for the live level; standby 1.7 to 1.8 W;
   day-block bootstrap of 200 resamples): PV strings 1 and 2 `a = 1.000`; charge
   `a = 1.000`; export `a = 1.000`; grid import `a = 0.932` (CI 0.925 to 0.939);
   discharge `a = 0.976` (CI 0.964 to 0.985); all four input constants `c = 0`,
   and both output constants `c_o = 0`, at the bound in every resample, with a
   residual identical to the fit without them. The PV, charge and export factors
   sit at the bound in every resample, the grid import and discharge factors in
   none. Without factors on the outputs the fit is the same (0.932 and 0.976),
   and an unconstrained fit, which cost 5.0 % less in residual, gave values the
   human regards as physically impossible (string 1 `a = 1.21`, string 2
   `a = 0.945` with `c = −13.3 W`, discharge `c = −4.5 W`). The constants at 0
   mean the standby as a virtual output explains the constant losses within the
   data.

   *What the data identify.* The balance measures the product of an input's and
   an output's factor: grid import to charge 0.932, discharge to export 0.976,
   PV to charge and to export about 1. The split between the two sides comes
   from the PV pairs and the bounds: pinning the charge factor at 0.97
   (`b = 1.03`) forces the grid import factor to 0.961 and costs 4.1 % in
   residual; pinning it at 0.93 forces 0.999 and costs 9.8 %; pinning the export
   factor at 0.97 forces the discharge factor to 1.000 and costs 2.6 %. Because
   PV is bounded at 1 and pairs with both outputs, the outputs come out lossless
   and the whole loss sits on the grid import and the discharge. If the offset
   removes more PV than the toggling (decision 6 puts the live offset at about
   the plateau mean), part of a PV loss is hidden and the split is less certain.
   Strings 3 and 4 are not identified. The strings share one output and are
   identified only through slots in which they differ: of 943 slots with two or
   more strings active, a string is active alone in 13 (string 1), 66 (2), 141
   (3) and 66 (4) slots.

   The measured efficiencies of ADR-023 are **not** used as a reference: the
   human does not rely on them, because they show values above 100 % that are
   not physically explainable. The fit stands on its own. Regressing the output
   on the inputs, the inputs on the output, or weighting for noise on both sides
   was evaluated on the isolated flows of the fixture and made no measurable
   difference to the reliability (the factor moved by at most 0.012, about one
   interval width); the weighting is therefore not a decision of this ADR.

1. **The gate is the mode, the offset percentile is a site parameter** *(human,
   2026-12-13 and 2026-12-14: the percentiles that fit this BMS are probably
   wrong for another site; the gate comes from the maximum entry of the
   histogram; the offset was evaluated on live data)*. Both levels are observed,
   not fitted. Searching a percentile together with a second parameter was not
   identifiable on the fixture (a flat ridge) and overfit out of sample.

   - The **gate is the modal bin, not a percentile** *(human, 2026-12-14)*. The
     per-slot maxima of a toggling string pile up at its ceiling; the most
     frequent 1 W bin is the ceiling, and it does not depend on a tolerance. A
     percentile did not work: about 8 % of the silent slots (smoothing at the
     edge of a real flow) hold a real reading above the ceiling, so the p95 of
     the maxima lands in that tail (19 W against a ceiling of 17 W and 16 W,
     live), whereas the mode is stable.
   - The **offset percentile `d` is the one site parameter**, default 20, on the
     per-slot **means** (decision 2). Each day Effy scores a grid of candidates
     walk-forward: for each candidate the levels and the balance fit of decision
     5 come from the days before, and the residual is measured on the day, in
     all slots with a PV reading or a BMS input, noise-only slots included, so
     that a level that is too low pays for the noise it lets through. The
     unconstrained fit of each PV string, `a` near 1 and `c` near 0, is
     evaluated for the score but not published (decision 5). The scores go onto
     the diagnostic sensor of decision 5. *Amended 2026-12-18, 2026-12-19 and
     2026-12-20 (see the end): how the score is measured, which candidates are
     scored, how they are found, what the search costs and in which unit the
     levels are learned.*

   Effy **reports** the best-scoring candidate; the `d` in use is the setting
   *(human, 2026-12-14)*. What is applied automatically is the noise-deducted
   series: it is applied to the effective series, and to everything that reads
   it, only when the switch of decision 8 is on, and that switch is off by
   default.

   **Live evidence, 2026-12-14** (the human's recorder, 28 days, 7,833 slots,
   2,221 silent; the recorder holds `mean`, `min` and `max` per 5-minute slot,
   not raw states, so the noise-deducted values are proxies: a slot with `max`
   at or below the gate is 0, a slot with `min` above the gate is its `mean`
   less the offset, a mixed slot its `mean` less the plateau mean). The strings
   toggle between 0 W and an integer ceiling, and a slot that carries real power
   has its `min` above the ceiling:

   | String | Gate (modal bin) | Share of awake silent slots | Offset p20 of means | Mode of means |
   | -- | -- | -- | -- | -- |
   | 1 | 17 W | 569 of 614 | 12.5 W | 13 W |
   | 2 | 16 W | 568 of 627 | 12.2 W | 14 W |
   | 3 | 10 W | 617 of 626 | 7.8 W | 9 W |
   | 4 | 10 W | 563 of 568 | 7.9 W | 9 W |

   Gate only does not close the balance. In the slots where only PV feeds the
   outputs (`charge + export = s · ΣPV + c`, 226 slots):

   | Rule | Slope `s` (95 % CI) | `c` | PV sum | Output sum |
   | -- | -- | -- | -- | -- |
   | raw readings | 0.90 (0.77 to 0.95) | −27 W | 1.97 kWh | 1.13 kWh |
   | gate only | 0.78 (0.64 to 0.85) | −3 W | 1.45 kWh | 1.07 kWh |
   | gate, offset p20 of the means | 0.91 (0.77 to 0.995) | +7 W | 1.03 kWh | 1.07 kWh |
   | gate, offset mode of the means | 0.93 (0.79 to 1.00) | +9 W | 0.98 kWh | 1.07 kWh |
   | gate, offset p20 of the maxima | 0.96 (0.80 to 1.04) | +12 W | 0.89 kWh | 1.07 kWh |

   Gate only leaves about a third of the PV energy without a destination; the
   offset closes it, and the p20 of the maxima, which sits at the gate,
   over-deducts. In the full bounded fit of decision 5, gate only gives `a` of
   0.50 (CI 0.39 to 0.72) for string 1; with the offset, strings 1 and 2 sit at
   `a = 1` with all constants 0, as on the fixture. The offset is therefore
   kept, although the diagram shows a reading continuous at the ceiling: about
   12 W of a string's reading does not reach the outputs. All variants differ by
   about 1 % in the residual of the full fit (dominated by high-power grid and
   battery slots), so the pair of tests above, not the residual, carries this.
   String 4 is not identified. The p95 of the maxima, `g` of the earlier draft,
   is rejected by the mode (above).

   **Evidence on the fixture.** The fixture holds only 5-minute means, so the
   levels are percentiles of the silent-slot means. *Cross-validation, four
   folds of days, levels from three folds, scored on the fourth:* the residual
   in the PV-affected slots is lowest from p10 to p40 (p20: 77 k, p50: 84 k,
   p75: 89 k, p90: 92 k, p95: 117 k, p99: 215 k); the best percentile of the
   four held-out folds is p10, p20, p20, p10. At p20 the unconstrained PV-only
   fit gives `a` of 1.04 and 1.02 and `c` of +0.9 and −0.8 W, against `c` of
   −3.9 and −5.9 W at p95 and −5.8 and −6.9 W at the screenshot's ceiling of
   17.5 W: a single level at p95 over-deducts. *Walk-forward, days 8 to 28, 27
   candidate pairs, each day from earlier days only:* the earlier default pair
   (gate p95, deduction p20) ranks 4th (53 k against 51 k for the best, a single
   level at p20) and lies within 3 to 7 % of the best in each of three periods;
   offset percentiles p10 to p30 score 53 to 55 k, p50 59 k, p95 70 k. A single
   level at p20 scores best but lets the toggling through (PV share 14.3 %
   against 9.7 to 10.2 %), so the residual alone cannot judge the gate.

   | Variant (28 days, equal rule) | Residual | `c` string 1 / 2 | Eff. PV | Loss | PV share |
   | -- | -- | -- | -- | -- | -- |
   | one level at the live ceiling | 127 k | −5.8 / −6.9 W | 2.68 kWh | 7.96 kWh | 8.9 % |
   | one level at p95 | 108 k | −3.9 / −5.9 W | 2.85 kWh | 8.04 kWh | 9.3 % |
   | one level at p20 | 77 k | +0.9 / −0.8 W | 3.89 kWh | 9.41 kWh | 14.3 % |
   | gate at the live ceiling, deduct p20 | 80 k | −0.6 / −1.0 W | 3.28 kWh | 8.34 kWh | 9.7 % |
   | gate at p95, deduct p20 | 80 k | −0.2 / −1.4 W | 3.33 kWh | 8.41 kWh | 10.2 % |

   The fixture cannot test the noise level gate taken from raw maxima or the
   rule on live readings.

1. **The noise logic always runs, and the noise-deducted series is live**
   *(human; the schedule human, 2026-12-14)*. Whatever the switch says, Effy
   calculates the noise levels and the loss fit and always writes a
   **noise-deducted series** per PV input (entity
   `sensor.effy_<slug>_noise_deducted`, W), on the schedule of decision 3: with
   the switch off the levels are refitted daily until the history days are
   available, with it on they change only on Re-calculate History. The series
   needs only the two noise levels and the current raw reading: a live reading
   at or below the noise level gate is 0, above it
   `reading − noise level offset`. The HA recorder writes the statistics of that
   entity, but Effy calculates the live slot means itself from its own 5-minute
   short-term cache, with the same code as the past, because the recorder
   compiles late and not at all if it is disabled *(human, as proposed)*. For
   the past, if Effy's noise-deducted series covers the whole configured history
   window, Effy uses it. If not, it reads the raw states of the PV sensor that
   the recorder still holds, gates and deducts every reading, aggregates it per
   slot (time-weighted, because states are change events) and pushes the
   5-minute means into its history as a one-time write *(human, 2026-12-14)*. A
   fresh install runs this discovery and write once by itself, from whatever the
   recorder holds, which will most probably not fill the window; until then a PV
   input without levels has its source reading as noise-deducted value *(human,
   as proposed)*. Before the recorder's retention there is nothing to read and
   the smoothed series stand. This fills Effy's cache and the noise-deducted
   series only: stored effective rows change only when the human presses
   Re-calculate History (next decision). The noise levels and the loss fit are
   not attributes of the series; they are on the diagnostic sensor of decision
   5\. The series serves the surplus calculation.

1. **A switch decides what the rest of Effy reads, and the calculation deducts
   internally** *(human)*. One switch, **off by default**, in the config flow
   (the options flow of the config entry, `EffyOptionsFlow`, *human,
   2026-12-14*; working name "raw or noise-deducted"; the offset percentile `d`
   is set there too). Off: the waterfall, the Loss, the PV share, the effective
   PV series and sum, the PV delta integrals, the pure-slot test (ADR-023) and
   the standby activity test (ADR-018) read the smoothed series, as today; no
   existing series changes. On: the same consumers apply the rule of decision 4
   **internally**, with the noise levels, to the smoothed value of every slot
   they compute. They do not read the stored noise-deducted series, need no
   stored row and no fallback, and there is no step at the deployment date.
   Saving the switch starts no recalculation (as ADR-027).

1. **History follows the existing mechanism** *(proposed; falls out of ADR-024
   and ADR-027, no new code)*. With the switch on, slots computed from then on
   are written noise-deducted; no PV delta is booked for them, because they have
   no old stored value. Stored slots change only when the human presses
   Re-calculate History; the run then computes each PV delta from the old stored
   values (ADR-027 decision 1) and books the difference once, a negative step in
   the PV delta integrals. Not pressing the button leaves the history as it is,
   which the human judged sufficient.

1. **ADR-023 decision 4 is amended** *(human, as proposed)*: with the switch on,
   the purity test uses the noise-deducted PV value; with it off, no tolerance,
   as today.

1. **Terms** *(human, as proposed)*. *noise level gate*, *noise level offset*,
   *silent slot* (glossary, shared with the standby logic), *loss factor* (aᵢ
   for an input, a_o for an output), *constant loss (cᵢ)*, *virtual output*,
   *noise-deducted series*, *noise-deducted value*, and *source reading* for
   what the user's sensor reports.

## Consequences

- **Pro:** with the switch on, the Loss figure and the PV share stop counting
  the toggling of idle strings, and the effective PV sum is closer to what the
  panels produce.
- **Pro:** the noise-deducted PV is a clean input for a surplus calculation,
  with the switch on or off.
- **Pro:** with the switch off (the default) nothing existing changes, so the
  statements of ADR-018 decision 7, ADR-019 decision 2 and ADR-023 decision 12
  that the loss model and the existing series stay unchanged, and the regression
  test that asserts it, still hold for the default. They must say "with the
  switch off".
- **Pro:** the calculation does not depend on the stored noise-deducted series;
  no fallback rule and no step at the deployment date.
- **Con:** the offset percentile is a site parameter, and the gate is learned
  from the data of the site. A wrong pair lets phantom PV through or removes
  real PV, and only the live system can say which; this ADR provides the
  evaluation (decision 6), not the numbers.
- **Con:** with no minimum number of readings, the first noise levels rest on
  whatever silent readings exist, and a level learned from few readings can be
  too low (toggling leaks through as PV) or too high (real PV hidden). The daily
  fit refines it while the switch is off, and the default-off switch protects
  the rest of Effy meanwhile. With the switch on, a level learned from a partial
  window stays until the next Re-calculate History.
- **Pro:** the fit shows, without relying on the ADR-023 efficiencies, that the
  standby explains the constant losses within the data, and the bounds show
  where the model is stretched (both PV strings, the charge and the export at
  `a = 1`).
- **Con:** more estimates to explain and to publish (inputs and outputs), most
  of them with wide intervals on 28 days of data.
- **Con:** with the switch on, pressing Re-calculate History books one negative
  step in the PV delta integrals.

## Not shown by the evidence

- One system, one 28-day window in November and December, real PV only up to
  about 135 W in the balance slots. Summer behaviour and any temperature drift
  of the noise level are untested.
- The fixture holds only 5-minute means. The loss fit is tested on it with the
  p95 of the means as noise level and, as a proxy for the noise level gate, with
  the screenshot's ceilings (unchanged: `a` of 1, 1, 0.932 and 0.976, all `c` 0,
  on 6,340 slots); the toggling, the smooth real signal above the ceiling and
  the raw ceilings rest on one screenshot (one morning), and the live noise
  levels themselves are not tested numerically.
- On the fixture both PV strings sit at the bound `a = 1` and all constants at
  0; the unconstrained fit gives values the human regards as impossible, and the
  constraints cost 5 % in residual. That suggests a p95 deduction removes more
  than the toggling (decision 6), but the data do not separate it from a
  lossless PV input.
- Strings 3 and 4 are not identified by the per-input fit; the one output they
  share with strings 1 and 2 hides them.
- The standby is a constant 1.7 to 1.8 W in the fixture, so the virtual output
  is only as good as the ADR-018 standby; the split of the standby between PV
  and BMS when PV is active (ADR-018) is not modelled. Slots at or below the
  counter resolution stay in the fit with their quantization noise. The heating
  bursts of the fixture were found here from the raw discharge counter with the
  ADR-018 band; Effy uses its own drain machine.
- The percentiles and the walk-forward evaluation are tested on one site; the
  offset percentile that fits this BMS is not expected to fit another, and the
  modal gate is tested on one BMS whose strings toggle between 0 W and an
  integer ceiling.
- The live evidence of decision 6 uses the recorder's `mean`, `min` and `max`,
  not raw states: the noise-deducted values are proxies (the mixed slots in
  particular), the PV-only test rests on 226 slots, heating bursts were not
  excluded from it, and the walk-forward scoring and the gate from raw maxima of
  the real implementation are not tested numerically.
- Learning the noise levels from very few silent readings (decision 2) is not
  tested; the fixture has 280 to 395 per string, the live recorder 568 to 627
  awake silent slots over 28 days.

## Open questions

All questions of the grill sessions of 2026-12-11 to 2026-12-14 are answered and
recorded in the decisions above; nothing is left open. Raised separately, not
part of this ADR and not drafted: whether the equal absolute loss allocation of
ADR-001 is still needed once the noise is removed; the allocation table in the
Context is only the input for that question.

## Amendment 2026-12-17 (TASK-0056, the past of the noise-deducted series)

How decisions 3 and 7 are implemented where they left room:

- The window of the push is the history days, never earlier than the recorder's
  retention, from the first whole hour on (an hour is never averaged from part
  of its slots). Whether the stored series "covers the whole window" is judged
  against that window: a recorder that holds fewer days than the history days
  cannot be asked for more, so a series that reaches back to its start is used
  as it is.
- The push writes the 5-minute rows and the hourly rows of the whole hours (the
  existing mechanism of decision 9 and ADR-024: rows already stored and equal
  are skipped; the slots the recorder has not surely compiled are left to the
  slot job).
- It runs at the first slot job after a start (nothing is written when the
  stored series covers the window) and, forced and whatever is stored, after
  every refit of the levels and when Re-calculate History has learned new ones.

## Amendment 2026-12-18 (decision 6, the score, the candidates and their search)

**Reason:** decision 6 asks for the residual in all slots with a PV reading or a
BMS input and for the unconstrained fit of each PV string to be evaluated for
the score. Tried on the curated fixture (walk-forward, days 8 to 28, levels and
fit from earlier days only, the gate at the live ceilings 17 / 16 / 10 / 10 W
taken as the maximum of an awake silent slot), neither ranks the candidates as
the evidence of the same decision does:

| Score | p10 | p20 | p50 | p90 | p95 |
| -- | -- | -- | -- | -- | -- |
| unconstrained fit, all slots | 5,266.7 k | 5,266.5 k | 5,266.4 k | 5,266.4 k | 5,266.4 k |
| bounded fit, all slots | 5,233.5 k | 5,258.8 k | 5,296.3 k | 5,308.7 k | 5,324.0 k |
| bounded fit, slots with a PV reading and no BMS flow | 46.2 k | 46.3 k | 49.4 k | 51.2 k | 56.3 k |

The unconstrained fit is flat: its free constant `c` absorbs the level error.
The bounded fit ranks correctly, but over all slots the spread is 1.7 %, because
the large grid and battery slots dominate the residual; over the slots where
only PV feeds the outputs it is 22 %, the size of the ADR's own figures.

**Decision:** *(human, 2026-12-18)*

- **The score** of a candidate `d` is the sum of squares (W²) of the residual of
  the **bounded** fit of decision 5, measured on the day, in the slots with a PV
  reading (a raw mean above 0 W) and **no BMS input flow** (grid import and
  battery discharge both 0 W), noise-only slots included. The levels and the fit
  of a day come from the days before, from slots of the same kind, with the
  levels learned for that candidate (gate: modal bin of the maxima, offset:
  percentile `d` of the means, decision 2). The first scored day has seven days
  before it (day 8 on the fixture), the window grows, nothing fades. With fewer
  days there is no score. The unconstrained fit is **no part of the score**; the
  sentence of decision 6 about it is dropped.
- **The candidates are searched, not a fixed grid.** The search scores `d` of 0,
  50 and 100 first and then whole percentiles only, by one of two algorithms,
  chosen by an option (default *wider gap*):
  - *Wider gap*: take the best candidate so far, look at the gap to its nearest
    scored neighbour on each side, and score the whole-number middle of the
    wider gap (the upper gap on a tie of widths, the middle rounded down); stop
    when both gaps are one percentile wide. It brackets the best point, so a
    minimum left of the second-best probe is still found.
  - *Two best*: score the whole-number middle between the two best candidates so
    far; stop when that middle is already scored. It is cheaper and can stop
    beside the best point.
- The **`d` in use** is scored as well when the search has not scored it, so the
  human sees where the setting stands; it never changes the search.
- **Every scored candidate** goes onto the diagnostic sensor as pairs of
  percentile and score, in the order of the percentile, for an x/y diagram, with
  the best candidate and the `d` in use. Nothing is applied: the best candidate
  stays a report, the `d` in use stays the setting.

**Evidence on the fixture, same setup, scored in the slots without BMS flow:**
*wider gap* ends at p15 after 13 candidates (45.9 k; p12 to p18 lie within 46.1
k, the curve is flat there; p0 53.8 k, p50 49.4 k, p100 233.2 k), *two best*
ends at p25 after 8 (47.2 k) and misses the p10 to p18 region (46.2 k at p10),
because p0 scores badly and the left of the second-best probe is not visited
again. Scored over all slots, *wider gap* ends at p7 (5,230.6 k) and *two best*
at p12. The fixture holds means only; the maxima are synthesised.

## Amendment 2026-12-19 (decision 6, the slots of the score are an option)

**Reason:** the Amendment 2026-12-18 fixed the slots the score is fitted and
measured on to the slots with a PV reading and no BMS input flow (variant B).
Variant A, every slot with a PV reading or a BMS input, is the literal text of
decision 6 and ranks the candidates in the same order, but with a spread of only
1.7 % on the fixture. The human wants both available.

**Decision:** *(human, 2026-12-19)* The slots of the score are an option of the
options flow, `noise_offset_score`:

- `pv_slots` (default, variant B): as in the Amendment 2026-12-18. The fit of a
  day comes from the slots of the days before with no BMS input flow in which a
  PV input is active after the deduction, and the residual is measured on the
  day in the slots with a PV reading and no BMS input flow.
- `all_slots` (variant A): the fit gets the grid import and the battery
  discharge as inputs too (`a` and `c` each, bounded as in decision 5), is made
  on every slot of the days before in which an input is active after the
  deduction, and the residual is measured on the day in every slot with a PV
  reading or a BMS input.

Everything else of the Amendment 2026-12-18 holds for both: the bounded fit, the
first scored day with seven days before it, no fade, the levels learned per
candidate from the days before, the search and its option, the `d` in use scored
too, every scored candidate on the diagnostic sensor. The attribute names the
variant used (`score_slots`). Like the search, the option is advice only: it
changes which candidates are scored and reported, never a level, a series or the
formula signature, and a changed option is scored at once.

**Evidence on the fixture** (gate at the live ceilings, maxima synthesised,
scored in W²): variant A scores p10 5,233.5 k, p20 5,258.8 k, p50 5,296.3 k, p95
5,324.0 k over 5,018 slots on 22 days; *wider gap* ends at p7 (5,230.6 k), *two
best* at p12 (5,241.4 k). Variant B scores 46.2 k at p10, 46.3 k at p20, 49.4 k
at p50 and 56.3 k at p95 over 469 slots; *wider gap* ends at p15, *two best* at
p25.

## Amendment 2026-12-20 (decision 6, the cost of the search, the unit of the levels)

**Reason:** a code review of TASK-0063 found two things. The walk-forward score
fitted every scored day from scratch on every earlier slot, so the cost of a
candidate grew with the square of the days (on a site of 288 slots a day with
four strings: 0.16 s at 28 days, 2.5 s at 120, 25 s at 365; a search scores 9 to
15 candidates), and the search ran while the recalculation lock was held, once a
day, at every start and at every change of an option. And the slot reader took a
kW sensor to W before the levels were learned, but the live path learns the
levels in the unit of the sensor (1-unit bins) and deducts in it, so the score
of a kW sensor did not describe the levels the setting produces.

**Decision:** *(review, 2026-12-20; the semantics of the noise levels, the
deduction and the score of decision 6 and its Amendments are unchanged)*

- **The search runs outside the lock.** The slots are read with the
  recalculation lock held; the search runs after it was released, in an
  executor. A result that a later search (another option) overtook is dropped.
- **At most the 60 most recent days are scored.** The levels and the fit of a
  scored day still come from every day before it; only the days that are scored
  are limited. The fit cannot be accumulated across days instead: the levels
  change from day to day, and with them the deducted reading, the active mask of
  the training slots and so the design of every earlier slot. A window of up to
  67 days (seven before the first scored day, 60 scored; the curated fixture has
  28\) is scored as before, with the same figures as the earlier implementation
  to the last digit; a longer window scores its last 60 days, and `days` on the
  sensor says how many. The cost of a candidate is linear in the history: at 365
  days 1.3 s instead of 25 s.
- **The levels are learned and deducted in the unit of the sensor**, as
  `async_learn_noise_levels` and `async_read_loss_pv` do, and the deducted
  reading is taken to W (a kW sensor: 1000) only for the fit. The candidate in
  use is scored with exactly the levels the setting produces.

## Amendment 2026-12-21 (decision 5, a two-stage loss fit with no constant loss for PV; the charge and discharge efficiency with the switch on)

**Reason** *(human, the maintainer, 2026-12-21)*: the joint fit of decision 5
fits all ports on all slots at once. The non-PV ports (grid import, discharge,
charge, export) are then estimated on slots in which the PV noise also plays,
and for a PV port the constant loss `c` and the noise offset describe nearly the
same thing, so `c` hides what the offset gets wrong. The maintainer asks for (A)
a fit in two stages, the non-PV ports first on the slots without PV, then the PV
ports with those values pinned, and in the PV stage no `c` but an optimised
noise offset; and (B) charge and discharge efficiency that, with the PV noise
switch on, are the efficiency of the energy path *without PV*, taken from the
pinned non-PV loss factors.

**Decision** *(maintainer, 2026-12-21; the noise semantics of decisions 2 to 4
(output 0 at or below the gate, `max(0, reading − offset)` above, learning from
the raw readings, the switch not touching the learning), the formula signature
of ADR-027, the balance of decision 5 and the rule that a loss fit is never
applied are unchanged. Where the text below says "chosen", the maintainer left
the reading open and the Lead Agent chose it; each such point is listed at the
end)*:

**A. The two stages.**

- **Which slot goes to which stage.** A slot has a **PV contribution** when at
  least one PV input of the fit is above 0 W in it, **on the values the fit
  uses**: the noise-deducted value of decision 4 (0 at or below the gate,
  `reading − offset` above; an input without levels, or an energy-family PV
  input, keeps its derived reading, so any reading above 0 counts). Such a slot
  is a **stage 2 slot**; every other slot with a BMS input active is a **stage 1
  slot**; a slot with no input active is in neither (it never was in the
  balance). *Chosen: the rule does not look at the switch.* The loss fit reads
  the noise-deducted series whatever the switch says (decision 5, TASK-0061), so
  with the switch off the rule is the same rule on the same values, and the fit
  and its stages are identical whatever the switch says; only the efficiencies
  (B) look at the switch. A reading cut off to 0 puts the slot in stage 1.
- **Stage 1** fits `a` and `c` of the **non-PV ports** (grid import, discharge,
  charge, export; the standby stays the virtual output without a factor) on the
  stage 1 slots only, exactly as decision 5 fits them: bounds `aᵢ ≤ 1`,
  `a_o ≤ 1` (`b_o ≥ 1`), `a > 0` through `a ≥ 0`, `c ≥ 0`, the same bounded
  least squares on decayed normal equations. PV slots do not enter it: its
  result does not depend on them. Its values are **pinned**.
- **Stage 2** fits the **PV ports** on the stage 2 slots with the pinned columns
  substituted as known constants in the balance. The stage keeps the normal
  equations of all columns of its slots (`G`, `m`); for the pinned columns `P`
  and the fitted ones `F` it solves `G_FF x_F = m_F − G_FP x_P` under the bounds
  of the free columns (`aᵢ ≤ 1`, `a ≥ 0`). The bounds of the pinned values are
  those of stage 1. A PV port has **a loss factor and no constant loss**
  (below).
- **Streaming.** Both stages accumulate per slot with the decay of ADR-023
  decision 7 and per day, each slot going to one stage by its PV activity; the
  fade of a stage runs on the gross input of the slots of that stage (chosen),
  so stage 1 does not fade while only PV slots arrive. `loss_feed` in chunks, a
  restart and a rebuild give the same state.
- **Identification (what the pins can and cannot be).** In stage 1 only the
  *products* on a path are identified, not their split: a pure charge slot gives
  `aᵢ·a_o` of grid import and charge, a pure discharge slot the product of
  discharge and export. The bounded solver puts such a product on the input
  first (the output factor leaves its bound `b = 1` only when the input factor
  would pass 1), as the joint fit did through the PV pairs. The pins of stage 2
  are therefore *a* split with the right product. The efficiencies of B use the
  products, which is why they are well defined. Live: grid import 0.952 and
  charge 1.000 (product 0.952).
- **The waterfall and the equal loss share** are not touched: the loss fit is a
  diagnostic and is never applied to a value (decision 5), so neither the
  waterfall distribution nor the equal share of ADR-019 reads the stages.
- **No stage 1 fit, or part of it.** An element that stage 1 has no fit for (no
  stage 1 slot in which it is active) is **not pinned** and is fitted in stage 2
  together with the PV ports (its `c` stays a parameter there). So a state
  without any stage 1 slot gives, in stage 2, the joint fit of all its slots
  (with the PV constants removed), and the published sensor says
  `stage_1_slots: 0` and an empty `stage_2_pinned`: *chosen: this is the
  fallback, nothing is left unpublished*. There is still **no minimum number of
  slots** (decision 5); an element resting on one stage 1 slot is pinned from it
  and its `slots` shows that. If a stage has nothing, nothing is fitted in it.
- **Intervals.** Each stage is bootstrapped over its own days, with the seed
  from the date (stage 2 with `date/pv`). The stage 2 intervals are
  **conditional on the pinned stage 1 values**: the pinned columns stay at the
  point estimate of the whole data in every resample, so they say what the PV
  slots leave open, not the uncertainty of stage 1 carried over (that is in the
  stage 1 intervals). The interval of an offset is searched again in each
  resample, in a window around its estimate.
- **Published** (`sensor.effy_loss_fit`): every input and output gets `stage`
  (1: fitted on the slots without PV and pinned; 2: a PV port, or an element
  stage 1 has no fit for); `slots` is the number of slots of *its* stage; the
  sensor gets `stage_1_slots`, `stage_2_slots` and `stage_2_pinned` (the
  elements stage 2 held at their stage 1 values). A PV string has no `c`,
  `c_interval` or `c_at_bound`; it has `noise_offset_fitted`,
  `noise_offset_fitted_interval` and `noise_offset_fitted_at_bound` next to its
  learned `noise_level_offset` (below). The state of the sensor is still the
  number of elements with a fit.
- **Restore and rebuild.** The stored state is version 2: the stage 1 sums at
  the places the joint fit stored them, the stage 2 sums under `pv`, and the
  names of the PV inputs. A stored state of the joint fit (version 1) mixes the
  slots of both stages and cannot be split, so it is **not restored**; the first
  slot job after the update replays the history window as a rebuild does (the
  window of `async_rebuild_loss`, not the 3 days of a catch-up), once, and a
  failed replay is tried again at the next job. Malformed data restores nothing,
  as before. `loss_keep_state` keeps the old state only when a replay took no
  slot in either stage. Re-calculate History rebuilds both stages.

**The PV constant loss is not fitted; the noise offset is.** *(maintainer,
2026-12-21)* For a PV port the offset and `c` move the same thing: with
`x(o) = reading − o` above the gate, `a·x(o) − c = a·reading − (a·o + c)`, so
only `a·o + c` is identified. In stage 2 the `c` of a PV port is **discarded**
(not fitted, not published, treated as 0) and the **noise offset** of each PV
port is optimised instead, together with its `a`:

- **What is optimised.** Per PV port with levels, the offset `o` of the
  noise-deducted value `max(0, reading − o)` above the gate (the gate stays as
  learned), and `a`, to minimise the residual of the stage 2 balance with the
  stage 1 values pinned and no `c` for PV. The slots are the **stage 2 slots**
  (those with a PV contribution), all of them, with the decay of the stage.
- **How.** The stage 2 sums are taken at the offset the slots were deducted
  with, `o₀`. For `o ≤ gate` the value is linear in the offset:
  `x(o) = x(o₀) + (o − o₀)·(−active)`, and `−active` is exactly the `c` column
  the stage already accumulates. So every candidate offset is a *linear
  transformation of the accumulated normal equations*: no slot is re-read, the
  optimisation is as streaming as the fit. For given offsets the problem is the
  bounded linear least squares above; the offsets are found by a one-dimensional
  search per PV port (a grid of 17 points over the range, then a golden-section
  search between the neighbours of the best, up to 3 coordinate sweeps over the
  strings because strings that are active together share the balance). The
  learned offset is the start and **stays** unless a shift lowers the residual
  by at least 0.1 % of the residual at the learned offset
  (`LOSS_OFFSET_MIN_GAIN`): strings that are active together are only weakly
  told apart, and without the threshold the search wanders along that ridge. (An
  exact joint solution does not exist: the product `a·o` is bilinear, and the
  constraint `0 ≤ o ≤ gate` couples it to `a`.)
- **Bounds.** `0 ≤ o ≤ gate` of the string: an offset below 0 would add power
  where the reading is, an offset above the gate would clip readings just above
  it to 0 and the value would no longer be linear in `o`. A learned offset above
  the gate (a high `d`) can only be searched downwards. `a ≤ 1`, `a ≥ 0` as
  before. A PV input without levels (an energy-family input, or one that has not
  learned any) is fitted with `a` only and a fixed value: no offset is searched
  for it.
- **Which slots are stage 2 does not follow the offset.** The assignment uses
  the value deducted with the learned offset; the search changes the values in
  the stage 2 slots, not which slots are stage 2. A reading between the gate and
  a learned offset above it (value 0) is a stage 1 slot and its PV is not
  counted: the one case in which a lower offset would have made a slot stage 2.
- **The mixture of offsets.** The sums were accumulated with the levels in use
  when each slot was read. The levels are frozen with the switch on and change
  with a refit with the switch off; the published fitted offset is the learned
  offset *now* plus the shift the data want, exact when the levels did not
  change since the sums were taken, which a rebuild (Re-calculate History) makes
  so.
- **Applied or recommended?** *Chosen, the least invasive reading:* the fitted
  offset is **published as a recommendation** next to the learned one
  (`noise_offset_fitted`, with its interval, bound flag and in the unit of the
  sensor) and **never replaces** the learned offset in the noise-deducted
  values, the series, the sensors or the loss fit's input. The rule of decision
  3 (the levels are frozen while the switch is on and change only on the button)
  is therefore untouched. The human may use it as advice, as the offset
  percentile scoring (decision 6) is advice; applying it would have to go
  through the button and the relearn path of TASK-0059, and is not part of this
  amendment. Nothing in the percentile scoring (`offset_scorer`, TASK-0063) was
  changed: its own fit still carries a `c` for a PV string, because it ranks
  percentiles out of sample and the ranking of that code is not what was asked
  to change; whether it should drop `c` as well is an open point.
- **A remark on the sign.** The maintainer's reasoning is that a too low offset
  leaves PV too high and `c ≥ 0` "cannot compensate". In the balance a constant
  loss *subtracts* from the supply, so `c ≥ 0` **can** stand in for a too low
  offset (`c = a·Δ`, Δ the missing offset), and it **cannot** for a too high one
  (it would have to be negative). The new fit handles both directions and the
  tests pin both; the requirement itself, no `c` for PV, is implemented as
  asked.

**B. Charge and discharge efficiency with the switch on.**

- **Switch off:** exactly as before (ADR-023 decision 2, pure runs). Nothing
  changes.
- **Switch on:** the **charge efficiency** is the product of the pinned stage 1
  loss factors on the charging path,
  `a(grid import counter) × a(charge counter)`; the **discharge efficiency** is
  `a(discharge counter) × a(grid export counter)`. These are the ports on the
  path of each pure slot of ADR-023 decision 4 (grid import and charge,
  discharge and grid export), and the energy path without PV. *Chosen: the
  constant losses `c` and the standby are not part of it.* The measured
  definition nets the standby energy and has the constant losses inside the
  ratio; the loss fit separates them as constant terms, and an efficiency is the
  proportional part of the path. They stay on the loss fit sensor (`c`, the
  virtual output).
- **Battery efficiency** (counter ratio by band) keeps its definition and stays
  measured; **roundtrip** is still the product of charge, battery and discharge,
  and with the switch on takes the new charge and discharge values.
- **No usable stage 1 fit** (no stage 1 slot of one of the two ports of the
  path, the roles unset, or no loss state yet): the sensor shows the **measured
  pure-run value** (*chosen*; the pure runs are slots without PV, the same basis
  in principle) and says so.
- **Which basis is in use.** The charge and discharge efficiency sensors have
  the attribute `basis` (`measured` or `loss_fit`); with `loss_fit` also
  `measured_value` (the pure-run estimate, for comparison), `loss_factors` (the
  two factors by entity ID) and `loss_fit_slots` (the fewest stage 1 slots one
  of them rests on). The roundtrip sensor has `charge_basis` and
  `discharge_basis`. A sensor is available as soon as either basis has a value
  and the standby has an estimate. The sensors are written again when the pinned
  fit changes with the switch on.

**Evidence** (replay of the live export `effy-export-20261218T085551Z`, 28 days,
the real reader with the levels learned from it and a fade of 0.95 per kWh, no
burst replay): 4,748 stage 1 and 650 stage 2 slots. Stage 1: grid import 0.952,
discharge, charge and export 1.000 (at their bound), every `c` 0. Charge
efficiency 95.2 % and discharge efficiency 100.0 % (measured in the pure runs of
the same replay: 97.0 % and 102.2 %; the human's objection to values above 100 %
is met: the loss fit is bounded). *Corrected 2026-12-21 (TASK-0066, ADR-018
Amendment 2026-12-21): the discharge factor sat at its bound because the standby
statistic of those exports holds a burst (233 W, 2026-12-06 to 2026-12-09) the
standby machine would not hold; the figures above are those of the statistic
believed. With a recorded standby outside the 50 % band of the held estimate
left out (the fixture of the 28 days: 3,833 stage 1 and 591 stage 2 slots) the
discharge factor is 0.9565 (interval 0.946 to 0.970), grid import 0.9209, charge
and export 1.000, charge efficiency 92.1 % and discharge efficiency 95.65 %,
measured 92.96 % and 95.85 %.* Stage 2 offsets (learned → fitted, W): string 1
12.50 → 17.0 (at the gate), string 2 12.15 → 0.0 (at 0), string 3 7.89 → 7.89,
string 4 7.71 → 7.71 (one slot, not identified). The strings 1 and 2 move in
opposite directions because they are active together and the data tell mostly
their sum, so the intervals are wide ([8.5, 17.0] and [0.0, 7.1]) and the
recommendation is weak. On the curated fixture (levels at the ceilings, as the
tests do) 5,394 stage 1 and 888 stage 2 slots: grid import 0.923, discharge
0.947 with the fade.

**Assumptions and choices the maintainer left open:** the rule is the same with
the switch off; the stages fade on their own gross input; no minimum of stage 1
slots, and the fallback is the stage 2 joint fit of whatever lacks a stage 1 fit
(published with `stage_1_slots` 0); the version 1 state is replayed, not
migrated; the fitted offset is a recommendation and replaces nothing; the offset
range is 0 to the gate; the efficiency excludes `c` and the standby; the
measurement is the fallback of the switch-on efficiency; the scorer of decision
6 keeps its `c`.

## Amendment 2026-12-23 (branch review)

The review of the branch against its base found these defects (TASK-0067).

- **The 1 W bins are 1 W for any sensor** (decisions 2 and 6). The histogram
  binned the maxima in the unit of the sensor, so a kW sensor got bins of 1 kW,
  a gate of 1 kW, and every reading up to it counted as 0. The maxima are now
  binned in W; the gate, the offset and the deduction stay in the unit of the
  sensor. Levels already saved for a kW sensor are not converted: **Re-calculate
  History** learns them again.
- **An input without levels is learned even when the levels are frozen**
  (decision 3). With the switch on at setup no level was ever learned, and an
  input added or renamed after the window was full got none. The daily discovery
  now also runs while a PV input has no levels, and adds those alone: the frozen
  levels of the other inputs do not change. Levels learned this way freeze at
  once with the switch on.
- **The sums per day are bounded** (decision 5). The loss fit state kept one
  entry per day since its last rebuild. Each stage now keeps at most its newest
  history days plus one; the accumulated sums keep every slot, so the fitted
  values do not change, only the intervals are bootstrapped over fewer days.
  `stage_1_slots` and `stage_2_slots` count the slots of those days. Days are
  counted per stage, so a stage that got no slot for a while keeps its
  intervals.
- **A slot with flow at the EPS port is not fitted** (decision 5). The fit has
  no term for that energy and counted it as a loss, which lowered the factors of
  the discharge path that the efficiencies are made of. Such a slot is left out
  of the loss fit and of the offset scoring, as it is impure for the measured
  efficiency (ADR-023 decision 4).
- **The scoring learns the levels from the same readings as the live learning**
  (decision 6). Silent slots that the fit cannot use (no standby or counter
  statistic) were missing, so a candidate was scored with levels the setting
  would not produce. They now teach the levels and are neither fitted nor
  scored. On the 28 days of the 2026-12-21 export the best percentile is p22
  (p32 before); p20, the one in use, is 0.11 % worse.
- **The loss fit is fed in an executor**, and it is loaded before the sensors
  are added, so that with the switch on the efficiencies start on the loss fit
  basis instead of showing the measured value until the first slot job.
