"""What several history topics need: classification, slot helpers and rebuild windows."""

from __future__ import annotations
from collections.abc import Awaitable, Callable, Collection, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any
from homeassistant.core import HomeAssistant
from ..sensor_utils import (
    RECORDER_SETTLE,
    SLOT_MINUTES,
    is_energy_family,
    to_power_equivalent,
)
from ..calculation import (
    EFF_VALIDATION_DELAY,
    NoiseLevels,
    SensorReading,
    drop_open_slot,
)
from ..const import (
    CONF_MAX_HISTORY_DAYS,
    DEFAULT_MAX_HISTORY_DAYS,
)
from ..cache import Cache
from ..debug_export import ExportOutcome, ExportRecord
from ..recorder_storage import RecorderStorage
from ..storage import Storage
from ..inputs import (
    pv_noise_deduction_on,
)
from .timings import (
    _NO_TIMINGS,
)
from ..recorder_storage import (
    _storage_or_default,
)
from .writer import (
    _PvDeltas,
)
from ..storage import StatRow

_RecalcResult = tuple[
    int, datetime | None, set[str], dict[str, tuple[float, str]], _PvDeltas | None
]

# What the coordinator hands to a history run that is to be exported: it receives the
# record and either writes the file and says where, or returns ``None`` when it writes the
# file later (the coordinator does, after the rebuilds).
ExportHook = Callable[[ExportRecord], Awaitable["ExportOutcome | None"]]

# How far back the slot-timer-driven "recent" recalculation (ADR-011,
# ADR-012) looks for candidate slots to rewrite, every time it runs
# (~every 5 minutes). Deliberately small and, since ADR-014, deliberately
# NOT tied to TRAPEZOID_MAX_MINUTES (unlike _RAW_HISTORY_BOUNDARY_MARGIN
# above) — this constant controls how many slots get rewritten (a write-
# volume cost) every single cycle, whereas the boundary margin only
# controls how much *extra raw history is read* to correctly anchor that
# smaller write. Widening this to match the 120-minute cap would mean
# rewriting up to 2 hours of statistics every ~5 minutes for every sensor
# — reintroducing the exact cost (and the "recalculated_from always shows
# the window size" symptom) ADR-013 shrank this away from in the first
# place, just at a different size. This window is only the *base* range of an
# idle cycle, though: since the ADR-014 Amendment (2026-10-05) a jump that
# arrives inside this window extends the rewrite range back to where that
# jump's own distribution window starts (RECENT_REWRITE_MAX_LOOKBACK
# below), so a jump that took longer than this window to arrive is no
# longer left half-written (stale 0s from the "no new reading yet"
# synthetic continuation) until the next full history recalc — idle cycles
# stay this cheap, and only a cycle that actually saw a jump pays for the
# wider rewrite. See ADR-011/012/013 for why this window exists at all,
# and ADR-014 (+ Amendment) for why it doesn't grow with the cap. A
# genuinely long-neglected sensor (e.g. HA itself was down for days) is
# still corrected eventually by the next full history recalc, whose own
# window is much larger (max_history_days) — same fallback as before.
RECENT_RECALC_WINDOW = timedelta(minutes=20)

# Hard bound on how far back a jump-triggered extension of the slot-timer
# rewrite range may reach (ADR-014 Amendment 2026-10-05, item 4). Normal
# jumps reach at most TRAPEZOID_MAX_MINUTES (+ RECENT_RECALC_WINDOW) back;
# only an offline-recovery jump (uncapped window, starts at the last
# pre-outage reading) can reach further, and one day is enough to cover an
# overnight outage or an HA restart without letting a single cycle rewrite
# days of statistics. An older gap is left to the next full history recalc,
# as before.
RECENT_REWRITE_MAX_LOOKBACK = timedelta(days=1)


def recent_trigger_since(previous_run: datetime | None, now: datetime) -> datetime:
    """The ``trigger_since`` argument for ``async_recalculate_recent``
    (ADR-014 Amendment 2026-10-06): how far back a counter jump / offline
    recovery may have arrived without any cycle having applied it yet.

    ``previous_run`` is the ``now`` of the last cycle that *completed*
    (kept in memory by EffyCoordinator). Every trigger up to that moment was
    seen by a cycle, so only later ones are still outstanding — in normal
    5-minute operation this is inside RECENT_RECALC_WINDOW and changes
    nothing; after a pause (HA restart, suspended host, failed cycles) it
    reaches back across the pause. On the first cycle of a session there is
    no previous run, and nothing is known about what happened while HA was
    down, so a one-off catch-up window of RECENT_REWRITE_MAX_LOOKBACK is
    assumed.
    """
    if previous_run is None:
        return now - RECENT_REWRITE_MAX_LOOKBACK
    return previous_run


def _stat_field_for(state_class: str | None, unit: str) -> str:
    """Return the statistics field to read for a given state class (ADR-003).

    Delegates the energy-vs-power classification to
    ``sensor_utils.is_energy_family`` (ADR-012) so this can't silently
    diverge from sensor.py's derived-power entity setup, which needs the
    same classification.
    """
    return "change" if is_energy_family(state_class, unit) else "mean"


def _readings_for_slot(
    slot: datetime,
    slot_duration_minutes: int,
    entity_ids: list[str],
    indexed: dict[str, dict[datetime, StatRow]],
    state_classes: dict[str, str | None],
    units: dict[str, str],
) -> list[SensorReading]:
    """Build SensorReadings for one time slot from pre-indexed statistics.

    TOTAL_INCREASING / TOTAL-as-energy sensors supply a ``change`` value in
    Wh/kWh — the energy accumulated during the slot.  MEASUREMENT / TOTAL-as-
    power sensors supply ``mean`` in W/kW (already average instantaneous power).

    To make all sensors comparable inside ``distribute_loss``, Wh/kWh deltas
    are converted to W-equivalent average power by dividing by the slot
    duration in hours:

        W_equiv = Wh_delta / (slot_minutes / 60)

    The slot duration is passed explicitly so this function does not hard-code
    the 5-minute assumption — it is consistent with the live path which uses
    the actual elapsed time between reset_ts and updated_ts.

    ``original_unit`` is updated from Wh → W (kWh → kW) so that
    ``effective_in_original_unit`` converts the W result back to W, which is
    the natural output unit for an interval-average sensor value (ADR-008).
    """
    readings: list[SensorReading] = []
    for eid in entity_ids:
        slot_row: StatRow | None = indexed.get(eid, {}).get(slot)
        if slot_row is None:
            continue
        unit = units[eid]
        field = _stat_field_for(state_classes.get(eid), unit)
        raw_val: float | None = slot_row.get(field)
        if raw_val is None:
            continue
        value, effective_unit = to_power_equivalent(raw_val, unit, slot_duration_minutes)
        readings.append(SensorReading(entity_id=eid, raw_value=value, original_unit=effective_unit))
    return readings


def create_storage(
    hass: HomeAssistant,
    *,
    clock: Callable[[], datetime],
    warn: Callable[[str], None] | None = None,
    max_ids: Collection[str] = (),
) -> Cache:
    """The storage the coordinator hands to every run: a cache over the recorder (ADR-025).

    ``max_ids``: the statistic ids that are read with the recorder's ``max`` (the PV inputs).
    """
    return Cache(
        RecorderStorage(hass, max_ids=max_ids),
        clock=clock,
        settle=RECORDER_SETTLE,
        warn=warn,
    )


def _drop_open_slot(
    series: dict[str, dict[str, Any]],
    now: datetime,
) -> dict[str, dict[str, Any]]:
    """Apply ``calculation.drop_open_slot`` to every entity of one per-sensor
    series (ADR-016 Amendment 2026-10-16). Returns a new dict; an entity that
    has nothing left afterwards is left out, so it is neither written nor
    reported as touched."""
    result: dict[str, dict[str, Any]] = {}
    for statistic_id, info in series.items():
        slot_values = drop_open_slot(info["slot_values"], now, SLOT_MINUTES)
        if slot_values:
            result[statistic_id] = {**info, "slot_values": slot_values}
    return result


def _last_slot_values(
    *series: dict[str, dict[str, Any]],
) -> dict[str, tuple[float, str]]:
    """Extract each entity's most-recent-slot ``(value, unit)`` across one
    or more per-sensor series (ADR-016).

    Each series maps a statistic_id to ``{"unit", "slot_values"}``, with
    ``slot_values`` a ``(timestamp, value)`` list in ascending slot order
    (guaranteed by ``_compute_effective_slots`` — see the comment on
    ``_write_recorder_statistics``'s hourly-aggregation loop for the same
    assumption already relied on elsewhere). The last entry is therefore
    the latest slot written *this run* for that entity — not necessarily
    "now" itself (a sensor that came back online mid-window may have its
    latest write short of ``now``), but the most recent one this
    recalculation actually produced, which is the best available stand-in
    for "the current value" (ADR-016).

    Statistic ids across per_sensor/per_sensor_power/per_sensor_smoothed
    never collide (they carry different suffixes — ``_effy_entity_id`` vs
    ``_effy_power_entity_id`` vs ``_effy_smoothed_entity_id``), so merging
    all given series into one dict is safe.
    """
    last_values: dict[str, tuple[float, str]] = {}
    for one_series in series:
        for statistic_id, info in one_series.items():
            slot_values: list[tuple[datetime, float]] = info["slot_values"]
            if not slot_values:
                continue
            _last_slot, last_value = slot_values[-1]
            last_values[statistic_id] = (last_value, info["unit"])
    return last_values


async def _classify_sensors(
    hass: HomeAssistant,
    recorder: Any,
    entity_ids: list[str],
    storage: Storage | None = None,
) -> dict[str, tuple[str, bool]]:
    """``entity_id -> (unit, is_energy_family)``, the unit being the one the
    statistics are stored in (``_get_statistics_units``), like
    ``_compute_effective_slots``."""
    storage = _storage_or_default(hass, storage, _NO_TIMINGS)
    stats_units: dict[str, str] = await storage.statistics_units(entity_ids)
    result: dict[str, tuple[str, bool]] = {}
    for eid in entity_ids:
        unit = stats_units.get(eid) or storage.unit(eid)
        result[eid] = (unit, _stat_field_for(storage.state_class(eid), unit) == "change")
    return result


def _slot_floor(moment: datetime) -> datetime:
    """The start (UTC) of the slot that holds ``moment``."""
    seconds = SLOT_MINUTES * 60
    epoch = moment.timestamp()
    return datetime.fromtimestamp(epoch - (epoch % seconds), tz=timezone.utc)


def _levels_to_deduct(
    entry_options: dict[str, Any], noise: Mapping[str, NoiseLevels] | None
) -> Mapping[str, NoiseLevels]:
    """The levels the waterfall and the activity test deduct: none while the noise switch is
    off (ADR-030 decision 8)."""
    return (noise or {}) if pv_noise_deduction_on(entry_options) else {}


def _unseen_settled_slots(
    last_slot: datetime | None, now: datetime, window: timedelta
) -> tuple[datetime, datetime] | None:
    """The first and the last slot a machine has still to take, or ``None`` for none.

    The last is the last slot that is 125 min old at ``now`` (the machines take a slot only
    then); the first is the one after ``last_slot``, and for a state that has none, or one
    that lies more than ``window`` back, the slot ``window`` before the last (ADR-023
    decision 9). Both start on a slot boundary.
    """
    slot_seconds = SLOT_MINUTES * 60
    settled = (now - EFF_VALIDATION_DELAY).timestamp()
    last = datetime.fromtimestamp(settled - (settled % slot_seconds), tz=timezone.utc)
    floor = last - window
    first = last_slot + timedelta(seconds=slot_seconds) if last_slot is not None else floor
    first = max(first, floor)
    first = datetime.fromtimestamp(
        first.timestamp() - (first.timestamp() % slot_seconds), tz=timezone.utc
    )
    return None if first > last else (first, last)


def efficiency_rebuild_window(entry_options: dict[str, Any], keep_days: int) -> timedelta:
    """How far back a history rebuild replays: ``min(max_history_days, keep_days)`` days.

    The short-term statistics the machine reads exist only as long as the recorder keeps
    them (ADR-023 decision 9), and the history recalculation only rewrites
    ``max_history_days`` of them.
    """
    configured = int(entry_options.get(CONF_MAX_HISTORY_DAYS, DEFAULT_MAX_HISTORY_DAYS))
    return timedelta(days=min(configured, keep_days))
