"""The recorder-backed ``Storage`` (ADR-025, TASK-0036).

Everything Effy reads from the recorder is here: the read functions, and
``RecorderStorage``, which runs each of them in the recorder's executor, through the
timing record's ``recorder_job`` (ADR-022) where a run has one, with the label the
detail log has always used for that kind of read.

The methods look the read functions up in this module **at the moment of the call**,
so a test replaces a read by patching this module.
"""

from __future__ import annotations

from __future__ import annotations
import logging
from collections.abc import Callable, Collection
from datetime import datetime, timedelta, timezone
from typing import Any, TypeVar
from homeassistant.components.recorder import get_instance as get_recorder
from homeassistant.core import HomeAssistant
from .sensor_utils import (
    SLOT_MINUTES,
)
from .calculation import (
    _parse_energy_state,
    convert_unit,
)
from .storage import IntegralStat, RawState, StatRow, Storage

# The reads log under the name they always had, so a filter or a level set for
# ``history`` still covers them.
_LOGGER = logging.getLogger(f"{__package__}.history")


_T = TypeVar("_T")

# Fallback only used if the recorder instance somehow has no usable
# keep_days value (should not normally happen) – matches HA's own default.
_FALLBACK_SHORT_TERM_RETENTION_DAYS = 10


# Staged lookback distances for _fetch_last_valid_state_before, tried in
# order, cheapest/narrowest first (ADR-014) — only escalating to the next
# stage when the previous one turned up no valid reading at all. Replaces
# a single jump straight to the full configured history range, which
# caused a Home Assistant bootstrap timeout: right after a restart, many
# energy-family sensors can plausibly all have an invalid first entry in
# their (small) RECENT_RECALC_WINDOW fetch at once (their owning
# integrations haven't reconnected yet), each independently triggering
# this lookback — an unbounded, descending, days-long search for every one
# of them at once is exactly the kind of cost that produced the timeout.
# Round 1 (30 minutes) resolves a brief blip. Round 2 (1 day) resolves the
# next most common case (overnight outage, HA restart) far more cheaply
# than a full-history query. The full configured max_history_days is
# tried last, only if both of the above come up completely empty — the
# rare case of a sensor offline for more than a day.
_OFFLINE_ANCHOR_LOOKBACK_STAGES: tuple[timedelta, ...] = (
    timedelta(minutes=30),
    timedelta(days=1),
)

# Row cap per _fetch_last_valid_state_before query — bounds worst-case
# scan/memory cost even within a single stage's own time range (e.g. a
# very chatty sensor with hundreds of invalid entries before a valid one).
_OFFLINE_ANCHOR_QUERY_LIMIT = 200


def _get_short_term_retention_days(hass: HomeAssistant) -> int:
    """Return the recorder's actually configured short-term retention.

    Home Assistant's recorder purges `statistics_short_term` globally
    based on a single `purge_keep_days` setting (`recorder.keep_days` on
    the running instance) — this is NOT configurable per entity/sensor,
    only for the recorder as a whole. The default is 10 days, but users
    commonly change it (e.g. via `configuration.yaml: recorder:
    purge_keep_days: N`), so the actual configured value is read at
    runtime instead of hardcoding HA's default.
    """
    instance = get_recorder(hass)
    keep_days = getattr(instance, "keep_days", None)
    if isinstance(keep_days, int) and keep_days > 0:
        return keep_days
    _LOGGER.warning(
        "Effy: could not read recorder.keep_days, falling back to %d days",
        _FALLBACK_SHORT_TERM_RETENTION_DAYS,
    )
    return _FALLBACK_SHORT_TERM_RETENTION_DAYS


def _get_state_class(hass: HomeAssistant, entity_id: str) -> str | None:
    state = hass.states.get(entity_id)
    if state is None:
        return None
    sc: str | None = state.attributes.get("state_class")
    return sc


def _get_unit(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    if state is None:
        return "W"
    unit: str = state.attributes.get("unit_of_measurement", "W")
    return unit


def _get_statistics_units(hass: HomeAssistant, entity_ids: list[str]) -> dict[str, str]:
    """Return the unit HA's compiled statistics actually store for each entity.

    ``statistics_during_period`` (called with ``units=None`` in
    ``_fetch_statistics``) returns ``change``/``mean`` values in whatever
    unit is recorded in ``statistics_meta`` for that statistic_id — which is
    **not guaranteed to equal** the live entity's current
    ``unit_of_measurement`` (``_get_unit``). Home Assistant normalizes
    statistics units independently of the live entity for certain device
    classes precisely so historical data stays consistent even if a
    sensor's reported unit changes later (see HA developer docs: "For
    certain device classes, the unit of the statistics is normalized").
    This is a separate, sync-only lookup, so callers must run it via
    ``recorder.async_add_executor_job``, like ``_fetch_statistics``.

    Falls back to an empty dict (caller uses the live unit instead) if the
    metadata API is unavailable or its shape has changed — this is
    read-only defensive fallback, not a hard requirement, matching the
    version-compat approach already used for ``StatisticMeanType``
    (ADR-003).
    """
    from homeassistant.components.recorder.statistics import get_metadata  # noqa: PLC0415

    try:
        metadata = get_metadata(hass, statistic_ids=set(entity_ids))
    except Exception:
        _LOGGER.exception(
            "Effy: could not read statistics metadata; falling back to live "
            "sensor units for change/mean interpretation"
        )
        return {}

    units: dict[str, str] = {}
    for eid, meta_entry in metadata.items():
        try:
            _metadata_id, meta = meta_entry
            unit = meta.get("unit_of_measurement")
        except (TypeError, ValueError, AttributeError):
            continue
        if unit:
            units[eid] = unit
    return units


def _fetch_raw_energy_states(
    hass: HomeAssistant,
    entity_id: str,
    start: datetime,
    end: datetime,
) -> list[tuple[datetime, str]]:
    """Fetch raw state history for one TOTAL_INCREASING/energy-family entity.

    Uses ``state_changes_during_period`` — a public, stable recorder API
    (unlike the internal-table statistics writes documented in the module
    WARNING above); it's the same function HA's own History panel is built
    on. Runs synchronously; callers must invoke this via
    ``recorder.async_add_executor_job``, exactly like ``_fetch_statistics``.

    ``significant_changes_only=False``: every single state write matters
    for the trapezoidal algorithm (ADR-012) — a filtered/deduplicated
    series would hide exactly the small, frequent ticks it needs.
    ``no_attributes=True``: pure performance win here, only ``.state`` and
    ``.last_changed`` are used below.

    Returns (timestamp, raw_state_string) pairs in chronological order,
    including "unavailable"/"unknown" entries —
    ``trapezoidal_slot_contributions`` depends on seeing those to detect
    offline gaps (see its docstring in calculation.py).
    """
    from homeassistant.components.recorder.history import (  # noqa: PLC0415
        state_changes_during_period,
    )

    history_by_entity = state_changes_during_period(
        hass,
        start,
        end,
        entity_id,
        no_attributes=True,
    )
    states = history_by_entity.get(entity_id, [])
    return [(s.last_changed, s.state) for s in states]


def _fetch_last_valid_state_before(
    hass: HomeAssistant,
    entity_id: str,
    before: datetime,
    max_history_days: int,
) -> tuple[datetime, str] | None:
    """Find the most recent *numeric* raw state for entity_id strictly
    before ``before``, escalating through progressively wider (and more
    expensive) lookback stages (ADR-013, staged in ADR-014).

    Only needed when the regular per-cycle raw-history fetch
    (_fetch_raw_energy_states, using include_start_time_state=True) both
    (a) starts mid-outage — its very first entry is already invalid
    (unavailable/unknown/non-numeric) — *and* (b) that same fetch also
    contains an actual recovery: at least one valid reading somewhere in
    it, meaning the sensor came back online within this specific window.
    A merely slow-ticking *online* sensor never reaches this function at
    all: include_start_time_state=True already reliably returns that
    sensor's true last known value as the first entry, however long ago
    it was, with no need for any of this. And a sensor that stays
    *entirely* invalid for the whole window (condition (a) without (b) —
    e.g. an empty battery all night, if its integration reports the
    discharge sensor as unavailable rather than 0) also doesn't reach this
    function: without a recovery, an anchor found here wouldn't be used
    for anything anyway (trapezoidal_slot_contributions only forms a
    transition once a valid reading actually follows the invalid stretch),
    so the caller skips searching until a real reading arrives — meaning
    this runs at most once per outage, right when it ends, not repeatedly
    on every cycle for as long as it lasts.

    Tries _OFFLINE_ANCHOR_LOOKBACK_STAGES in order (30 minutes, then 1
    day), stopping as soon as a stage's query turns up a valid numeric
    reading. Only if every staged attempt comes up completely empty does
    this fall back to searching the entire configured max_history_days —
    the rare, most expensive case (a sensor offline for more than a day),
    not the common one. This staging is what keeps the cost of this
    lookback bounded even when it fires for many sensors at once — e.g.
    right after a Home Assistant restart, before various source
    integrations have reconnected, when it's entirely plausible for many
    energy-family sensors to all have an invalid first entry
    simultaneously. Before this staging existed, every one of them
    independently ran an unbounded, descending, days-long query at once —
    this is what produced a real Home Assistant bootstrap timeout
    (`Setup timed out for bootstrap waiting on {<Task ...
    EffyCoordinator._async_recalculate_recent_and_report()> ...}`),
    which is the incident this staging fixes.

    Runs synchronously; callers must invoke this via
    ``recorder.async_add_executor_job``, exactly like ``_fetch_raw_energy_states``.

    Returns (timestamp, raw_state_string) of the found reading, or None if
    no numeric reading exists at all within max_history_days (a genuinely
    brand-new entity, or one that's been offline longer than that) — in
    either case, the transition into the window is simply left without a
    computed contribution, same as any other "fewer than 2 valid readings"
    case.
    """
    from homeassistant.components.recorder.history import (  # noqa: PLC0415
        state_changes_during_period,
    )

    stages = (*_OFFLINE_ANCHOR_LOOKBACK_STAGES, timedelta(days=max_history_days))
    already_searched: timedelta | None = None
    for stage in stages:
        if already_searched is not None and stage <= already_searched:
            # max_history_days is shorter than a fixed stage already tried
            # (an unusually small configured retention) — nothing wider to
            # gain from repeating the same search.
            continue
        search_start = before - stage
        history_by_entity = state_changes_during_period(
            hass,
            search_start,
            before,
            entity_id,
            no_attributes=True,
            descending=True,
            include_start_time_state=False,
            limit=_OFFLINE_ANCHOR_QUERY_LIMIT,
        )
        for state in history_by_entity.get(entity_id, []):
            if _parse_energy_state(state.state) is not None:
                return (state.last_changed, state.state)
        already_searched = stage
    return None


def _storage_or_default(
    hass: HomeAssistant,
    storage: Storage | None,
    phases: Any,
    max_ids: Collection[str] = (),
) -> Storage:
    """The storage a run reads through: the one it was given, else the recorder's own.

    A caller that gives none (the tests of single functions) gets the behaviour the
    functions had before the storage interface: every read goes to the recorder.
    ``max_ids`` is for such a caller that reads ``max`` (the noise levels).
    """
    if storage is not None:
        return storage
    return RecorderStorage(hass, timings=phases, max_ids=max_ids)


def _fetch_integral_source(
    hass: HomeAssistant, statistic_id: str, start: datetime, end: datetime
) -> tuple[dict[datetime, float], dict[datetime, float]]:
    """Blocking, run in the executor: the stored 5-minute and hourly ``mean`` of one series."""
    from homeassistant.components.recorder.statistics import (  # noqa: PLC0415
        statistics_during_period,
    )

    found: list[dict[datetime, float]] = []
    for period in ("5minute", "hour"):
        result = statistics_during_period(
            hass,
            start,
            end,
            statistic_ids=[statistic_id],
            period=period,
            units=None,
            types={"mean"},
        )
        rows: dict[datetime, float] = {}
        for row in result.get(statistic_id, []):
            ts = row["start"]
            if isinstance(ts, (int, float)):
                ts = datetime.fromtimestamp(ts, tz=timezone.utc)
            if row.get("mean") is not None:
                rows[ts] = float(row["mean"])
        found.append(rows)
    return found[0], found[1]


def _fetch_integral_stored(
    hass: HomeAssistant, statistic_id: str, start: datetime, end: datetime
) -> tuple[dict[datetime, IntegralStat], dict[datetime, IntegralStat]]:
    """Blocking, run in the executor: the stored 5-minute and hourly rows of an integral.

    ``state``, ``sum`` and ``last_reset`` of every row that has a ``state`` and a ``sum``
    (ADR-027 decisions 5 and 9); a row without either is left out.
    """
    from homeassistant.components.recorder.statistics import (  # noqa: PLC0415
        statistics_during_period,
    )

    def moment(value: Any) -> datetime | None:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, tz=timezone.utc)
        return value if isinstance(value, datetime) else None

    found: list[dict[datetime, IntegralStat]] = []
    for period in ("5minute", "hour"):
        result = statistics_during_period(
            hass,
            start,
            end,
            statistic_ids=[statistic_id],
            period=period,
            units=None,
            types={"state", "sum", "last_reset"},
        )
        rows: dict[datetime, IntegralStat] = {}
        for row in result.get(statistic_id, []):
            ts = moment(row["start"])
            if ts is None or row.get("sum") is None or row.get("state") is None:
                continue
            rows[ts] = IntegralStat(
                float(row["state"]), float(row["sum"]), moment(row.get("last_reset"))
            )
        found.append(rows)
    return found[0], found[1]


def _fetch_statistics(
    hass: HomeAssistant,
    entity_ids: list[str],
    start: datetime,
    end: datetime,
    max_ids: Collection[str] = frozenset(),
) -> dict[str, list[StatRow]]:
    """Blocking call to fetch 5-minute statistics – run in executor.

    Every row has ``mean`` and ``change``; the ids in ``max_ids`` (the PV inputs, whose noise
    levels need the recorder's ``max``, ADR-030) also have ``max``. No other row carries it:
    it would add a quarter to every statistics row of the cache and the debug export.
    """
    from homeassistant.components.recorder.statistics import (  # noqa: PLC0415
        statistics_during_period,
    )

    # The ids that want ``max`` are read apart from the others; a read of one kind is one call.
    with_max = [sid for sid in entity_ids if sid in max_ids]
    without_max = [sid for sid in entity_ids if sid not in max_ids]
    result: dict[str, list[StatRow]] = {}
    for ids, types in (
        (with_max, {"mean", "change", "max"}),
        (without_max, {"mean", "change"}),
    ):
        if ids:
            result.update(
                statistics_during_period(
                    hass,
                    start,
                    end,
                    statistic_ids=ids,
                    period="5minute",
                    units=None,
                    types=types,
                )
            )

    # Defensive normalization: statistics_during_period is documented to
    # return "start" as a tz-aware datetime, but some HA core versions
    # (observed in the wild) return a float unix timestamp instead.
    # Normalize to tz-aware datetime so downstream code always gets a real
    # datetime object instead of crashing on `.tzinfo`.
    for rows in result.values():
        for row in rows:
            start_val = row.get("start")
            if isinstance(start_val, (int, float)):
                row["start"] = datetime.fromtimestamp(start_val, tz=timezone.utc)

    return result


# Columns of a stored row the writer controls: it writes mean and state and clears the
# rest (an update replaces every column, TASK-0007a), so a row is only "already right"
# if these are empty too. ``state`` and ``sum`` are not compared: Home Assistant's
# ``statistics_during_period`` silently discards both for a series whose metadata has
# ``has_sum`` false, which Effy's always has (verified in the source of 2026.10.4; the
# first Pi record showed ``state stored None`` in every row). The writer's ``state`` is
# the row's own value (5-minute: the mean; hourly: the last slot, which is in the mean),
# so an equal ``mean`` and empty columns are what the writer wrote (ADR-024 Amendment
# 2026-10-26).
_CLEARED_COLUMNS = ("min", "max", "last_reset")
_COMPARED_TYPES = {"mean", *_CLEARED_COLUMNS}


def _unchanged_slots(
    hass: HomeAssistant,
    statistic_id: str,
    period: str,
    expected: dict[datetime, float],
) -> tuple[frozenset[datetime], str, dict[datetime, float]]:
    """Starts of the stored rows that equal ``expected`` (start -> mean) exactly.

    Also returns a one-line diagnosis: how many stored rows were read, how many were
    equal and, for each of the others, which column differed, with the first pair of
    values (the first Pi run found nothing unchanged and could not say why), and the
    stored value (``mean``) of every row whose start is one of ``expected``, equal or
    not, for the PV delta (ADR-027 decision 2). It is the same single read.
    """
    from homeassistant.components.recorder.statistics import (  # noqa: PLC0415
        statistics_during_period,
    )

    first, last = min(expected), max(expected)
    last_end = last + timedelta(minutes=SLOT_MINUTES if period == "5minute" else 60)
    result: dict[str, list[StatRow]] = statistics_during_period(
        hass, first, last_end, {statistic_id}, period, None, _COMPARED_TYPES
    )
    rows = result.get(statistic_id, [])
    same: set[datetime] = set()
    stored: dict[datetime, float] = {}
    why = {"start": 0, "mean": 0, "columns": 0}
    seen = 0
    sample = ""
    for row in rows:
        raw_start = row.get("start")  # a datetime, or a unix timestamp on some versions
        start: Any = (
            datetime.fromtimestamp(raw_start, tz=timezone.utc)
            if isinstance(raw_start, (int, float))
            else raw_start
        )
        want = expected.get(start)
        if want is None:
            why["start"] += 1
            sample = sample or f"start {raw_start!r} is not one of the new rows"
            continue
        seen += 1
        if isinstance(row.get("mean"), (int, float)):
            stored[start] = float(row["mean"])
        reason, detail = "", ""
        if row.get("mean") != want:
            reason, detail = "mean", f"mean stored {row.get('mean')!r}, new {want!r}"
        else:
            for column in _CLEARED_COLUMNS:
                if row.get(column) is not None:
                    reason, detail = "columns", f"{column} stored {row.get(column)!r}"
                    break
        if not reason:
            same.add(start)
            continue
        why[reason] += 1
        sample = sample or f"{detail} at {start.isoformat()}"
    text = (
        f"{period}: read {len(rows)}, equal {len(same)}, missing {len(expected) - seen},"
        f" start unexpected {why['start']}, mean differs {why['mean']},"
        f" columns set {why['columns']}" + (f"; first: {sample}" if sample else "")
    )
    return frozenset(same), text, stored


def _unchanged_rows(
    hass: HomeAssistant,
    statistic_id: str,
    unit: str,
    short: list[tuple[datetime, float]],
    hourly: dict[datetime, tuple[float, float]],
    notes: dict[str, str] | None = None,
    values: bool = False,
) -> dict[str, Any]:
    """Which rows of one series are already exactly what the writer would write.

    Blocking: run in the recorder's executor, one series at a time. A series whose
    stored unit differs from ``unit`` (or has no metadata yet) has nothing unchanged:
    the import is what updates the metadata. ``short`` is the 5-minute rows to write,
    ``hourly`` the hourly ones.

    The result has the unchanged starts, ``"short"`` and ``"hourly"``. With ``values``
    it also has ``"stored"``: the stored 5-minute value of every row to write that is
    stored, converted to ``unit`` by the unit in the metadata (``{}`` with no
    metadata: such a value counts as 0). Only the PV inputs' effective series ask for
    it (ADR-024 Amendment 2026-11-09): their values cross to the event loop, where the
    PV delta is computed; every other series returns only its unchanged starts. It
    is the same read that finds the unchanged rows, never an additional one.
    """
    nothing: frozenset[datetime] = frozenset()
    stored_unit = _get_statistics_units(hass, [statistic_id]).get(statistic_id)
    if stored_unit != unit:
        if notes is not None:
            notes[statistic_id] = (
                "no metadata stored"
                if stored_unit is None
                else f"unit stored {stored_unit!r}, new {unit!r}: written in full"
            )
        result: dict[str, Any] = {"short": nothing, "hourly": nothing}
        if values:
            result["stored"] = {}
            if stored_unit is not None and short:
                _same, _text, stored = _unchanged_slots(hass, statistic_id, "5minute", dict(short))
                result["stored"] = {
                    start: convert_unit(value, stored_unit, unit) for start, value in stored.items()
                }
        return result
    found_short, text_short, stored_short = (
        _unchanged_slots(hass, statistic_id, "5minute", dict(short)) if short else (nothing, "", {})
    )
    found_hourly, text_hourly, _stored_hourly = (
        _unchanged_slots(
            hass, statistic_id, "hour", {h: mean for h, (mean, _state) in hourly.items()}
        )
        if hourly
        else (nothing, "", {})
    )
    if notes is not None:
        notes[statistic_id] = "; ".join(text for text in (text_short, text_hourly) if text)
    result = {"short": found_short, "hourly": found_hourly}
    if values:
        result["stored"] = stored_short
    return result


class RecorderStorage:
    """Reads from the recorder; the storage underneath a ``Cache``."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        timings: Any = None,
        max_ids: Collection[str] = (),
    ) -> None:
        self._hass = hass
        self._timings = timings
        # The statistic ids whose rows carry the recorder's ``max`` (the PV inputs, ADR-030):
        # always, whichever read asks for them first, so that the cache above never merges
        # rows without it into a series that has it.
        self._max_ids = frozenset(max_ids)

    def set_timing(self, timings: Any) -> None:
        """The timing record of the run that holds the recorder-job lock (ADR-022)."""
        self._timings = timings

    async def _job(
        self, function: Callable[..., _T], *args: Any, label: str = "", source: str = ""
    ) -> _T:
        recorder = get_recorder(self._hass)
        if self._timings is None:
            result: _T = await recorder.async_add_executor_job(function, self._hass, *args)
            return result
        timed: _T = await self._timings.recorder_job(
            recorder, function, self._hass, *args, label=label, source=source
        )
        return timed

    async def raw_states(self, entity_id: str, start: datetime, end: datetime) -> list[RawState]:
        result: list[RawState] = await self._job(
            _fetch_raw_energy_states, entity_id, start, end, label="raw states", source=entity_id
        )
        return result

    async def last_valid_state_before(
        self, entity_id: str, before: datetime, max_history_days: int
    ) -> RawState | None:
        result: RawState | None = await self._job(
            _fetch_last_valid_state_before,
            entity_id,
            before,
            max_history_days,
            label="anchor lookback",
            source=entity_id,
        )
        return result

    async def statistics(
        self, entity_ids: list[str], start: datetime, end: datetime
    ) -> dict[str, list[StatRow]]:
        extra = (self._max_ids,) if self._max_ids else ()
        result: dict[str, list[StatRow]] = await self._job(
            _fetch_statistics, list(entity_ids), start, end, *extra, label="power statistics"
        )
        return result

    async def stored_means(
        self, statistic_id: str, start: datetime, end: datetime
    ) -> tuple[dict[datetime, float], dict[datetime, float]]:
        result: tuple[dict[datetime, float], dict[datetime, float]] = await self._job(
            _fetch_integral_source,
            statistic_id,
            start,
            end,
            label="integral source",
            source=statistic_id,
        )
        return result

    async def stored_integral(
        self, statistic_id: str, start: datetime, end: datetime
    ) -> tuple[dict[datetime, IntegralStat], dict[datetime, IntegralStat]]:
        result: tuple[dict[datetime, IntegralStat], dict[datetime, IntegralStat]] = await self._job(
            _fetch_integral_stored,
            statistic_id,
            start,
            end,
            label="integral rows",
            source=statistic_id,
        )
        return result

    async def statistics_units(self, entity_ids: list[str]) -> dict[str, str]:
        result: dict[str, str] = await self._job(
            _get_statistics_units, list(entity_ids), label="units"
        )
        return result

    async def unchanged_rows(
        self,
        statistic_id: str,
        unit: str,
        short: list[tuple[datetime, float]],
        hourly: dict[datetime, tuple[float, float]],
        notes: dict[str, str] | None = None,
        values: bool = False,
    ) -> dict[str, Any]:
        result: dict[str, Any] = await self._job(
            _unchanged_rows,
            statistic_id,
            unit,
            short,
            hourly,
            notes,
            values,
            label="stored rows",
            source=statistic_id,
        )
        return result

    def written(self, statistic_ids: list[str], start: datetime, end: datetime) -> None:
        """Nothing is kept here, so nothing is stale."""
        return None

    def unit(self, entity_id: str) -> str:
        unit: str = _get_unit(self._hass, entity_id)
        return unit

    def state_class(self, entity_id: str) -> str | None:
        state_class: str | None = _get_state_class(self._hass, entity_id)
        return state_class

    def retention_days(self) -> int:
        days: int = _get_short_term_retention_days(self._hass)
        return days
