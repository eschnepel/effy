"""The timing record of a recalculation (ADR-022)."""

from __future__ import annotations
import logging
import os
import platform
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from itertools import chain
from operator import itemgetter
from typing import Any, TypeVar
from homeassistant.components.recorder import get_instance as get_recorder
from ..calculation import (
    _parse_energy_state,
)
from ..debug_export import ExportOutcome

_LOGGER = logging.getLogger(__package__)  # one logger name for the whole of ``history``

_T = TypeVar("_T")

# Wall clock of the recalculation timing. A module attribute, read at every use,
# so tests can replace it with a fake that advances only where they say.
_clock: Callable[[], float] = time.perf_counter

# CPU seconds the whole process has used (all threads), for the detail block of the
# record (TASK-0010 patch 1). Read at every use, like ``_clock``.
_cpu_clock: Callable[[], float] = time.process_time

# Version of the detail block; it is also how a pasted record proves which build made it.
_RECORD_VERSION = 2


class _Figure:
    """Accumulated figures of one named step of the detail block.

    For a recorder job ``items`` is the rows it returned and ``run`` the seconds
    inside the executor (``wall`` minus ``run`` is the wait for it); for a stage
    ``items`` is what went in and ``out`` what came out.
    """

    __slots__ = ("calls", "items", "out", "run", "wall")

    def __init__(self, items: int = 0) -> None:
        self.calls = 0
        self.wall = 0.0
        self.run = 0.0
        self.items = items
        self.out = 0


class _WriteFigure:
    """One statistics write: its rows, preparing it, awaiting the recorder."""

    __slots__ = ("build", "hourly", "short", "wait")

    def __init__(self) -> None:
        self.short = 0
        self.hourly = 0
        self.build = 0.0
        self.wait = 0.0


def _rows_of(result: Any) -> int:
    """Rows a recorder job returned. A diagnostic: an odd result counts as 0 or 1."""
    try:
        if result is None:
            return 0
        if isinstance(result, dict):
            return sum(
                len(rows) if isinstance(rows, (list, set, frozenset)) else 1
                for rows in result.values()
            )
        if isinstance(result, list):
            return len(result)
    except TypeError:
        return 0
    return 1


def _environment_summary(hass: Any, history_days: int) -> str:
    """First line of the detail block: what produced the numbers. Never raises."""
    try:
        try:
            from homeassistant.const import __version__ as ha_version  # noqa: PLC0415
        except Exception:
            ha_version = "unknown"
        try:
            instance: Any = get_recorder(hass)
        except Exception:
            instance = None
        dialect = getattr(instance, "dialect_name", None)
        dialect = getattr(dialect, "value", dialect)
        keep_days = getattr(instance, "keep_days", None)
        return (
            f"detail v{_RECORD_VERSION}: HA {ha_version},"
            f" Python {platform.python_version()} {platform.machine() or 'unknown'},"
            f" {os.cpu_count() or 'unknown'} CPUs,"
            f" recorder {dialect or 'unknown'},"
            f" keep_days {'unknown' if keep_days is None else keep_days},"
            f" history days {history_days:g}"
        )
    except Exception:
        return f"detail v{_RECORD_VERSION}: environment unknown, history days {history_days:g}"


class _PhaseTimings:
    """Wall-clock accounting of one recalculation (TASK-0010, ADR-022 Decision 1).

    Three phases (GLOSSARY: Recalculation phase), and the rest:

    * ``fetch``: awaiting a recorder executor job (unit lookup, raw states,
      offline-anchor lookbacks, power-family statistics) — database reads;
    * ``compute``: Effy's own synchronous work on the event loop — jump windows,
      the trapezoid, interpolation, the slot loop, and the scans the fetch
      helper does between its jobs;
    * ``write``: ``_write_recorder_statistics`` — database writes;
    * ``other``: everything else in the call (total minus the phases).

    A "current phase" stopwatch: ``enter(name)`` books the time since the last
    switch to the phase that was current, so the phases and ``other`` always add
    up to the total and the instrumented code needs only one-line calls.

    ``parse_probe`` (history recalculation only) adds a separate measurement of
    what parsing costs: ONE extra pass over every raw state held after the last
    fetch, once converting the state strings (``_parse_energy_state``), once
    converting the timestamps to epoch seconds (what an array-based compute path
    would have to do; today's code does datetime arithmetic instead). It is
    booked as its own ``probe`` phase, never as ``compute``, so it does not
    disturb the compute figure. The code parses each state in
    ``trapezoidal_slot_contributions`` and, when a reading cache is passed (the
    coordinator always does), once more in the fetch helper — the probe is the
    cost of one such pass.

    ``detail_on`` (history recalculation only; TASK-0010 patch 1) adds a detail
    block to the record: every recorder job with its time in the executor and
    its wait for it, the compute stages, the three statistics writes (preparing
    apart from awaiting the recorder), CPU seconds next to wall seconds, the
    longest stretch without an ``await`` and the environment (GLOSSARY:
    Recalculation detail). The stages are carved out of ``compute``, never added
    to it. Without ``detail_on`` none of it costs anything: ``wrap`` hands the
    function back unchanged and ``recorder_job`` hands the job over unwrapped.

    A disabled instance (``_NO_TIMINGS``) does nothing and keeps no state; it is
    the default for every caller that does not ask for timing.
    """

    def __init__(
        self, kind: str, level: int, *, parse_probe: bool = False, enabled: bool = True
    ) -> None:
        self.kind = kind
        self.level = level
        self.enabled = enabled
        self.parse_probe = parse_probe and enabled
        self.seconds: dict[str, float] = {"fetch": 0.0, "compute": 0.0, "write": 0.0, "probe": 0.0}
        self.queries = 0
        self.raw_states = 0
        self.slots = 0
        self.rows = 0
        self.parse_values = 0.0
        self.parse_timestamps = 0.0
        self.cpu: dict[str, float] = {"fetch": 0.0, "compute": 0.0, "write": 0.0, "probe": 0.0}
        self.unchanged_rows: int | None = None
        self.hourly_left: int | None = None
        self.cache_reads: tuple[int, int] | None = None
        self.export_note: str | None = None
        self.stored_checks: dict[str, str] = {}
        self.detail = False
        self.environment = ""
        self.energy_sources = 0
        self.power_sources = 0
        self.jobs: dict[tuple[str, str], _Figure] = {}
        self.stages: dict[tuple[str, str], _Figure] = {}
        self.parts: dict[str, _Figure] = {}
        self.writes: dict[str, _WriteFigure] = {}
        self.longest_block = 0.0
        self._write_label = "write"
        self._phase: str | None = None
        self._started = self._since = self._resumed = _clock() if enabled else 0.0
        self._cpu_since = _cpu_clock() if enabled else 0.0
        self._ended: float | None = None

    def enter(self, phase: str | None) -> None:
        """Switch the current phase; ``None`` means no phase (time counts as other)."""
        if not self.enabled:
            return
        now, cpu_now = _clock(), _cpu_clock()
        if self._phase is not None:
            self.seconds[self._phase] += now - self._since
            self.cpu[self._phase] += cpu_now - self._cpu_since
        self._phase, self._since, self._cpu_since = phase, now, cpu_now

    def detail_on(self, environment: str) -> None:
        """Switch the detail block on; ``environment`` becomes its first line."""
        if self.enabled:
            self.detail = True
            self.environment = environment

    def note_unchanged(self, rows: int) -> None:
        """Short-term rows found already up to date (ADR-024); shown on the first line."""
        if self.enabled:
            self.unchanged_rows = rows

    def note_cache(self, hits: int, misses: int) -> None:
        """Reads served from the cache and reads that went to the recorder (TASK-0036)."""
        if self.enabled:
            self.cache_reads = (hits, misses)

    def note_export(self, seconds: float, outcome: ExportOutcome | None, error: str = "") -> None:
        """The debug export of this run (TASK-0037): where it went, how large, how long."""
        if not self.enabled:
            return
        if outcome is None:
            self.export_note = f", debug export failed after {seconds:.2f} s ({error})"
            return
        omitted = f", left out for size: {', '.join(outcome.omitted)}" if outcome.omitted else ""
        self.export_note = (
            f", debug export {outcome.size / 1024:.0f} KiB in {seconds:.2f} s"
            f" -> {outcome.path}{omitted}"
        )

    def note_hourly_left(self, rows: int) -> None:
        """Hourly rows left to the slot job's rewrite (TASK-0035); shown on the first line."""
        if self.enabled:
            self.hourly_left = rows

    def note_stored_checks(self, checks: dict[str, str]) -> None:
        """What each stored series looked like against the new rows (detail block only)."""
        if self.detail:
            self.stored_checks.update(checks)

    def note_sources(self, energy: int, power: int) -> None:
        if self.enabled:
            self.energy_sources, self.power_sources = energy, power

    def before_await(self) -> None:
        """The coroutine is about to give the event loop back: close the stretch it held it."""
        if self.enabled:
            self.longest_block = max(self.longest_block, _clock() - self._resumed)

    def after_await(self) -> None:
        if self.enabled:
            self._resumed = _clock()

    async def recorder_job(
        self,
        recorder: Any,
        func: Callable[..., _T],
        *args: Any,
        label: str = "",
        source: str = "",
    ) -> _T:
        """Await ``recorder.async_add_executor_job(func, *args)`` as a ``fetch`` query.

        With the detail on, ``func`` runs inside a twin that notes how long it ran in
        the executor thread, so the wait for the executor is wall minus run.
        """
        if not self.enabled:
            plain: _T = await recorder.async_add_executor_job(func, *args)
            return plain
        self.queries += 1
        previous = self._phase
        self.enter("fetch")
        began = self._since
        ran: list[float] = []

        def timed(*job_args: Any) -> _T:
            job_began = _clock()
            try:
                return func(*job_args)
            finally:
                ran.append(_clock() - job_began)

        self.before_await()
        try:
            result: _T = await recorder.async_add_executor_job(
                timed if self.detail else func, *args
            )
        finally:
            self.after_await()
            self.enter(previous)
        if self.detail:
            figure = self.jobs.setdefault((label or "recorder job", source), _Figure())
            figure.calls += 1
            figure.wall += _clock() - began
            figure.run += ran[-1] if ran else 0.0
            figure.items += _rows_of(result)
        return result

    @contextmanager
    def stage(self, name: str, source: str = "", *, items: int = 0) -> Iterator[_Figure]:
        """Time a block as one stage of ``compute``; the block may set ``.out`` on the figure."""
        figure = _Figure(items)
        if not self.detail:
            yield figure
            return
        began = _clock()
        try:
            yield figure
        finally:
            total = self.stages.setdefault((name, source), _Figure())
            total.calls += 1
            total.wall += _clock() - began
            total.items += figure.items
            total.out += figure.out

    def wrap(self, name: str, func: Callable[..., _T]) -> Callable[..., _T]:
        """``func`` itself, or with the detail on a twin adding its calls and time to ``name``."""
        if not self.detail:
            return func
        figure = self.parts.setdefault(name, _Figure())

        def timed(*args: Any, **kwargs: Any) -> _T:
            began = _clock()
            try:
                return func(*args, **kwargs)
            finally:
                figure.calls += 1
                figure.wall += _clock() - began

        return timed

    @contextmanager
    def write_call(self, label: str) -> Iterator[None]:
        """Name one statistics write and let the real writer report to this stopwatch."""
        if not self.detail:
            yield
            return
        self._write_label = label
        token = _active_timings.set(self)
        try:
            yield
        finally:
            _active_timings.reset(token)

    def note_write(self, short: int, hourly: int, build: float, wait: float) -> None:
        if not self.detail:
            return
        figure = self.writes.setdefault(self._write_label, _WriteFigure())
        figure.short += short
        figure.hourly += hourly
        figure.build += build
        figure.wait += wait

    def note_raw_states(self, energy_raw: dict[str, list[tuple[datetime, str]]]) -> None:
        if self.enabled:
            self.raw_states = sum(len(raw) for raw in energy_raw.values())

    def probe_parse(self, energy_raw: dict[str, list[tuple[datetime, str]]]) -> None:
        """One extra parse pass over all held raw states (see the class docstring)."""
        if not self.parse_probe:
            return
        previous = self._phase
        self.enter("probe")
        entries = chain.from_iterable(energy_raw.values())
        began = _clock()
        deque(map(_parse_energy_state, map(itemgetter(1), entries)), maxlen=0)
        parsed = _clock()
        self.parse_values = parsed - began
        entries = chain.from_iterable(energy_raw.values())
        try:
            deque(map(datetime.timestamp, map(itemgetter(0), entries)), maxlen=0)
        except (OverflowError, OSError, ValueError):
            # A diagnostic must never break the recalculation it measures.
            _LOGGER.debug("Effy: timestamp pass of the parse probe skipped", exc_info=True)
        else:
            self.parse_timestamps = _clock() - parsed
        self.enter(previous)

    def total(self) -> float:
        end = self._ended if self._ended is not None else _clock()
        return end - self._started

    def other(self) -> float:
        return max(0.0, self.total() - sum(self.seconds.values()))

    def finish(self, rows: int) -> None:
        """Close the record and log it (one line, meant to be pasted into a report)."""
        if not self.enabled:
            return
        self.enter(None)
        self._ended = _clock()
        self.longest_block = max(self.longest_block, self._ended - self._resumed)
        self.rows = rows
        if not _LOGGER.isEnabledFor(self.level):
            return
        sec = self.seconds
        parts = [
            f"Effy recalculation timing ({self.kind}): total {self.total():.2f} s"
            f" = fetch {sec['fetch']:.2f} s + compute {sec['compute']:.2f} s"
            f" + write {sec['write']:.2f} s"
        ]
        if self.parse_probe:
            parts.append(f" + parse probe {sec['probe']:.2f} s")
        parts.append(
            f" + other {self.other():.2f} s; recorder queries {self.queries},"
            f" raw states {self.raw_states}, slots {self.slots}, rows written {self.rows}"
        )
        if self.unchanged_rows is not None:
            parts.append(f", rows unchanged {self.unchanged_rows}")
        if self.hourly_left is not None:
            parts.append(f", hourly rows left for the slot job {self.hourly_left}")
        if self.cache_reads is not None:
            hits, misses = self.cache_reads
            parts.append(f", reads from the cache {hits}, from the recorder {misses}")
        if self.export_note is not None:
            parts.append(self.export_note)
        if self.parse_probe:
            parts.append(
                "; parse probe (one extra pass over all raw states, not part of compute):"
                f" values {self.parse_values:.2f} s, timestamps {self.parse_timestamps:.2f} s"
            )
        if self.detail:
            parts.extend(f"\n  {line}" for line in self._detail_lines())
        _LOGGER.log(self.level, "%s", "".join(parts))

    def _detail_lines(self) -> list[str]:
        """The detail block: headers flush left, their items indented two spaces."""
        sec, cpu = self.seconds, self.cpu
        lines = [
            f"{self.environment}, energy sources {self.energy_sources},"
            f" power sources {self.power_sources}",
            "cpu / wall (cpu is process-wide, it includes anything else Home Assistant did"
            " meanwhile): "
            + ", ".join(
                f"{p} {cpu[p]:.2f} / {sec[p]:.2f} s" for p in ("fetch", "compute", "write")
            ),
            f"longest stretch without awaiting (event loop held): {self.longest_block:.2f} s",
            "fetch jobs (wall = run in the executor + wait for the executor):",
        ]
        for (label, source), job in self.jobs.items():
            lines.append(
                f"  {f'{label} {source}'.strip()}: calls {job.calls}, wall {job.wall:.2f} s"
                f" = run {job.run:.2f} s + wait {max(0.0, job.wall - job.run):.2f} s,"
                f" rows {job.items}"
            )
        if self.stored_checks:
            lines.append(
                "stored rows check (mean, min, max and last_reset are compared; state is not"
                " returned by Home Assistant for these series):"
            )
            lines.extend(f"  {sid}: {text}" for sid, text in self.stored_checks.items())
        lines.append("compute stages (carved out of compute):")
        unit = {"trapezoid": "states", "cache pass": "states", "interpolation": "slots"}
        for (name, source), stage in self.stages.items():
            if name == "slot loop":
                continue
            out = f" -> {stage.out} slots" if stage.out else ""
            lines.append(
                f"  {f'{name} {source}'.strip()}: {stage.wall:.2f} s,"
                f" {stage.items} {unit.get(name, 'items')}{out}"
            )
        loop = self.stages.get(("slot loop", ""))
        if loop is not None:

            def part(name: str) -> float:
                return self.parts[name].wall if name in self.parts else 0.0

            rest = max(
                0.0, loop.wall - sum(part(n) for n in ("readings", "waterfall", "conversion"))
            )
            lines.append(
                f"  slot loop: {loop.wall:.2f} s for {loop.items} slots"
                f" = readings {part('readings'):.2f} s + waterfall {part('waterfall'):.2f} s"
                f" + conversion {part('conversion'):.2f} s + rest {rest:.2f} s"
            )
        lines.append(
            "write calls (build = preparing and scheduling the imports on the event loop,"
            " recorder = awaiting the recorder):"
        )
        for name, write in self.writes.items():
            lines.append(
                f"  {name}: {write.short} short-term + {write.hourly} hourly rows,"
                f" build {write.build:.2f} s, recorder {write.wait:.2f} s"
            )
        return lines


_NO_TIMINGS = _PhaseTimings("", logging.NOTSET, enabled=False)

# The stopwatch the real ``_write_recorder_statistics`` reports its build and wait
# times to. Set only by ``_PhaseTimings.write_call``, so the writer needs no new
# parameter (the tests' fake writer keeps the old signature).
_active_timings: ContextVar[_PhaseTimings] = ContextVar("effy_active_timings", default=_NO_TIMINGS)
