"""The loss fit, its restore data and the efficiency reading (ADR-030 decision 5).

Pure: no Home Assistant, no I/O (ADR-000 §3).
"""

from __future__ import annotations
import hashlib
import math
import random
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any
import numpy as np
from numpy.typing import NDArray
from .common import (
    _DRAIN_SLOT,
    _restore_time,
)
from .noise import (
    NoiseLevels,
    percentile,
)
from .efficiency import (
    EffEstimate,
)


# ---------------------------------------------------------------------------
# Loss fit (ADR-030 decision 5)
# ---------------------------------------------------------------------------
# Per input (each PV string, grid import, battery discharge) and per output (charge, export) a
# loss factor ``a`` and a constant loss ``c`` of the balance
#   sum_i (a_i x_i - c_i) = sum_o (y_o / a_o + c_o) + standby
# which, with b_o = 1 / a_o, is linear in the unknowns. The machine accumulates the normal
# equations X'X and X'z of the slots with decay (ADR-023 decision 7) and per day, solves the
# bounded least squares on them with numpy (``loss_bounded_solve``, a bounded-variable active
# set) and bootstraps whole days for the intervals. The fits are measured, never applied.
# Pure: no clock, no reading of statistics; the slot rows are the caller's to supply.
#
# Two stages (ADR-030 Amendment 2026-12-21, TASK-0065). Each slot goes to one stage by its PV
# activity: a slot in which no PV input is above 0 W (after the noise cut-off) is a stage 1 slot,
# one with at least one PV input above 0 W a stage 2 slot. Stage 1 fits the elements that are
# not PV inputs on the stage 1 slots alone; its result is pinned. Stage 2 accumulates the
# normal equations of all columns of its slots and fits the PV inputs with the pinned columns
# substituted as known constants: ``G_FF x_F = m_F - G_FP x_P``. A PV input has a loss factor
# ``a`` and no constant loss ``c``: stage 2 optimises its noise offset instead
# (``_LossProblem``, Amendment 2026-12-21). An element that stage 1 has no fit for is not pinned
# and is fitted in stage 2 with the PV inputs, so a state without any stage 1 slot gives the
# joint fit of all slots (PV constants aside).

# A slot is 5 minutes of the powers it carries.
_LOSS_SLOT_HOURS = _DRAIN_SLOT.total_seconds() / 3600.0
# Fades at 5 % per kWh of gross input, like ``EFF_DECAY_PER_KWH`` (ADR-023 decision 7).
LOSS_DECAY_PER_KWH = 0.95
# Resamples of the day bootstrap and the share of them the interval keeps.
LOSS_RESAMPLES = 200
LOSS_INTERVAL_LEVEL = 0.95
# A value this close to its bound counts as sitting at it.
_LOSS_BOUND_TOLERANCE = 1e-9
_LOSS_STATE_VERSION = 2
# The stored state of the single joint fit (before the two stages) cannot be split by stage.
_LOSS_STATE_VERSION_JOINT = 1
LOSS_STAGE_NON_PV = 1
LOSS_STAGE_PV = 2

FloatArray = NDArray[np.float64]
LossPair = tuple[str, str]


@dataclass(frozen=True)
class LossSlot:
    """One slot of the balance, every value a mean power in W of the slot (the caller has
    left heating bursts out). ``inputs`` are the noise-deducted PV strings, the grid import
    and the battery discharge by entity ID, ``outputs`` the charge and the export, and
    ``standby`` the virtual output (ADR-018). An element is active in the slot above 0 W.
    ``pv`` names the PV inputs among ``inputs``; the slot has a PV contribution, and is a
    stage 2 slot, when one of them is above 0 W. Without ``pv`` every slot is a stage 1 slot."""

    start: datetime
    inputs: Mapping[str, float]
    outputs: Mapping[str, float]
    standby: float
    pv: frozenset[str] = frozenset()

    @property
    def pv_contribution(self) -> bool:
        return any(self.inputs.get(name, 0.0) > 0.0 for name in self.pv)


@dataclass(frozen=True)
class LossDay:
    """The sufficient statistics of one day, faded by the slots after them inside the day.
    ``end_gross`` is the gross input energy (kWh) the machine had taken when the day last
    changed; what came after it fades the day further."""

    date: str
    gram: Mapping[LossPair, float]
    moment: Mapping[str, float]
    slots: int
    end_gross: float


@dataclass(frozen=True)
class LossStage:
    """The accumulated sums of one stage: X'X (``gram``, pairs in sorted order, upper
    triangle), X'z (``moment``) and z'z (``zz``) of its decayed slots; ``counts`` the slots each
    element was active in; ``gross`` the gross input energy (kWh) it has taken; ``days`` the
    same sums per day, undecayed across days. The fade of a stage runs on its own gross."""

    gram: Mapping[LossPair, float] = field(default_factory=dict)
    moment: Mapping[str, float] = field(default_factory=dict)
    zz: float = 0.0
    counts: Mapping[str, int] = field(default_factory=dict)
    gross: float = 0.0
    days: tuple[LossDay, ...] = ()


@dataclass(frozen=True)
class LossState:
    """The whole state of the machine; every field is plain data. Columns are named
    ``a:<id>`` and ``c:<id>`` for an input, ``b:<id>`` (``1 / a``) and ``c:<id>`` for an
    output. ``non_pv`` holds the sums of stage 1 (the slots without a PV contribution), ``pv``
    those of stage 2 (the slots with one), over all columns of those slots. ``decay`` is the
    factor per kWh of gross input (1 fades nothing)."""

    non_pv: LossStage = field(default_factory=LossStage)
    pv: LossStage = field(default_factory=LossStage)
    last_slot: datetime | None = None
    decay: float = LOSS_DECAY_PER_KWH
    pv_inputs: tuple[str, ...] = ()


@dataclass(frozen=True)
class LossFit:
    """A fit: ``parameters`` by ``a:<id>`` and ``c:<id>`` for every element that has one (a PV
    input has an ``a`` and no ``c``), the parameters ``at_bound``, the ``residual`` sum of
    squares in W² (both stages added) and the slots each element rests on. An output's ``a`` is
    ``1 / b``; an unconstrained ``b`` of 0 or less is NaN. ``stages`` says by element which
    stage its parameters come from: 1 for an element fitted on the slots without a PV
    contribution (and pinned in stage 2), 2 for a PV input and for an element that stage 1 has
    no fit for. ``offsets`` is the fitted noise offset in W of each PV input that stage 2 has
    optimised one for (``o:<id>`` in ``at_bound`` says it sits at 0 or at the gate)."""

    parameters: Mapping[str, float]
    at_bound: frozenset[str]
    residual: float
    slots: Mapping[str, int]
    stages: Mapping[str, int] = field(default_factory=dict)
    offsets: Mapping[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class LossInterval:
    """The percentile interval of one parameter over the resamples, and the share of the
    resamples in which it sat at its bound."""

    low: float
    high: float
    bound_share: float


def loss_bounded_solve(
    gram: FloatArray, moment: FloatArray, lower: FloatArray, upper: FloatArray
) -> FloatArray:
    """Minimise ``|z - Xx|²`` for ``lower <= x <= upper`` given only ``gram = X'X`` and
    ``moment = X'z``: the bounded-variable active set of Stark and Parker. A lower bound of
    ``-inf`` makes the variable free from the start, an upper bound may be infinite. A
    singular problem solves to the minimum norm on the free variables."""
    n = len(moment)
    x = np.where(np.isfinite(lower), lower, 0.0).astype(np.float64)
    at_upper = np.zeros(n, dtype=bool)
    free = ~np.isfinite(lower)
    if free.any():
        x = _loss_free_steps(gram, moment, lower, upper, x, free, at_upper)
    tolerance = 1e-9 * max(1.0, float(np.abs(gram).max(initial=0.0)))
    stuck = np.zeros(n, dtype=bool)
    for _ in range(50 * n + 50):
        slope = moment - gram @ x
        wanted = np.where(~free & ~at_upper, slope, np.where(at_upper, -slope, 0.0))
        wanted[stuck] = 0.0
        entering = int(np.argmax(wanted))
        if wanted[entering] <= tolerance:
            break
        before = x.copy()
        was_upper = bool(at_upper[entering])
        free[entering] = True
        at_upper[entering] = False
        x = _loss_free_steps(gram, moment, lower, upper, x, free, at_upper)
        if np.array_equal(x, before):
            # No progress (a singular problem): leave the variable where it is.
            free[entering] = False
            at_upper[entering] = was_upper
            stuck[entering] = True
        else:
            stuck[:] = False
    return x


def _loss_free_steps(
    gram: FloatArray,
    moment: FloatArray,
    lower: FloatArray,
    upper: FloatArray,
    x: FloatArray,
    free: NDArray[np.bool_],
    at_upper: NDArray[np.bool_],
) -> FloatArray:
    """Solve on the free variables, walking back to the first bound a variable crosses and
    fixing it there, until the solution is inside the bounds."""
    for _ in range(4 * len(x) + 4):
        fixed = ~free
        target = x.copy()
        if free.any():
            rhs = moment[free] - gram[np.ix_(free, fixed)] @ x[fixed]
            target[free] = np.linalg.lstsq(gram[np.ix_(free, free)], rhs, rcond=None)[0]
        below = free & (target < lower)
        above = free & (target > upper)
        if not (below | above).any():
            return target
        crossing = np.flatnonzero(below | above)
        bound = np.where(below, lower, upper)
        fractions = (bound[crossing] - x[crossing]) / (target[crossing] - x[crossing])
        step = float(np.clip(fractions.min(), 0.0, 1.0))
        x = x + step * (target - x)
        for j, fraction in zip(crossing, fractions, strict=True):
            if fraction <= step + 1e-12:
                x[j] = bound[j]
                free[j] = False
                at_upper[j] = bool(above[j])
    return x


def _loss_element(column: str) -> str:
    return column.split(":", 1)[1]


def _loss_columns(slot: LossSlot) -> dict[str, float]:
    """The row of the design matrix of a slot: an element's constant counts as ``-1`` in the
    slots where it is active (above 0 W), an input's factor as ``x``, an output's as ``-y``."""
    row: dict[str, float] = {}
    for name, power in slot.inputs.items():
        if power > 0.0:
            row[f"a:{name}"] = power
            row[f"c:{name}"] = -1.0
    for name, power in slot.outputs.items():
        if power > 0.0:
            row[f"b:{name}"] = -power
            row[f"c:{name}"] = -1.0
    return row


def _loss_add(
    gram: Mapping[LossPair, float],
    moment: Mapping[str, float],
    fade: float,
    row: Mapping[str, float],
    target: float,
) -> tuple[dict[LossPair, float], dict[str, float]]:
    """``fade`` times the sums, plus the row's outer product and its product with ``target``."""
    new_gram = {pair: fade * value for pair, value in gram.items()}
    new_moment = {name: fade * value for name, value in moment.items()}
    names = sorted(row)
    for i, p in enumerate(names):
        new_moment[p] = new_moment.get(p, 0.0) + row[p] * target
        for q in names[i:]:
            new_gram[(p, q)] = new_gram.get((p, q), 0.0) + row[p] * row[q]
    return new_gram, new_moment


def loss_step(state: LossState, slot: LossSlot) -> LossState:
    """Take one slot (ADR-030 decision 5): slots must come in time order, and one that is
    not after the last one taken is ignored, so a replay is harmless. A slot with no input
    active is not part of the balance. The sums fade by ``0.95 ** x`` for the ``x`` kWh of
    gross input of the slot (ADR-023 decision 7), those of the slot's day with them."""
    if state.last_slot is not None and slot.start <= state.last_slot:
        return state
    if not slot.pv <= set(state.pv_inputs):
        state = replace(state, pv_inputs=tuple(sorted(set(state.pv_inputs) | slot.pv)))
    row = _loss_columns(slot)
    if not any(column.startswith("a:") for column in row):
        return replace(state, last_slot=slot.start)
    if slot.pv_contribution:
        stage = _loss_stage_add(state.pv, state.decay, slot, row)
        return replace(state, pv=stage, last_slot=slot.start)
    stage = _loss_stage_add(state.non_pv, state.decay, slot, row)
    return replace(state, non_pv=stage, last_slot=slot.start)


def _loss_stage_add(
    stage: LossStage, decay: float, slot: LossSlot, row: Mapping[str, float]
) -> LossStage:
    """``stage`` with the slot taken: its sums fade by ``decay ** x`` for the ``x`` kWh of gross
    input of the slot, those of the slot's day with them."""
    gross_kwh = sum(p for p in slot.inputs.values() if p > 0.0) * _LOSS_SLOT_HOURS / 1000.0
    fade = decay**gross_kwh
    gram, moment = _loss_add(stage.gram, stage.moment, fade, row, slot.standby)
    counts = dict(stage.counts)
    for element in {_loss_element(column) for column in row}:
        counts[element] = counts.get(element, 0) + 1
    gross = stage.gross + gross_kwh
    date = slot.start.date().isoformat()
    days = list(stage.days)
    if days and days[-1].date == date:
        today = days.pop()
        day_gram, day_moment = _loss_add(today.gram, today.moment, fade, row, slot.standby)
        days.append(LossDay(date, day_gram, day_moment, today.slots + 1, gross))
    else:
        day_gram, day_moment = _loss_add({}, {}, 1.0, row, slot.standby)
        days.append(LossDay(date, day_gram, day_moment, 1, gross))
    return LossStage(gram, moment, fade * stage.zz + slot.standby**2, counts, gross, tuple(days))


def loss_feed(state: LossState, slots: Iterable[LossSlot]) -> LossState:
    """Feed slots in time order; chunks give the same state as one go."""
    for slot in slots:
        state = loss_step(state, slot)
    return state


def loss_prune(state: LossState, max_days: int) -> LossState:
    """``state`` with the sums per day of at most the newest ``max_days`` days of each stage, so
    that the saved state does not grow without end; only the intervals read them, the
    accumulated sums keep every slot. Days are counted per stage, not by the calendar: a
    stage that got no slot for a while keeps its days."""
    keep = max(max_days, 1)
    if len(state.non_pv.days) <= keep and len(state.pv.days) <= keep:
        return state
    return replace(
        state,
        non_pv=replace(state.non_pv, days=state.non_pv.days[-keep:]),
        pv=replace(state.pv, days=state.pv.days[-keep:]),
    )


def _loss_system(
    gram: Mapping[LossPair, float],
    moment: Mapping[str, float],
    columns: Sequence[str],
) -> tuple[FloatArray, FloatArray]:
    """The dense ``X'X`` and ``X'z`` of the given columns."""
    size = len(columns)
    matrix = np.zeros((size, size))
    vector = np.zeros(size)
    for i, p in enumerate(columns):
        vector[i] = moment.get(p, 0.0)
        for j in range(i, size):
            matrix[i, j] = matrix[j, i] = gram.get((p, columns[j]), 0.0)
    return matrix, vector


def _loss_bounds(columns: Sequence[str]) -> tuple[FloatArray, FloatArray]:
    """``0 <= a <= 1``, ``c >= 0`` and ``b = 1 / a >= 1``."""
    lower = np.array([1.0 if column.startswith("b:") else 0.0 for column in columns])
    upper = np.array([1.0 if column.startswith("a:") else np.inf for column in columns])
    return lower, upper


def _loss_public(column: str) -> str:
    return "a:" + _loss_element(column) if column.startswith("b:") else column


def _loss_value(column: str, value: float) -> float:
    if not column.startswith("b:"):
        return value
    return 1.0 / value if value > 0.0 else math.nan


def _loss_at_bound(column: str, value: float) -> bool:
    lower, upper = _loss_bounds([column])
    return bool(
        abs(value - lower[0]) <= _LOSS_BOUND_TOLERANCE
        or abs(value - upper[0]) <= _LOSS_BOUND_TOLERANCE
    )


def _loss_columns_of(stage: LossStage) -> list[str]:
    """The columns that have a fit: those of the elements that were ever active in the stage."""
    gram = stage.gram
    return sorted({column for pair in gram for column in pair})


# What the optimisation of a PV input's noise offset in stage 2 looks at: the points of the grid
# over the range of the shift, the steps of the golden-section search around the best of them,
# and the sweeps over all searched inputs (the offsets of two inputs are coupled through the
# balance, so each is searched in turn with the others held).
LOSS_OFFSET_GRID = 17
LOSS_OFFSET_REFINE = 14
LOSS_OFFSET_SWEEPS = 3
# A shift of an offset must lower the residual by this share of the residual at the learned offset
# to count: the offsets of strings that are active together are only weakly told apart, and a
# search that took any gain would wander along that ridge.
LOSS_OFFSET_MIN_GAIN = 1e-3
# The same for a resample of the bootstrap, around the point estimate (the shift of an offset is
# searched in the window ``LOSS_OFFSET_WINDOW`` of its range on both sides of the estimate).
_LOSS_RESAMPLE_GRID = 7
_LOSS_RESAMPLE_REFINE = 8
_LOSS_RESAMPLE_SWEEPS = 1
_LOSS_RESAMPLE_WINDOW = 0.5
# An offset this close (W) to 0 or to the gate counts as sitting at it.
_LOSS_OFFSET_TOLERANCE = 1e-3
_GOLDEN = (math.sqrt(5.0) - 1.0) / 2.0


class _LossProblem:
    """One stage's bounded least squares on its normal equations, with the pinned columns
    substituted as constants and, for the PV inputs, the noise offset as a parameter.

    A PV input's column is ``x(o) = max(0, r - o)`` above its gate, which is linear in the offset
    for ``o <= gate``: with the sums taken at the offset ``o0`` the slots were deducted with,
    ``x(o) = x(o0) + shift * (-active)`` where ``shift = o - o0`` and ``-active`` is the ``c``
    column of the input (``-1`` in the slots it is active in). So the ``c`` column of a PV input
    is not a parameter (a constant loss ``c >= 0`` cannot take the sign of a too low offset or
    the place of a too high one): it only carries the shift, and the PV input's ``a`` column
    is ``a:<id>`` plus ``shift`` times ``c:<id>``. ``solve(shifts)`` is the bounded problem for
    given shifts, ``search`` the shifts that minimise its residual. ``zz`` may be ``0`` (a
    resample has no ``z'z``): only differences of the objective are looked at then."""

    def __init__(
        self,
        columns: Sequence[str],
        gram: FloatArray,
        moment: FloatArray,
        zz: float,
        pinned: Mapping[str, float],
        pv_inputs: Collection[str],
        ranges: Mapping[str, tuple[float, float]],
    ) -> None:
        self.columns = list(columns)
        index = {column: i for i, column in enumerate(self.columns)}
        self.gram, self.moment, self.zz = gram, moment, zz
        self.fixed = np.zeros(len(self.columns))
        for column, value in pinned.items():
            if column in index:
                self.fixed[index[column]] = value
        held = {column for column in pinned if column in index}
        dropped = {f"c:{pv}" for pv in pv_inputs}
        self.free = [c for c in self.columns if c not in held and c not in dropped]
        self.lower, self.upper = _loss_bounds(self.free)
        self.index = index
        # the searched inputs: both columns present and a range of shifts to look in
        self.ranges = {
            pv: bounds
            for pv, bounds in ranges.items()
            if f"a:{pv}" in self.free and f"c:{pv}" in index and bounds[0] < bounds[1]
        }

    def _design(self, shifts: Mapping[str, float]) -> FloatArray:
        transform = np.zeros((len(self.columns), len(self.free)))
        for j, column in enumerate(self.free):
            transform[self.index[column], j] = 1.0
            pv = column[2:] if column.startswith("a:") else None
            if pv is not None and pv in self.ranges and shifts.get(pv):
                transform[self.index[f"c:{pv}"], j] = shifts[pv]
        return transform

    def solve(self, shifts: Mapping[str, float]) -> tuple[FloatArray, float]:
        """The solution on the free columns and the unclamped ``z'z - 2 m'x + x'Gx``."""
        if not self.free:
            x = self.fixed
            return np.zeros(0), self.zz - 2.0 * float(self.moment @ x) + float(x @ self.gram @ x)
        transform = self._design(shifts)
        rhs = transform.T @ (self.moment - self.gram @ self.fixed)
        theta = loss_bounded_solve(transform.T @ self.gram @ transform, rhs, self.lower, self.upper)
        x = transform @ theta + self.fixed
        objective = self.zz - 2.0 * float(self.moment @ x) + float(x @ self.gram @ x)
        return theta, objective

    def search(
        self,
        start: Mapping[str, float] | None = None,
        window: float | None = None,
        grid: int = LOSS_OFFSET_GRID,
        refine: int = LOSS_OFFSET_REFINE,
        sweeps: int = LOSS_OFFSET_SWEEPS,
        gain: float | None = None,
    ) -> dict[str, float]:
        """Coordinate descent over the searched inputs: for each, the best of a grid over its
        range (the whole range, or ``window`` of it on both sides of ``start``), then a golden
        section search between the neighbours of that point. A shift counts only when it lowers
        the objective by ``gain`` (by default ``LOSS_OFFSET_MIN_GAIN`` of the residual at the
        start): the start (0, the learned offset, unless given) stays unless the data place the
        offset elsewhere, so an input they cannot place keeps its learned offset."""
        shifts = {pv: (start or {}).get(pv, 0.0) for pv in self.ranges}
        best = self.solve(shifts)[1]
        if gain is None:
            gain = LOSS_OFFSET_MIN_GAIN * max(best, 0.0)
        for _ in range(sweeps):
            before = best
            for pv, (low, high) in self.ranges.items():
                if window is not None:
                    reach = window * (high - low)
                    low, high = max(low, shifts[pv] - reach), min(high, shifts[pv] + reach)
                shifts[pv], best = self._line(shifts, pv, low, high, best, grid, refine, gain)
            if before - best <= gain:
                break
        return shifts

    def _line(
        self,
        shifts: dict[str, float],
        pv: str,
        low: float,
        high: float,
        best: float,
        grid: int,
        refine: int,
        gain: float,
    ) -> tuple[float, float]:
        def objective(shift: float) -> float:
            return self.solve({**shifts, pv: shift})[1]

        current = shifts[pv]
        points = sorted({*np.linspace(low, high, grid).tolist(), current})
        values = [objective(point) for point in points]
        pick = min(range(len(points)), key=lambda i: (values[i], abs(points[i] - current)))
        winner, score = points[pick], values[pick]
        left, right = points[max(pick - 1, 0)], points[min(pick + 1, len(points) - 1)]
        first = right - _GOLDEN * (right - left)
        second = left + _GOLDEN * (right - left)
        at_first, at_second = objective(first), objective(second)
        for _ in range(refine):
            if at_first < at_second:
                right, second, at_second = second, first, at_first
                first = right - _GOLDEN * (right - left)
                at_first = objective(first)
            else:
                left, first, at_first = first, second, at_second
                second = left + _GOLDEN * (right - left)
                at_second = objective(second)
        found, middle = min((at_first, first), (at_second, second))
        if found < score:
            winner, score = middle, found
        if score < best - gain - 1e-12 * max(1.0, abs(best)):
            return winner, score
        return current, best


@dataclass(frozen=True)
class _LossSolution:
    """The values of the free columns of a solved problem (internal columns, ``b`` not ``a``),
    the clamped residual and the searched shifts of the noise offsets (W)."""

    values: Mapping[str, float]
    residual: float
    shifts: Mapping[str, float]


def _loss_offset_ranges(
    pv_inputs: Collection[str], levels: Mapping[str, NoiseLevels]
) -> dict[str, tuple[float, float]]:
    """How far the offset of each PV input with levels may shift: down to 0, up to its gate."""
    return {
        pv: (-levels[pv].offset, max(levels[pv].gate - levels[pv].offset, 0.0))
        for pv in pv_inputs
        if pv in levels
    }


def _loss_problem(
    stage: LossStage,
    pinned: Mapping[str, float],
    pv_inputs: Collection[str],
    levels: Mapping[str, NoiseLevels],
) -> _LossProblem:
    columns = _loss_columns_of(stage)
    gram, moment = _loss_system(stage.gram, stage.moment, columns)
    ranges = _loss_offset_ranges(pv_inputs, levels)
    return _LossProblem(columns, gram, moment, stage.zz, pinned, pv_inputs, ranges)


def _loss_solution(problem: _LossProblem, shifts: Mapping[str, float]) -> _LossSolution:
    theta, objective = problem.solve(shifts)
    return _LossSolution(
        values={column: float(v) for column, v in zip(problem.free, theta, strict=True)},
        residual=max(objective, 0.0),
        shifts=dict(shifts),
    )


def loss_fit(
    state: LossState,
    *,
    levels: Mapping[str, NoiseLevels] | None = None,
) -> LossFit | None:
    """The two-stage fit on the accumulated normal equations, with no minimum amount of
    evidence: ``None`` only when no element was ever active.

    Stage 1 fits every element that is not a PV input on the slots without a PV contribution.
    Stage 2 fits the PV inputs on the others with the stage 1 columns pinned as constants. A
    PV input has a loss factor ``a`` and no constant loss; instead stage 2 optimises its noise
    offset (see ``_LossProblem``) when ``levels`` has the input's levels in W (gate and offset
    the slots were deducted with), within ``0`` and the gate; an input without levels keeps the
    offset it was deducted with. An element that stage 1 has no fit for is not pinned and is
    fitted in stage 2 with the PV inputs. An element that was never active has no fit."""
    first_stage, second_stage = state.non_pv, state.pv
    parameters: dict[str, float] = {}
    at_bound: set[str] = set()
    slots: dict[str, int] = {}
    stages: dict[str, int] = {}
    residual = 0.0
    pinned: dict[str, float] = {}
    if first_stage.gram:
        first = _loss_solution(_loss_problem(first_stage, {}, (), {}), {})
        pinned = dict(first.values)
        residual += first.residual
        _loss_collect(first, first_stage, LOSS_STAGE_NON_PV, parameters, at_bound, slots, stages)
    offsets: dict[str, float] = {}
    if second_stage.gram:
        problem = _loss_problem(second_stage, pinned, state.pv_inputs, levels or {})
        shifts = problem.search()
        second = _loss_solution(problem, shifts)
        residual += second.residual
        _loss_collect(second, second_stage, LOSS_STAGE_PV, parameters, at_bound, slots, stages)
        for pv, shift in shifts.items():
            assert levels is not None
            offsets[pv] = levels[pv].offset + shift
            if _loss_offset_at_bound(offsets[pv], levels[pv].gate):
                at_bound.add(f"o:{pv}")
    if not parameters:
        return None
    return LossFit(
        parameters=parameters,
        at_bound=frozenset(at_bound),
        residual=residual,
        slots=slots,
        stages=stages,
        offsets=offsets,
    )


def _loss_offset_at_bound(offset: float, gate: float) -> bool:
    return abs(offset) <= _LOSS_OFFSET_TOLERANCE or abs(offset - gate) <= _LOSS_OFFSET_TOLERANCE


def _loss_collect(
    solution: _LossSolution,
    stage: LossStage,
    number: int,
    parameters: dict[str, float],
    at_bound: set[str],
    slots: dict[str, int],
    stages: dict[str, int],
) -> None:
    for column, value in solution.values.items():
        public = _loss_public(column)
        parameters[public] = _loss_value(column, value)
        if _loss_at_bound(column, value):
            at_bound.add(public)
        element = _loss_element(column)
        slots[element] = stage.counts.get(element, 0)
        stages[element] = number


def loss_intervals(
    state: LossState,
    date: str,
    resamples: int = LOSS_RESAMPLES,
    level: float = LOSS_INTERVAL_LEVEL,
    levels: Mapping[str, NoiseLevels] | None = None,
) -> dict[str, LossInterval]:
    """The percentile interval of each parameter of the bounded fit: a bootstrap over whole
    days (ADR-030 decision 5). Each resample draws as many days as there are, with
    replacement, from the per-day sums, each day weighing what it weighs in the accumulated
    sums (the fade of what came after it), and solves the bounded problem. The random seed is
    a hash of ``date``, the date string of the run, so the same date gives the same intervals.
    A parameter of an element with no flow in a resample has no value in it.

    The stages are resampled on their own days. The intervals of stage 2 (the PV inputs, and
    ``o:<id>``, the noise offset in W) are **conditional on the pinned stage 1 values**: they
    stay at the point estimate of the whole data in every resample, so the stage 2 intervals
    show what the PV slots leave open given them, not the uncertainty of stage 1 passed on. An
    offset is searched again in each resample, near its estimate."""
    first_stage, second_stage = state.non_pv, state.pv
    samples: dict[str, list[float]] = {}
    bounds: dict[str, int] = {}
    pinned: dict[str, float] = {}
    if first_stage.gram:
        first = _loss_solution(_loss_problem(first_stage, {}, (), {}), {})
        pinned = dict(first.values)
        _loss_bootstrap(
            first_stage,
            state.decay,
            date,
            resamples,
            _LossBootstrap({}, (), {}, {}),
            samples,
            bounds,
        )
    if second_stage.gram:
        problem = _loss_problem(second_stage, pinned, state.pv_inputs, levels or {})
        gain = LOSS_OFFSET_MIN_GAIN * max(problem.solve(dict.fromkeys(problem.ranges, 0.0))[1], 0.0)
        shifts = problem.search(gain=gain)
        _loss_bootstrap(
            second_stage,
            state.decay,
            date + "/pv",
            resamples,
            _LossBootstrap(pinned, state.pv_inputs, levels or {}, shifts, gain),
            samples,
            bounds,
        )
    tail = (1.0 - level) / 2.0 * 100.0
    result: dict[str, LossInterval] = {}
    for public, values in samples.items():
        low, high = percentile(values, tail), percentile(values, 100.0 - tail)
        if low is not None and high is not None:
            result[public] = LossInterval(low, high, bounds[public] / len(values))
    return result


@dataclass(frozen=True)
class _LossBootstrap:
    """What a stage's bootstrap holds fixed: the pinned columns, the PV inputs, their levels (W),
    the point estimate of the offset shifts it searches again from and the gain a shift must
    bring (``_LossProblem.search``)."""

    pinned: Mapping[str, float]
    pv_inputs: Collection[str]
    levels: Mapping[str, NoiseLevels]
    shifts: Mapping[str, float]
    gain: float = 0.0


def _loss_bootstrap(
    stage: LossStage,
    decay: float,
    seed: str,
    resamples: int,
    fixed: _LossBootstrap,
    samples: dict[str, list[float]],
    bounds: dict[str, int],
) -> None:
    """Add the values of the resamples of ``stage`` to ``samples`` (by public name) and the
    number of them at a bound to ``bounds``."""
    columns = _loss_columns_of(stage)
    if not columns or not stage.days:
        return
    systems = [_loss_system(day.gram, day.moment, columns) for day in stage.days]
    grams = np.array([system[0] for system in systems])
    moments = np.array([system[1] for system in systems])
    weights = np.array([decay ** (stage.gross - day.end_gross) for day in stage.days])
    rng = random.Random(int.from_bytes(hashlib.sha256(seed.encode()).digest()[:8], "big"))
    size = len(stage.days)
    ranges = _loss_offset_ranges(fixed.pv_inputs, fixed.levels)
    for _ in range(resamples):
        drawn = np.bincount([rng.randrange(size) for _ in range(size)], minlength=size) * weights
        gram = np.tensordot(drawn, grams, axes=1)
        moment = drawn @ moments
        used = [i for i in range(len(columns)) if gram[i, i] > 0.0]
        problem = _LossProblem(
            [columns[i] for i in used],
            gram[np.ix_(used, used)],
            moment[used],
            0.0,
            fixed.pinned,
            fixed.pv_inputs,
            ranges,
        )
        shifts = (
            problem.search(
                fixed.shifts,
                window=_LOSS_RESAMPLE_WINDOW,
                grid=_LOSS_RESAMPLE_GRID,
                refine=_LOSS_RESAMPLE_REFINE,
                sweeps=_LOSS_RESAMPLE_SWEEPS,
                gain=fixed.gain,
            )
            if problem.ranges
            else {}
        )
        solution, _objective = problem.solve(shifts)
        for column, value in zip(problem.free, solution, strict=True):
            public = _loss_public(column)
            samples.setdefault(public, []).append(_loss_value(column, float(value)))
            bounds[public] = bounds.get(public, 0) + _loss_at_bound(column, float(value))
        for pv, shift in shifts.items():
            offset = fixed.levels[pv].offset + shift
            samples.setdefault(f"o:{pv}", []).append(offset)
            bounds[f"o:{pv}"] = bounds.get(f"o:{pv}", 0) + _loss_offset_at_bound(
                offset, fixed.levels[pv].gate
            )


@dataclass(frozen=True)
class LossPublished:
    """What the loss fit diagnostic sensor shows: the number of elements with a fit and the
    attributes (plain JSON types)."""

    count: int
    attributes: dict[str, Any]


def _loss_rounded(value: float | None, digits: int) -> float | None:
    return None if value is None or math.isnan(value) else round(value, digits)


def _loss_parameter(
    fit: LossFit,
    intervals: Mapping[str, LossInterval],
    name: str,
    key: str,
    digits: int,
) -> dict[str, Any]:
    """The value, interval and bound flag of parameter ``name`` (``a:<id>`` or ``c:<id>``),
    under ``key``; the interval is ``None`` where no resample had the element."""
    interval = intervals.get(name)
    return {
        key: _loss_rounded(fit.parameters[name], digits),
        f"{key}_interval": None
        if interval is None
        else [_loss_rounded(interval.low, digits), _loss_rounded(interval.high, digits)],
        f"{key}_at_bound": name in fit.at_bound,
    }


def loss_published(
    state: LossState,
    levels: Mapping[str, NoiseLevels],
    outputs: Collection[str],
    date: str,
    resamples: int = LOSS_RESAMPLES,
    scales: Mapping[str, float] | None = None,
) -> LossPublished:
    """The attributes of the loss fit diagnostic sensor (ADR-030 decision 5, Amendment
    2026-12-21): per input its ``a``, ``c`` (not for a PV string: it has none), the slots it
    rests on, the interval of each, whether it sits at its bound and ``stage`` (1: fitted on the
    slots without a PV contribution and pinned in stage 2; 2: a PV string, or an element that
    stage 1 has no fit for); per output the same for ``a``; for a PV string also its noise level
    gate and offset (the learned ones) and the histogram its gate was read from, and, where
    stage 2 optimised it, ``noise_offset_fitted`` with its interval and bound flag: a
    recommendation, shown next to the learned offset, never applied. Stage 2 values and
    intervals are conditional on the pinned stage 1 values. ``stage_1_slots`` and
    ``stage_2_slots`` count the slots of each stage, ``stage_2_pinned`` lists the elements stage 2
    held at their stage 1 values. Only the bounded fit is ever shown. The state is the number of
    elements with a fit. ``date`` seeds the bootstrap, so the same date gives the same
    intervals. ``levels`` are in the unit of each PV input, ``scales`` the W per unit of it
    (1000 for a kW sensor, an input without one has 1)."""
    scale = scales or {}
    levels_w = {
        pv: NoiseLevels(noise.gate * scale.get(pv, 1.0), noise.offset * scale.get(pv, 1.0))
        for pv, noise in levels.items()
    }
    fit = loss_fit(state, levels=levels_w)
    intervals = {} if fit is None else loss_intervals(state, date, resamples, levels=levels_w)
    inputs: dict[str, dict[str, Any]] = {}
    output_attributes: dict[str, dict[str, Any]] = {}
    count = 0
    if fit is not None:
        for name in sorted(fit.parameters):
            if not name.startswith("a:"):
                continue
            element = _loss_element(name)
            count += 1
            entry: dict[str, Any] = _loss_parameter(fit, intervals, name, "a", 4)
            entry["slots"] = fit.slots.get(element, 0)
            entry["stage"] = fit.stages.get(element)
            if element in outputs:
                output_attributes[element] = {
                    "a": entry["a"],
                    "slots": entry["slots"],
                    "stage": entry["stage"],
                    "a_interval": entry["a_interval"],
                    "a_at_bound": entry["a_at_bound"],
                }
                continue
            if f"c:{element}" in fit.parameters:
                entry.update(_loss_parameter(fit, intervals, f"c:{element}", "c", 2))
            if element in fit.offsets:
                entry.update(_loss_offset(fit, intervals, element, scale.get(element, 1.0)))
            inputs[element] = entry
    for element, noise in levels.items():
        inputs.setdefault(element, {}).update(
            noise_level_gate=noise.gate,
            noise_level_offset=noise.offset,
            noise_histogram=list(noise.histogram),
        )
    first, second = state.non_pv, state.pv
    return LossPublished(
        count=count,
        attributes={
            "fitted_on": date,
            "stage_1_slots": sum(day.slots for day in first.days),
            "stage_2_slots": sum(day.slots for day in second.days),
            "stage_2_pinned": sorted(
                element
                for element, stage in (fit.stages if fit else {}).items()
                if stage == LOSS_STAGE_NON_PV and second.gram
            ),
            "inputs": inputs,
            "outputs": output_attributes,
        },
    )


def _loss_offset(
    fit: LossFit, intervals: Mapping[str, LossInterval], element: str, scale: float
) -> dict[str, Any]:
    """The fitted noise offset of a PV input in the unit of the sensor (``scale`` is the W per
    unit), its interval and whether it sits at 0 or at the gate."""
    interval = intervals.get(f"o:{element}")
    return {
        "noise_offset_fitted": _loss_rounded(fit.offsets[element] / scale, 4),
        "noise_offset_fitted_interval": None
        if interval is None
        else [_loss_rounded(interval.low / scale, 4), _loss_rounded(interval.high / scale, 4)],
        "noise_offset_fitted_at_bound": f"o:{element}" in fit.at_bound,
    }


def _loss_sums_data(gram: Mapping[LossPair, float], moment: Mapping[str, float]) -> dict[str, Any]:
    return {
        "gram": [[p, q, value] for (p, q), value in sorted(gram.items())],
        "moment": dict(moment),
    }


def _loss_stage_data(stage: LossStage) -> dict[str, Any]:
    return {
        **_loss_sums_data(stage.gram, stage.moment),
        "zz": stage.zz,
        "counts": dict(stage.counts),
        "gross": stage.gross,
        "days": [
            {
                "date": day.date,
                **_loss_sums_data(day.gram, day.moment),
                "slots": day.slots,
                "end_gross": day.end_gross,
            }
            for day in stage.days
        ],
    }


def loss_restore_data(state: LossState) -> dict[str, Any]:
    """What survives a restart (plain JSON types): the accumulated sums and the sums per day of
    stage 1 (at the top level, as the single fit before the two stages stored them) and of stage
    2 (under ``pv``)."""
    return {
        "version": _LOSS_STATE_VERSION,
        **_loss_stage_data(state.non_pv),
        "decay": state.decay,
        "last_slot": state.last_slot.isoformat() if state.last_slot is not None else None,
        "pv": _loss_stage_data(state.pv),
        "pv_inputs": list(state.pv_inputs),
    }


def _loss_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return float(value)


def _loss_sums_from_data(
    data: Any,
) -> tuple[dict[LossPair, float], dict[str, float]] | None:
    if not isinstance(data, Mapping):
        return None
    raw_gram, raw_moment = data.get("gram"), data.get("moment")
    if not isinstance(raw_gram, list) or not isinstance(raw_moment, Mapping):
        return None
    gram: dict[LossPair, float] = {}
    for entry in raw_gram:
        if not (isinstance(entry, list) and len(entry) == 3):
            return None
        p, q, value = entry
        number = _loss_number(value)
        if not isinstance(p, str) or not isinstance(q, str) or number is None:
            return None
        gram[(p, q)] = number
    moment: dict[str, float] = {}
    for name, value in raw_moment.items():
        number = _loss_number(value)
        if not isinstance(name, str) or number is None:
            return None
        moment[name] = number
    return gram, moment


def loss_state_is_joint(data: Mapping[str, Any]) -> bool:
    """Whether ``data`` is the state of the single joint fit that came before the two stages:
    its sums mix the slots of both stages and cannot be split, so it is not restored (the
    caller replays the history window instead)."""
    return data.get("version") == _LOSS_STATE_VERSION_JOINT


def _loss_stage_from_data(data: Any) -> LossStage | None:
    """One stage's sums as ``_loss_stage_data`` writes them, or ``None`` when malformed."""
    if not isinstance(data, Mapping):
        return None
    sums = _loss_sums_from_data(data)
    zz, gross = _loss_number(data.get("zz")), _loss_number(data.get("gross"))
    raw_counts, raw_days = data.get("counts"), data.get("days")
    if (
        sums is None
        or zz is None
        or gross is None
        or not isinstance(raw_counts, Mapping)
        or not isinstance(raw_days, list)
    ):
        return None
    counts: dict[str, int] = {}
    for element, count in raw_counts.items():
        if not isinstance(element, str) or isinstance(count, bool) or not isinstance(count, int):
            return None
        counts[element] = count
    days: list[LossDay] = []
    for raw in raw_days:
        day_sums = _loss_sums_from_data(raw)
        day_gross = _loss_number(raw.get("end_gross")) if isinstance(raw, Mapping) else None
        date, slots = (
            (raw.get("date"), raw.get("slots")) if isinstance(raw, Mapping) else (None, None)
        )
        if (
            day_sums is None
            or day_gross is None
            or not isinstance(date, str)
            or isinstance(slots, bool)
            or not isinstance(slots, int)
        ):
            return None
        days.append(LossDay(date, day_sums[0], day_sums[1], slots, day_gross))
    return LossStage(sums[0], sums[1], zz, counts, gross, tuple(days))


def loss_state_from_restore(data: Mapping[str, Any]) -> LossState | None:
    """The state saved by ``loss_restore_data``, or ``None`` for malformed or unknown data
    (the state of the joint fit before the two stages included, ``loss_state_is_joint``): the
    machine then starts from nothing and is fed again."""
    if data.get("version") != _LOSS_STATE_VERSION:
        return None
    first, second = _loss_stage_from_data(data), _loss_stage_from_data(data.get("pv"))
    decay = _loss_number(data.get("decay"))
    last_slot = _restore_time(data.get("last_slot"))
    pv_inputs = data.get("pv_inputs")
    if (
        first is None
        or second is None
        or decay is None
        or not 0.0 < decay <= 1.0
        or not isinstance(pv_inputs, list)
        or not all(isinstance(pv, str) for pv in pv_inputs)
    ):
        return None
    return LossState(
        non_pv=first,
        pv=second,
        last_slot=last_slot,
        decay=decay,
        pv_inputs=tuple(sorted(pv_inputs)),
    )


def loss_keep_state(rebuilt: LossState, previous: LossState | None) -> LossState:
    """``rebuilt``, or ``previous`` when the replay took no slot with an input active: a window
    with nothing to fit says nothing about the losses, so what was measured before stays and
    is fed on from where it stopped (like ``run_keep_estimates``)."""
    if rebuilt.non_pv.gram or rebuilt.pv.gram or previous is None:
        return rebuilt
    return previous


# --- Charge and discharge efficiency from the pinned loss factors (Amendment 2026-12-21) -----

EFF_BASIS_MEASURED = "measured"
EFF_BASIS_LOSS_FIT = "loss_fit"


@dataclass(frozen=True)
class EfficiencyReading:
    """The charge or discharge efficiency a sensor shows (a fraction) and where it comes from:
    ``basis`` is ``measured`` (the pure runs, ADR-023) or ``loss_fit`` (the product of the
    stage 1 loss factors of the path). ``measured`` is the pure-run estimate whichever basis is
    in use; ``factors`` the loss factors by element of a ``loss_fit`` reading, ``slots`` the
    fewest stage 1 slots one of them rests on."""

    value: float | None
    basis: str
    measured: float | None
    factors: Mapping[str, float] = field(default_factory=dict)
    slots: int = 0


def loss_pinned_fit(state: LossState | None) -> LossFit | None:
    """The stage 1 fit alone: the loss factors and constants of the elements that are not PV
    inputs, as stage 2 pins them. ``None`` without a stage 1 slot with an input active."""
    if state is None or not state.non_pv.gram:
        return None
    return loss_fit(replace(state, pv=LossStage()))


def efficiency_reading(
    estimate: EffEstimate | None,
    pinned: LossFit | None,
    path: Sequence[str | None],
    switch_on: bool,
) -> EfficiencyReading:
    """The efficiency of one direction. With the PV noise switch off, the pure-run measurement
    ``estimate``. With it on, the product of the stage 1 loss factors of the elements of
    ``path`` (the grid import and the charge counter for the charge, the discharge counter and
    the grid export for the discharge): the energy path without PV, standby and constant
    losses not part of it. When ``pinned`` lacks one of the factors the measurement stays."""
    measured = estimate.value if estimate is not None else None
    factors: dict[str, float] = {}
    if switch_on and pinned is not None and path and all(path):
        for element in path:
            value = pinned.parameters.get(f"a:{element}") if element else None
            if value is None or not math.isfinite(value):
                factors = {}
                break
            factors[str(element)] = value
    if factors:
        return EfficiencyReading(
            value=math.prod(factors.values()),
            basis=EFF_BASIS_LOSS_FIT,
            measured=measured,
            factors=factors,
            slots=min(pinned.slots.get(element, 0) for element in factors) if pinned else 0,
        )
    return EfficiencyReading(value=measured, basis=EFF_BASIS_MEASURED, measured=measured)
