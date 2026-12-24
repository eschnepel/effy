"""Walk-forward scoring of the noise offset percentile (ADR-030 decision 6).

Pure: no Home Assistant, no I/O (ADR-000 §3).
"""

from __future__ import annotations
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
import numpy as np
from numpy.typing import NDArray
from .noise import (
    NOISE_HISTOGRAM_MAX_W,
    NoiseLevels,
    _noise_deducted_array,
    noise_gate,
    noise_histogram,
    percentile_of_sorted,
)
from .loss import (
    _loss_bounds,
    loss_bounded_solve,
)


# --- Walk-forward scoring of the offset percentile (ADR-030 decision 6, TASK-0063) -------------

# The first day that is scored has this many days before it (day 8 on the curated fixture).
OFFSET_SCORE_MIN_DAYS = 7
# The first candidates of every search, in this order (whole percentiles from then on).
OFFSET_SEARCH_SEEDS = (0, 50, 100)
OFFSET_SEARCH_WIDER_GAP = "wider_gap"
OFFSET_SEARCH_TWO_BEST = "two_best"
OFFSET_SEARCH_ALGORITHMS = (OFFSET_SEARCH_WIDER_GAP, OFFSET_SEARCH_TWO_BEST)
OFFSET_SEARCH_DEFAULT = OFFSET_SEARCH_WIDER_GAP
# Which slots the score fits and measures on (ADR-030 decision 6, Amendment 2026-12-19):
# "pv_slots" (variant B, default): slots with a PV reading and no BMS input flow, where only PV
# feeds the outputs; "all_slots" (variant A): every slot with a PV reading or a BMS input.
OFFSET_SCORE_PV_SLOTS = "pv_slots"
OFFSET_SCORE_ALL_SLOTS = "all_slots"
OFFSET_SCORE_VARIANTS = (OFFSET_SCORE_PV_SLOTS, OFFSET_SCORE_ALL_SLOTS)
OFFSET_SCORE_DEFAULT = OFFSET_SCORE_PV_SLOTS
# At most this many of the most recent days are scored (the levels and the fit still learn from
# every day before a scored day): the cost of a candidate is linear in the history, not quadratic.
OFFSET_SCORE_MAX_DAYS = 60


@dataclass(frozen=True)
class OffsetScoreSlot:
    """One slot of the scoring window, with the raw readings the noise levels are learned from.

    ``pv_means`` and ``pv_maxima`` are the recorder's raw ``mean`` and ``max`` per power-family PV
    input in the input's own unit (an input without a row is absent), ``pv_scale`` the factor that
    takes that unit to W (1000 for a kW sensor, an input without one has 1), the same in every
    slot. The levels are learned and deducted in the own unit, like the live path does, and
    scaled afterwards. ``bms_inputs`` is the grid import and the battery discharge in W,
    ``outputs`` the charge and the export in W, ``standby`` the virtual output in W. ``silent``
    says whether the slot is silent for the noise logic (``noise_silent_slot``, heating bursts
    excluded by the caller, who also leaves bursts out of the slots altogether)."""

    start: datetime
    silent: bool
    bms_inputs: Mapping[str, float]
    pv_means: Mapping[str, float]
    pv_maxima: Mapping[str, float]
    outputs: Mapping[str, float]
    standby: float
    pv_scale: Mapping[str, float] = field(default_factory=dict)
    # False: a silent slot the fit cannot work on; it teaches the noise levels only
    fit: bool = True

    @property
    def bms_flow(self) -> bool:
        """Whether grid import or battery discharge flows in the slot."""
        return any(power > 0.0 for power in self.bms_inputs.values())


@dataclass(frozen=True)
class OffsetScore:
    """The score of one candidate ``d``: the sum of squares (W²) of the residual over the scored
    days, the slots and the days it rests on."""

    d: int
    score: float
    slots: int
    days: int


@dataclass(frozen=True)
class OffsetDayScore:
    """One scored day of a candidate: the sum of squares (W²) of the residual of the day's scored
    slots, from the fit of the days before it."""

    day: date
    score: float
    slots: int


@dataclass(frozen=True)
class OffsetSearch:
    """What a search scored, in the order of ``d``, and the best of it (lowest score, the lower
    ``d`` on a tie); ``best`` is ``None`` when nothing could be scored."""

    algorithm: str
    candidates: tuple[OffsetScore, ...]
    best: int | None


class OffsetScorer:
    """The walk-forward score of a candidate ``d`` (ADR-030 decision 6, Amendments 2026-12-18
    and 2026-12-19).

    For every scored day: the noise levels of each PV input come
    from the silent awake slots of the days before (gate: modal bin of the maxima, offset:
    percentile ``d`` of the means, ``noise_levels``; an input with none keeps its reading), both
    in the unit of the input like the live path, the bounded fit of ``loss_fit`` (``a <= 1``,
    ``c >= 0``, ``b >= 1``) is made on the days before
    from the slots in which an input is active after the deduction, and the residual of that
    fit is measured on the day. Nothing fades and the training days are all days before. Each
    day is scored with what the days before it show, never with itself or later days. The
    deducted readings are taken to W (``OffsetScoreSlot.pv_scale``) for the fit.

    The days scored are the first after ``min_days`` days, but at most the ``max_days`` most
    recent ones: the levels and the fit of a day still use every day before it, so the cost of
    a candidate grows linearly with the history. The levels change from day to day and so does
    the design of every earlier slot; the fit cannot be accumulated across days and give the
    same figures, so it is made again for each scored day.

    ``variant`` chooses the slots of the fit and of the score. ``pv_slots`` (default, variant
    B): only slots with no BMS input flow, scored where a PV reading (a raw mean above 0 W)
    exists, noise-only slots included; only PV feeds the outputs there, so a level error cannot
    hide in the large grid and battery slots. ``all_slots`` (variant A): every slot, the grid
    import and the discharge are inputs of the fit too, scored where a PV reading or a BMS
    input exists. An unknown variant is ``pv_slots``.

    Calling it with ``d`` (0 to 100) gives the ``OffsetScore``, ``None`` when no day could
    be scored (too few days or no scorable slot). ``day_scores`` gives the score of every scored
    day, ``levels`` the noise levels learned from the days before a day. The slots are prepared
    once."""

    def __init__(
        self,
        slots: Iterable[OffsetScoreSlot],
        min_days: int = OFFSET_SCORE_MIN_DAYS,
        variant: str = OFFSET_SCORE_DEFAULT,
        max_days: int = OFFSET_SCORE_MAX_DAYS,
    ) -> None:
        every_slot = variant == OFFSET_SCORE_ALL_SLOTS
        ordered = sorted(slots, key=lambda slot: slot.start)
        self._dates = sorted({slot.start.date() for slot in ordered})
        day_of = {day: index for index, day in enumerate(self._dates)}
        count = len(ordered)
        days = len(self._dates)
        day_index = np.array([day_of[slot.start.date()] for slot in ordered], dtype=np.int64)
        self._first = np.searchsorted(day_index, np.arange(days + 1))  # first slot of each day
        self._first_scored = max(min(min_days, days), days - max(max_days, 0))
        self._pv_ids = sorted({pv for slot in ordered for pv in slot.pv_means})
        bms_ids = sorted({bms for slot in ordered for bms in slot.bms_inputs})
        out_ids = sorted({out for slot in ordered for out in slot.outputs})
        self._mean = {
            pv: np.array([slot.pv_means.get(pv, 0.0) for slot in ordered]) for pv in self._pv_ids
        }
        peak = {
            pv: np.array([slot.pv_maxima.get(pv, 0.0) for slot in ordered]) for pv in self._pv_ids
        }
        self._scale = {
            pv: next((slot.pv_scale[pv] for slot in ordered if pv in slot.pv_scale), 1.0)
            for pv in self._pv_ids
        }
        bms = {
            bid: np.array([slot.bms_inputs.get(bid, 0.0) for slot in ordered]) for bid in bms_ids
        }
        out = {oid: np.array([slot.outputs.get(oid, 0.0) for slot in ordered]) for oid in out_ids}
        self._standby = np.array([slot.standby for slot in ordered])
        silent = np.array([slot.silent for slot in ordered], dtype=bool)
        self._bms_flow = np.zeros(count, dtype=bool)
        for bid in bms_ids:
            self._bms_flow |= bms[bid] > 0.0
        reading = np.zeros(count, dtype=bool)
        for pv in self._pv_ids:
            reading |= self._mean[pv] > 0.0
        self._usable = np.ones(count, dtype=bool) if every_slot else ~self._bms_flow
        self._scored_rows = reading | self._bms_flow if every_slot else self._usable & reading
        fit = np.array([slot.fit for slot in ordered], dtype=bool)
        self._usable &= fit
        self._scored_rows &= fit
        self._columns = (
            [f"{kind}:{pv}" for pv in self._pv_ids for kind in ("a", "c")]
            + [f"{kind}:{bid}" for bid in bms_ids for kind in ("a", "c")]
            + [f"{kind}:{oid}" for oid in out_ids for kind in ("b", "c")]
        )
        self._start_value = np.array(
            [1.0 if column.startswith(("a:", "b:")) else 0.0 for column in self._columns]
        )
        # the columns of the BMS inputs and the outputs do not depend on d or on the day
        self._static = np.zeros((count, 2 * (len(bms_ids) + len(out_ids))))
        column = 0
        for power, sign in [(bms[bid], 1.0) for bid in bms_ids] + [
            (out[oid], -1.0) for oid in out_ids
        ]:
            self._static[:, column] = sign * power
            self._static[:, column + 1] = -(power > 0.0).astype(np.float64)
            column += 2
        # what the levels need of the days: the gate (it does not depend on d) before every day
        # and the means of each day's awake silent slots
        self._gates: dict[str, list[float | None]] = {}
        self._awake_means: dict[str, list[NDArray[np.float64]]] = {}
        for pv in self._pv_ids:
            counts = np.zeros(NOISE_HISTOGRAM_MAX_W + 2, dtype=np.int64)
            gates: list[float | None] = []
            means: list[NDArray[np.float64]] = []
            scale = self._scale[pv]
            for day in range(days):
                gates.append(noise_gate(counts.tolist()))
                rows = slice(int(self._first[day]), int(self._first[day + 1]))
                awake = silent[rows] & (peak[pv][rows] > 0.0)
                counts += np.array(noise_histogram((peak[pv][rows][awake] * scale).tolist()))
                means.append(self._mean[pv][rows][awake])
            gates.append(noise_gate(counts.tolist()))
            self._gates[pv] = [None if gate is None else gate / scale for gate in gates]
            self._awake_means[pv] = means

    def _walk(
        self, d: int, start: int, stop: int
    ) -> Iterator[tuple[int, dict[str, NoiseLevels | None]]]:
        """The noise levels of every PV input for the days ``start`` to ``stop - 1``, each from
        the awake silent slots of the days before it only (day ``len(days)`` stands for all)."""
        known = {
            pv: np.sort(np.concatenate([np.empty(0), *self._awake_means[pv][:start]]))
            for pv in self._pv_ids
        }
        for day in range(start, stop):
            levels: dict[str, NoiseLevels | None] = {}
            for pv in self._pv_ids:
                gate = self._gates[pv][day]
                levels[pv] = (
                    None if gate is None else NoiseLevels(gate, percentile_of_sorted(known[pv], d))
                )
            yield day, levels
            if day < len(self._dates):
                for pv in self._pv_ids:
                    new = np.sort(self._awake_means[pv][day])
                    known[pv] = np.insert(known[pv], np.searchsorted(known[pv], new), new)

    def levels(self, d: int, day: int | None = None) -> dict[str, NoiseLevels | None]:
        """The noise levels of each PV input for candidate ``d`` as the days before the ``day``-th
        day (counted from 0 over the days with slots) show them; all days when ``day`` is
        ``None``. In the unit of the input, histograms left out."""
        at = len(self._dates) if day is None else day
        return next(levels for _day, levels in self._walk(d, at, at + 1))

    def day_scores(self, d: int) -> list[OffsetDayScore]:
        """The score of candidate ``d`` for each scored day, in the order of the days; a day with
        no scorable slot has none."""
        scored: list[OffsetDayScore] = []
        for day, levels in self._walk(d, self._first_scored, len(self._dates)):
            result = self._score_day(day, levels)
            if result is not None:
                scored.append(result)
        return scored

    def __call__(self, d: int) -> OffsetScore | None:
        days = self.day_scores(d)
        if not days:
            return None
        total = 0.0
        for scored in days:
            total += scored.score
        return OffsetScore(d, total, sum(scored.slots for scored in days), len(days))

    def _design(
        self, rows: NDArray[np.int64], deducted: Mapping[str, NDArray[np.float64]]
    ) -> NDArray[np.float64]:
        design = np.empty((len(rows), len(self._columns)))
        column = 0
        for pv in self._pv_ids:
            value = deducted[pv][rows]
            design[:, column] = value * self._scale[pv] if self._scale[pv] != 1.0 else value
            design[:, column + 1] = -(value > 0.0).astype(np.float64)
            column += 2
        design[:, column:] = self._static[rows]
        return design

    def _score_day(
        self, day: int, levels: Mapping[str, NoiseLevels | None]
    ) -> OffsetDayScore | None:
        lo, hi = int(self._first[day]), int(self._first[day + 1])
        test = np.nonzero(self._scored_rows[lo:hi])[0] + lo
        if not len(test):
            return None
        deducted: dict[str, NDArray[np.float64]] = {}
        active = self._bms_flow[:lo].copy()
        for pv in self._pv_ids:
            reading = self._mean[pv][:hi]
            found = levels[pv]
            value = reading if found is None else _noise_deducted_array(reading, found)
            deducted[pv] = value
            active |= value[:lo] > 0.0
        train = np.nonzero(self._usable[:lo] & active)[0]
        fitted = self._design(train, deducted)
        gram = fitted.T @ fitted
        used = [i for i in range(len(self._columns)) if gram[i, i] > 0.0]
        parameters = self._start_value.copy()
        if used:
            lower, upper = _loss_bounds([self._columns[i] for i in used])
            parameters[used] = loss_bounded_solve(
                gram[np.ix_(used, used)], (fitted.T @ self._standby[train])[used], lower, upper
            )
        residual = self._standby[test] - self._design(test, deducted) @ parameters
        return OffsetDayScore(self._dates[day], float(residual @ residual), len(test))


def offset_scorer(
    slots: Iterable[OffsetScoreSlot],
    min_days: int = OFFSET_SCORE_MIN_DAYS,
    variant: str = OFFSET_SCORE_DEFAULT,
    max_days: int = OFFSET_SCORE_MAX_DAYS,
) -> OffsetScorer:
    """The ``OffsetScorer`` of ``slots``: a function from a candidate ``d`` (0 to 100) to its
    ``OffsetScore``."""
    return OffsetScorer(slots, min_days, variant, max_days)


def _offset_best(seen: Mapping[int, OffsetScore]) -> int:
    return min(seen, key=lambda d: (seen[d].score, d))


def _wider_gap_next(seen: Mapping[int, OffsetScore]) -> int | None:
    """The middle of the wider gap beside the best candidate (the upper gap on a tie), ``None``
    when both gaps are one percentile wide."""
    best = _offset_best(seen)
    points = sorted(seen)
    at = points.index(best)
    gaps: list[tuple[int, int]] = []
    if at > 0:
        gaps.append((best - points[at - 1], (points[at - 1] + best) // 2))
    if at < len(points) - 1:
        gaps.append((points[at + 1] - best, (best + points[at + 1]) // 2))
    wide = [gap for gap in gaps if gap[0] > 1]
    return max(wide)[1] if wide else None


def _two_best_next(seen: Mapping[int, OffsetScore]) -> int | None:
    """The middle between the two best candidates, ``None`` when it is scored already."""
    two = sorted(seen, key=lambda d: (seen[d].score, d))[:2]
    middle = (min(two) + max(two)) // 2
    return None if middle in seen else middle


def offset_search(
    score: Callable[[int], OffsetScore | None],
    algorithm: str = OFFSET_SEARCH_DEFAULT,
    also: Iterable[int] = (),
) -> OffsetSearch:
    """Search the offset percentile ``d`` that scores best (ADR-030 decision 6, Amendment
    2026-12-18). Scores 0, 50 and 100, then whole percentiles by ``algorithm``: *wider gap*
    scores the middle of the wider gap beside the best candidate and ends when both gaps are
    one percentile wide, *two best* the middle between the two best and ends when that is
    scored already (an unknown algorithm is *wider gap*). Every ``d`` of ``also`` (the one in
    use) is scored afterwards when the search has not scored it and never changes the search.
    Nothing is scored when the first candidate cannot be scored."""
    seen: dict[int, OffsetScore] = {}

    def add(d: int) -> bool:
        if d not in seen:
            scored = score(d)
            if scored is None:
                return False
            seen[d] = scored
        return True

    if not all(add(d) for d in OFFSET_SEARCH_SEEDS):
        return OffsetSearch(algorithm, (), None)
    pick = _two_best_next if algorithm == OFFSET_SEARCH_TWO_BEST else _wider_gap_next
    # Ends by itself: each step scores a whole number that lies strictly between two scored
    # ones (or ends the search), so there are at most 101 steps whatever the scores are.
    while (following := pick(seen)) is not None and add(following):
        pass
    for d in also:
        add(min(max(int(d), 0), 100))
    return OffsetSearch(algorithm, tuple(seen[d] for d in sorted(seen)), _offset_best(seen))


def noise_offset_published(
    slots: Iterable[OffsetScoreSlot],
    algorithm: str,
    in_use: int,
    date: str,
    variant: str = OFFSET_SCORE_DEFAULT,
) -> dict[str, Any]:
    """The attribute ``noise_offset_search`` of the loss fit diagnostic sensor (ADR-030
    decision 6, Amendments 2026-12-18 and 2026-12-19): the search of ``algorithm`` over ``slots``
    scored by ``variant``, the ``d`` in use scored as well, as plain JSON.

    ``candidates`` holds a ``[percentile, score]`` pair for every candidate scored, in the order
    of the percentile (x and y of a diagram; the score is the sum of squares of the residual in
    W²), ``best`` the percentile with the lowest score, ``in_use`` the setting, ``days`` and
    ``slots`` what each score rests on. Without a scorable day ``candidates`` is empty and
    ``best`` ``None``. Reported only: nothing is applied."""
    search = offset_search(offset_scorer(slots, variant=variant), algorithm, also=(in_use,))
    first = search.candidates[0] if search.candidates else None
    return {
        "algorithm": search.algorithm,
        "score_slots": variant if variant in OFFSET_SCORE_VARIANTS else OFFSET_SCORE_DEFAULT,
        "scored_on": date,
        "in_use": in_use,
        "best": search.best,
        "days": 0 if first is None else first.days,
        "slots": 0 if first is None else first.slots,
        "candidates": [[c.d, round(c.score, 1)] for c in search.candidates],
    }
