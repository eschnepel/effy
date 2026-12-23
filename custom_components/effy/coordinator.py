"""
=====================================================================
 LIVE-PATH DISABLED — 2026-07-09. See disabled/README.md.

 EffyCoordinator partially remains: the slot-aligned timer drives a
 history-path computation of recent slots (async_recalculate_recent,
 ADR-011, ADR-012) instead of live event accumulation.

 Everything event-driven (LiveReading, state-change listeners, the
 debounce timer, live Wh/kWh->W accumulation) has been moved,
 unmodified, to disabled/coordinator_live.py. Do not reimplement any
 of it here from memory — restore that file instead if live-path
 support is turned back on.
=====================================================================

EffyCoordinator – history-driven slot computation.
(Origin: ADR-006 Option C. Slot timer: ADR-010. Slot→history wiring:
ADR-011. Trapezoidal energy redistribution + "recalculated from"
tracking: ADR-012. Live event path disabled — see banner above.)

Architecture (current)
-----------------------
One coordinator is created per config entry and stored in ``hass.data``.
It owns:
  - A push registry for effective-value distributions: child EffySensor
    instances subscribe and would receive a computed effective value
    after each recalculation — not currently used, since
    async_recalculate_recent writes statistics directly and does not
    (yet) push a live value. See ADR-011 for why a live push cannot
    substitute for this write in the first place (no API to backdate a
    live state into an already-closed slot).
  - A separate, single-value push for the "recalculated from" timestamp
    (ADR-012): both the slot timer below and a manual history rewrite
    (button.py) report the earliest slot they changed, via
    set_recalculated_from — used by EffyRecalculatedFromSensor.
  - A third push registry, keyed by each derived entity's own entity_id
    (subscribe_updates / notify_updated): after either recalculation path
    writes new statistics for an entity, that entity gets its live state
    pushed as the ``(value, unit)`` of the last (most recent) slot just
    written for it (ADR-016 — revisits the "unknown"-only push this used
    to do; see notify_updated's own docstring for the "right value,
    provisionally wrong slot" tradeoff this accepts) — used by
    EffySensor/EffyDerivedPowerSensor/EffySmoothedSensor so dashboard
    cards show something other than "unknown" between recalculations,
    and so a state_changed event fires either way for cards that only
    refresh on that event (e.g. history/statistics graph cards).
  - The recorder-synchronized slot trigger (TASK-0006, as Shady's
    TASK-0041; supersedes the wall-clock trigger of ADR-010/ADR-011
    Decision 3): the recorder's own EVENT_RECORDER_5MIN_STATISTICS_GENERATED,
    fired from inside its 5-minute compile, starts a *slot job*. The job
    probes (history.async_probe_last_slot_ready, one await-and-retry loop on
    the event loop, at most MAX_PROBES retries, PROBE_INTERVAL apart) until
    the last completed slot's power-family statistics are readable — the
    event fires *before* the recorder commits — and then runs
    history.async_recalculate_recent (ADR-011, ADR-012) once. The former
    wall-clock timer (SLOT_TIMER_LAG_SECONDS after every SLOT_MINUTES
    boundary) stays only as a watchdog: it starts a job when none was
    started for WATCHDOG, so a silently missing event cannot stop the
    recalculation (it also starts the first job after a restart). The
    recomputed range is dynamic, not a fixed single slot — see
    async_recalculate_recent's docstring (a trapezoidal-redistributed
    energy jump, ADR-012, can touch more than one slot).
  - TASK-0007a: the first job after a restart is held until the first
    recorder event (the watchdog counts from setup before any job), and when
    the last completed slot is the last of its hour the slot job rewrites that
    hour's long-term row after its recent recalculation, under the lock.
  - TASK-0005 Stage 2 (ADR-018): the standby power machine. When at least one
    BMS input is configured, every slot job feeds it after its recent
    recalculation, still under the lock (history.async_update_standby reads the
    statistics that recalculation just wrote). The state lives here; the
    standby sensor restores it at start (restore_standby) and receives it after
    every job (subscribe_standby). Nothing is fed before the sensor has
    restored, and the first feed after a start is the replay of ADR-018 §5 —
    inside the slot job, so it never blocks Home Assistant's startup.
  - TASK-0020 (ADR-023): the charge/discharge efficiency machine, the same way. With
    a complete counter pair every slot job feeds it after the standby update and
    before the closing step (history.async_update_efficiency), under the lock. The
    state lives here; the efficiency sensors restore it (restore_efficiency) and get it
    after every job (subscribe_efficiency). Nothing is fed before one has restored; the
    first feed after a start catches up the slots after the restored one, at most 3 days.
  - TASK-0025 (ADR-023): the battery machine of the battery efficiency, the same way and
    right after the efficiency machine (history.async_update_battery); it needs the
    charge and discharge counters and the SoC sensor, and no pair. The state lives here;
    the battery sensors restore it (restore_battery) and get it after every
    job (subscribe_battery). A history recalculation replays it (async_rebuild_battery).
  - TASK-0061 (ADR-030 decision 5): the loss fit, fed after the standby update and the
    noise levels (history.async_update_loss), whatever the switch says; it measures and
    changes no value. The state lives here and in its own store (loss_state), loaded at the
    first job, so a restart catches up from the recorder. A history recalculation replays
    it right after the standby rebuild (async_rebuild_loss).
  - One lock that serializes the recent recalculation and the history
    recalculation (button), see "Thread safety".
  - A small, volatile, in-memory cache of each energy-family entity's
    last known valid reading (last_valid_energy_readings, ADR-015) — not
    the disabled live path's LiveReading cache below, a much lighter
    weight one used purely to let history.py skip a recorder query when
    it already knows the answer from an earlier cycle this session.

No state-change listeners are registered and no *live-path* LiveReading
cache exists while the live path is disabled — see disabled/coordinator_live.py
for that implementation, including the full accumulator formulas.

Thread safety
-------------
HA dispatches async_call_later callbacks and bus listeners on the event loop
thread, so the coordinator's own state needs no thread lock. What can overlap
is *work*: a slot job's recent recalculation and the button's history
recalculation each await recorder reads and writes, and the older snapshot of
a long history job could overwrite a slot the recent job just wrote correctly.
Both therefore run under one asyncio.Lock (``_recorder_job_lock``); the second
waits, it is not skipped (human decision 2026-10-16, as Shady's
``async_run_cache_job``).
"""

from __future__ import annotations

import asyncio
import copy
import logging
import math
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from functools import partial
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_RECORDER_5MIN_STATISTICS_GENERATED
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import (
    async_call_later,
    async_track_point_in_utc_time,
    async_track_state_change_event,
)
from homeassistant.helpers.storage import Store

from .calculation import (
    DrainState,
    EfficiencyReading,
    LossDistribution,
    LossFit,
    LossState,
    LossPublished,
    RunState,
    BatteryState,
    band_efficiency,
    drain_burst_slots,
    drain_keep_estimate,
    drain_seed_estimate,
    drain_state_from_restore,
    efficiency_reading,
    loss_keep_state,
    loss_pinned_fit,
    loss_published,
    loss_state_is_joint,
    noise_offset_published,
    loss_restore_data,
    loss_state_from_restore,
    next_local_midnight,
    rebuild_summary,
    run_keep_estimates,
    run_seed_estimates,
    run_state_from_restore,
    battery_keep_estimate,
    capacity_result,
    CapacityResult,
    battery_state_from_restore,
    NoiseLearned,
    NoiseLevels,
    OffsetScoreSlot,
    noise_learned_from_data,
    noise_learned_to_data,
    noise_levels_frozen,
    noise_refit_due,
)
from .const import (
    CONF_DEBUG_EXPORT,
    CONF_FORMULA_SIGNATURE,
    CONF_NOISE_LEVELS,
    DOMAIN,
    HOUSEHOLD_CONSUMPTION_ENTITY_ID,
    HOUSEHOLD_CONSUMPTION_TODAY_ENTITY_ID,
    HOUSEHOLD_CONSUMPTION_TOTAL_ENTITY_ID,
    PV_DELTA_TODAY_ENTITY_ID,
    PV_DELTA_TOTAL_ENTITY_ID,
)
from .debug_export import DIRECTORY, ExportOutcome, ExportRecord, export_to_file
from .delta_integrals import Base, DeltaIntegral, DeltaIntegrals, Kind
from .inputs import (
    additional_ids,
    all_input_ids,
    bms_input_ids,
    charge_id,
    consumption_inputs,
    discharge_id,
    eps_id,
    grid_export_id,
    grid_import_id,
    household_export_id,
    household_import_id,
    max_soc_id,
    min_soc_id,
    noise_offset_percentile,
    noise_offset_score,
    noise_offset_search,
    output_ids,
    pv_input_ids,
    pv_noise_deduction_on,
    signature_consumption_inputs,
    signature_pv_inputs,
    soc_id,
)
from .history import (
    _local_tz,
    async_derive_household_integrals,
    async_derive_pv_delta_integrals,
    async_learn_noise_levels,
    async_probe_last_slot_ready,
    async_push_noise_deducted_history,
    async_read_delta_bases,
    async_read_last_recorded_means,
    async_read_offset_scoring_slots,
    async_read_pv_scales,
    async_fill_bursts,
    async_recalculate_history,
    async_recalculate_recent,
    async_rebuild_battery,
    async_rebuild_efficiency,
    async_rebuild_loss,
    async_rebuild_standby,
    async_rederive_pv_combined,
    async_rewrite_hourly,
    async_update_battery,
    async_update_efficiency,
    async_update_loss,
    async_update_noise_deducted,
    async_update_standby,
    create_storage,
    recent_trigger_since,
)
from .sensor_utils import RECORDER_SETTLE, SLOT_MINUTES

_LOGGER = logging.getLogger(__name__)

# How long after every SLOT_MINUTES wall-clock boundary the slot-aligned
# timer fires (see EffyCoordinator._schedule_next_slot_timer, ADR-010,
# ADR-011). Since TASK-0006 this timer is only the watchdog of the
# recorder-synchronized trigger (see the module banner): the job it starts
# probes until the recorder has compiled the slot, so the short lag no
# longer risks reading a slot that is not there yet.
SLOT_TIMER_LAG_SECONDS = 5

# Recorder-synchronized slot job (TASK-0006, as Shady's TASK-0041): the
# recorder fires EVENT_RECORDER_5MIN_STATISTICS_GENERATED from inside its
# compile, *before* the session commits, so a slot job first probes — one
# first read plus up to MAX_PROBES retries, PROBE_INTERVAL apart, with an
# ``await`` on the event loop — until the last completed slot is readable.
# The wall-clock timer starts a job only if none was started for WATCHDOG.
PROBE_INTERVAL = timedelta(seconds=1)
MAX_PROBES = 5
WATCHDOG = timedelta(minutes=6)

# Type alias for a subscriber callback.
SubscriberCallback = Callable[[LossDistribution], None]
RecalculatedFromCallback = Callable[[datetime], None]
# (value, unit) of the entity's last-written slot this run, or (None, None)
# if no value is known for it (ADR-016) — see notify_updated/subscribe_updates.
EntityUpdateCallback = Callable[[float | None, str | None], None]
# The standby power machine's state after every slot job (ADR-018 §5).
StandbyCallback = Callable[[DrainState], None]
# The efficiency machine's state after every slot job (ADR-023 decision 9).
EfficiencyCallback = Callable[[RunState], None]
# The battery machine's state after every slot job (ADR-023 decision 9).
BatteryCallback = Callable[[BatteryState], None]
LossCallback = Callable[[LossPublished], None]
# A PV delta integral after it changed: a booking, the midnight or the base (ADR-027 decision 3).
DeltaIntegralCallback = Callable[[DeltaIntegral], None]
# The version of the loss fit's store; ``loss_state_from_restore`` checks its own.
_LOSS_STORE_VERSION = 1
# How long a change waits before it is written (the slot job changes it every five minutes).
_LOSS_SAVE_DELAY = 60.0


@dataclass(frozen=True)
class _OffsetRequest:
    """The slots read under the lock and what to score them with."""

    slots: list[OffsetScoreSlot]
    algorithm: str
    in_use: int
    date: str
    variant: str


@dataclass
class _OffsetScoring:
    """The daily scoring of the offset percentile candidates (ADR-030 decision 6, Amendment
    2026-12-18, TASK-0063): ``result`` is the attribute ``noise_offset_search`` of the loss
    fit sensor, ``scored_on`` and ``scored_for`` the day and the options it was last read for,
    ``due`` that the levels were learned again since, ``request`` what waits for the search
    that runs after the lock, ``sequence`` the number of the last search started."""

    result: dict[str, Any] | None = None
    scored_on: date | None = None
    scored_for: tuple[str, int, str] | None = None
    due: bool = False
    request: _OffsetRequest | None = None
    sequence: int = 0


def _next_slot_trigger_delay(
    now: datetime,
    slot_minutes: int = SLOT_MINUTES,
    lag_seconds: float = SLOT_TIMER_LAG_SECONDS,
) -> float:
    """Seconds from ``now`` until the next slot-aligned trigger.

    Slot boundaries are wall-clock aligned multiples of ``slot_minutes``
    (e.g. :00, :05, :10, ... for slot_minutes=5), matching the HA recorder
    statistics slots used by the history path (ADR-003, sensor_utils.SLOT_MINUTES)
    — the same grid, not a separately-invented interval. The trigger itself
    fires ``lag_seconds`` after each boundary (ADR-011). If that point has
    already passed within the current slot (i.e. ``now`` is past
    ``lag_seconds`` into the slot), the delay skips forward to the
    following slot's trigger instead of returning a stale/negative delay.
    """
    slot_seconds = slot_minutes * 60
    epoch = now.timestamp()
    current_slot_start = epoch - (epoch % slot_seconds)
    trigger_at = current_slot_start + lag_seconds
    if trigger_at <= epoch:
        trigger_at += slot_seconds
    return trigger_at - epoch


class EffyCoordinator:
    """
    Central coordinator for one Effy config entry.

    Reduced shell while the live path is disabled — see module banner.

    Lifecycle
    ---------
    Created in async_setup_entry, torn down via async_shutdown (called from
    async_unload_entry).  Child sensors subscribe in async_added_to_hass and
    unsubscribe in async_will_remove_from_hass.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self._hass = hass
        self._entry = entry
        # Input sensors by role (ADR-019). ``_input_ids`` is the mixed pool the
        # waterfall works on; the two roles are exposed separately for the
        # standby power sensor (ADR-018, TASK-0005 Stage 2).
        self._pv_input_ids: list[str] = pv_input_ids(entry.options)
        self._bms_input_ids: list[str] = bms_input_ids(entry.options)
        self._input_ids: list[str] = all_input_ids(entry.options)
        self._output_ids: list[str] = output_ids(entry.options)
        # one accessor per BMS counter (ADR-023 decision 1); ``None`` when unset
        self._grid_import_id: str | None = grid_import_id(entry.options)
        self._discharge_id: str | None = discharge_id(entry.options)
        self._charge_id: str | None = charge_id(entry.options)
        self._grid_export_id: str | None = grid_export_id(entry.options)
        self._eps_id: str | None = eps_id(entry.options)
        # the additional sensors (ADR-028): a series each, in no formula
        self._additional_ids: list[str] = additional_ids(entry.options)
        # the household meter (ADR-029): a series each, in no formula; TASK-0049 reads them
        self._household_import_id: str | None = household_import_id(entry.options)
        self._household_export_id: str | None = household_export_id(entry.options)

        # Subscriber registry: entity_id → callback
        self._subscribers: dict[str, SubscriberCallback] = {}

        # "Recalculated from" tracking (ADR-012): the earliest slot touched
        # by the most recent recalculation, from either this coordinator's
        # own slot timer or a manual history rewrite (button.py, via
        # set_recalculated_from). At most one sensor (EffyRecalculatedFromSensor)
        # is expected to subscribe, but this uses the same list-of-callbacks
        # shape as _subscribers for consistency.
        self.recalculated_from: datetime | None = None
        self._recalculated_from_subscribers: list[RecalculatedFromCallback] = []

        # "Push unknown after recalculation" registry: derived entity_id →
        # callback. Keyed by the derived entity's OWN entity_id (e.g.
        # sensor.effy_pv_roof / _power / _smoothed) — unlike _subscribers
        # above, which is keyed by the *source* entity_id for the
        # (currently dormant) live distribution channel. See
        # subscribe_updates / notify_updated below.
        self._update_subscribers: dict[str, EntityUpdateCallback] = {}

        # Volatile (in-memory only, never persisted, lost on restart)
        # cache of the last known *valid* raw reading per energy-family
        # entity_id — (timestamp, raw_state_string), same shape as a
        # _fetch_raw_energy_states row (ADR-015). NOT the disabled live
        # path's LiveReading cache (module banner above) — this exists
        # purely to let history._compute_effective_slots skip
        # _fetch_last_valid_state_before's recorder query when it already
        # knows the answer from having processed a valid reading for this
        # entity in some earlier cycle this session. Read and written
        # exclusively by history.py's recalculation functions, passed
        # through by reference — this coordinator does not interpret its
        # contents itself, just owns and hands it out so it survives
        # across calls within the same HA session.
        self.last_valid_energy_readings: dict[str, tuple[datetime, str]] = {}

        # Everything the recalculations read from the recorder goes through this one
        # storage: a cache over the recorder (ADR-025). One per config entry, in memory,
        # never persisted; the history button clears it before it reads.
        def clock() -> datetime:
            # Looked up per call: tests replace ``_now`` on the instance.
            return self._now()

        self._storage: Any = create_storage(
            hass,
            clock=clock,
            warn=_LOGGER.warning,
            max_ids=self._pv_input_ids,
        )
        # The record of an exported history run, until the rebuilds are done and it is written.
        self._pending_export: ExportRecord | None = None
        self._rebuild_summary: dict[str, dict[str, Any]] = {}

        # End time (the ``now`` it ran with) of the last slot-timer cycle that
        # *completed* without raising — volatile, in memory only, so ``None``
        # again after every Home Assistant start (ADR-014 Amendment
        # 2026-10-06). Lets the next cycle also catch a counter jump that
        # arrived while no cycle was running (restart, suspended host, failed
        # cycles): history.recent_trigger_since turns it into the
        # ``trigger_since`` of async_recalculate_recent, with a one-off
        # RECENT_REWRITE_MAX_LOOKBACK catch-up when it is still ``None``.
        self._last_recent_run: datetime | None = None

        # Slot-aligned timer state. Drives the history-driven slot
        # computation (ADR-011). Self-reschedules after every firing.
        self._unsub_slot_timer: Callable[[], None] | None = None

        # Recorder-synchronized slot job (TASK-0006). The three parameters
        # are attributes so tests can shorten them.
        self._probe_interval: timedelta = PROBE_INTERVAL
        self._max_probes: int = MAX_PROBES
        self._watchdog: timedelta = WATCHDOG
        self._unsub_recorder_event: Callable[[], None] | None = None
        self._slot_job_task: asyncio.Task[None] | None = None
        self._slot_job_slot: datetime | None = None  # start of the slot it serves
        self._slot_job_probing: bool = False
        self._last_slot_job_at: datetime | None = None
        self._setup_at: datetime | None = None  # the watchdog's reference before any job

        # See _recorder_job_lock.
        self._lock_state: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None

        # Standby power machine (ADR-018). ``_standby_state`` stays ``None`` until
        # the standby sensor has restored (restore_standby): feeding earlier
        # would replay without the restored aggregates and count twice.
        self._standby_state: DrainState | None = None
        self._standby_subscribers: list[StandbyCallback] = []
        # Efficiency machine (ADR-023): ``None`` until an efficiency sensor restored.
        self._efficiency_state: RunState | None = None
        self._efficiency_subscribers: list[EfficiencyCallback] = []
        # Battery machine (ADR-023): ``None`` until a battery sensor restored.
        self._soc_id: str | None = soc_id(entry.options)
        self._min_soc_id: str | None = min_soc_id(entry.options)
        self._max_soc_id: str | None = max_soc_id(entry.options)
        self._battery_state: BatteryState | None = None
        self._battery_subscribers: list[BatteryCallback] = []
        # The last number each min/max SoC sensor had, by entity id (see ``_soc_limit``).
        self._last_soc_limits: dict[str, float] = {}
        # Whether the estimates that were missing have been looked for in the recorder.
        self._estimates_recovered = False
        # The noise levels of the PV inputs (ADR-030 decisions 2, 3, TASK-0054), kept in the
        # entry's data: restored here, so a restart resumes the daily refit at once. An input
        # that is no longer a PV input has no place in them.
        restored_noise = noise_learned_from_data(entry.data.get(CONF_NOISE_LEVELS))
        self._noise = NoiseLearned(
            levels={k: v for k, v in restored_noise.levels.items() if k in self._pv_input_ids},
            discovered=restored_noise.discovered,
            complete=restored_noise.complete,
        )
        # The past of the noise-deducted series (TASK-0056): pushed at the first job after a start
        # (a no-op when the stored series already covers the window) and again, forced, whenever
        # a refit has changed the levels; kept until a push has succeeded.
        self._noise_history_due = True
        self._noise_history_force = False
        # The loss fit (ADR-030 decision 5, TASK-0061): its sums are too large for the entry's
        # data, so they have a store of their own. Loaded at the first job (under the lock),
        # saved after every change; ``None`` until then.
        self._loss_state: LossState | None = None
        # The stage 1 fit of the loss fit (the pinned loss factors), kept with the state: the
        # charge and discharge efficiency read it with the switch on (ADR-030 Amendment
        # 2026-12-21). A restored state of the joint fit before the two stages cannot be split:
        # the first job replays the history window instead (``_loss_replay_due``).
        self._loss_pinned: LossFit | None = None
        self._loss_replay_due = False
        # The W per unit of each PV input (1000 for a kW sensor), read once for the loss fit
        # sensor's noise offsets.
        self._pv_scales: dict[str, float] | None = None
        # What the loss fit diagnostic sensor shows (TASK-0062): computed at the first job after
        # a start and then only as ADR-030 decision 3 schedules the levels (a refit of the noise
        # levels, a history recalculation); ``_loss_publish_due`` is set by a refit.
        self._loss_published: LossPublished | None = None
        self._loss_publish_due = False
        # advice only, nothing is applied (see _OffsetScoring)
        self._offsets = _OffsetScoring()
        self._loss_subscribers: list[LossCallback] = []
        self._loss_store: Store[dict[str, Any]] = Store(
            hass, _LOSS_STORE_VERSION, f"{DOMAIN}.loss_fit.{entry.entry_id}"
        )
        # The PV delta integrals (ADR-027 decisions 3 to 5, TASK-0045d): the live states the
        # sensors show, the booking of every run's deltas and the reset at local midnight.
        self._delta_integrals = DeltaIntegrals()
        self._delta_subscribers: dict[str, DeltaIntegralCallback] = {}
        self._unsub_midnight: Callable[[], None] | None = None
        self._midnight_due: datetime | None = None
        # Descriptors of the Effy sensors that exist (ADR-021): each sensor registers
        # itself when added and unregisters when removed; the recalculated-from
        # sensor reads them when the closing step writes its state.
        self._published: dict[str, dict[str, Any]] = {}

    @property
    def pv_input_ids(self) -> list[str]:
        """Source entity IDs of the PV inputs (ADR-019)."""
        return list(self._pv_input_ids)

    @property
    def bms_input_ids(self) -> list[str]:
        """Source entity IDs of the BMS inputs (ADR-019); the drain sources of ADR-018."""
        return list(self._bms_input_ids)

    @property
    def grid_import_id(self) -> str | None:
        """The grid import counter's entity ID, or ``None`` (ADR-023)."""
        return self._grid_import_id

    @property
    def discharge_id(self) -> str | None:
        """The discharge counter's entity ID, or ``None`` (ADR-023)."""
        return self._discharge_id

    @property
    def charge_id(self) -> str | None:
        """The charge counter's entity ID, or ``None`` (ADR-023)."""
        return self._charge_id

    @property
    def grid_export_id(self) -> str | None:
        """The grid export counter's entity ID, or ``None`` (ADR-023)."""
        return self._grid_export_id

    @property
    def eps_id(self) -> str | None:
        """The EPS/UPS sensor (ADR-026), or ``None``; the catalog describes its series by it."""
        return self._eps_id

    @property
    def additional_ids(self) -> list[str]:
        """The additional sensors (ADR-028), a copy; the catalog describes their series by it."""
        return list(self._additional_ids)

    @property
    def household_import_id(self) -> str | None:
        """The household import sensor (ADR-029), or ``None``."""
        return self._household_import_id

    @property
    def household_export_id(self) -> str | None:
        """The household export sensor (ADR-029), or ``None``; never set without an import."""
        return self._household_export_id

    @property
    def household_ids(self) -> list[str]:
        """The household sensors, import first (ADR-029), a copy; the entities are built from it."""
        return [i for i in (self._household_import_id, self._household_export_id) if i]

    @property
    def efficiency_enabled(self) -> bool:
        """The efficiency machine runs with a complete pair: grid import and charge,
        or discharge and grid export (ADR-023 decision 1)."""
        return bool(self._grid_import_id and self._charge_id) or bool(
            self._discharge_id and self._grid_export_id
        )

    @property
    def efficiency_state(self) -> RunState | None:
        """The efficiency machine's state, ``None`` before a sensor restored (ADR-023)."""
        return self._efficiency_state

    def restore_efficiency(self, data: Mapping[str, Any] | None) -> RunState:
        """Start the efficiency machine from the data a sensor restored (ADR-023 decision 9).

        Every efficiency sensor stores the whole machine dump, so with two sensors the
        coordinator gets it twice: the dump that has processed the later slot wins, and
        unusable or missing data starts from nothing, which is correct (nothing was
        counted yet; the first feed catches up at most 3 days). Returns the state it
        starts from; from now on slot jobs feed it.
        """
        restored = run_state_from_restore(data) if data else None
        current = self._efficiency_state
        if restored is not None and (
            current is None
            or current.last_slot is None
            or (restored.last_slot is not None and restored.last_slot > current.last_slot)
        ):
            self._efficiency_state = restored
        elif current is None:
            self._efficiency_state = RunState()
        assert self._efficiency_state is not None
        return self._efficiency_state

    def subscribe_efficiency(self, cb: EfficiencyCallback) -> Callable[[], None]:
        """Register an efficiency sensor's callback; it gets the state after every slot job."""
        self._efficiency_subscribers.append(cb)

        def _unsubscribe() -> None:
            if cb in self._efficiency_subscribers:
                self._efficiency_subscribers.remove(cb)

        return _unsubscribe

    @property
    def battery_enabled(self) -> bool:
        """The battery machine runs with the charge and discharge counters and the SoC sensor
        (ADR-023 decision 2); no complete pair is needed."""
        return bool(self._charge_id and self._discharge_id and self._soc_id)

    @property
    def battery_state(self) -> BatteryState | None:
        """The battery machine's state, ``None`` before a sensor restored (ADR-023)."""
        return self._battery_state

    def _soc_limit(self, entity_id: str | None) -> float | None:
        """The number of a min/max SoC sensor; ``None`` when unset or never seen as a number.

        The BMS's connection drops about three times a day and takes the limit entities with
        it (and they are missing at startup). A limit that is not a number holds its last
        number: reading it as no limit would add the bands outside the BMS's range for the
        duration and make the efficiency spike (ADR-023 decision 6)."""
        if entity_id is None:
            return None
        state = self._hass.states.get(entity_id)
        if state is not None:
            try:
                value = float(state.state)
            except ValueError:
                value = math.nan
            if math.isfinite(value):
                self._last_soc_limits[entity_id] = value
                return value
        return self._last_soc_limits.get(entity_id)

    def soc_limits_restore_data(self) -> dict[str, Any]:
        """The last numbers of the limit sensors, for a battery sensor to store with its machine
        so that a restart does not start without them."""
        return {"soc_limits": dict(self._last_soc_limits)}

    def battery_efficiency(self, state: BatteryState | None) -> float | None:
        """The global battery efficiency (a fraction) of ``state``: the combination of the SoC
        bands inside the BMS's current minimum and maximum (a limit that has no number is no
        limit)."""
        if state is None:
            return None
        return band_efficiency(
            state.bands, self._soc_limit(self._min_soc_id), self._soc_limit(self._max_soc_id)
        )

    def battery_capacity(self, state: BatteryState | None) -> CapacityResult | None:
        """The calculated battery capacity of ``state``: the mean of the rated capacities of the
        SoC bands inside the BMS's current minimum and maximum (a limit that has no number is
        no limit), weighted by their counted kWh moved; ``None`` while no band there has one
        (ADR-023 decision 15)."""
        if state is None:
            return None
        return capacity_result(
            state.capacity, self._soc_limit(self._min_soc_id), self._soc_limit(self._max_soc_id)
        )

    def _learned_resolution(self) -> Mapping[str, float]:
        """The resolution of the counters that the efficiency machine has learned (kWh), which
        the battery machine's crossings need for their purity rule."""
        state = self._efficiency_state
        return state.resolution if state is not None else {}

    def subscribe_soc_limits(self, cb: Callable[[], None]) -> Callable[[], None]:
        """Call ``cb`` when the min or max SoC sensor changes; a no-op without either."""
        entity_ids = [i for i in (self._min_soc_id, self._max_soc_id) if i]
        if not entity_ids:
            return lambda: None

        # Without @callback, Home Assistant runs the listener in an executor thread, where
        # the sensors' async_write_ha_state is not allowed.
        @callback  # type: ignore[untyped-decorator]
        def _on_change(_event: Any) -> None:
            cb()

        unsubscribe: Callable[[], None] = async_track_state_change_event(
            self._hass, entity_ids, _on_change
        )
        return unsubscribe

    def restore_battery(self, data: Mapping[str, Any] | None) -> BatteryState:
        """Start the battery machine from the data a sensor restored (ADR-023 decision 9).

        Every battery sensor stores the whole machine dump, so with two sensors the
        coordinator gets it twice: the dump that has processed the later slot wins. Unusable
        or missing data starts from nothing: the first feed then replays at most 3 days.
        Returns the state it starts from; from now on slot jobs feed it.
        """
        restored = battery_state_from_restore(data) if data else None
        self._restore_soc_limits(data)
        current = self._battery_state
        if restored is not None and (
            current is None
            or current.last_slot is None
            or (restored.last_slot is not None and restored.last_slot > current.last_slot)
        ):
            self._battery_state = restored
        elif current is None:
            self._battery_state = BatteryState()
        assert self._battery_state is not None
        return self._battery_state

    def _restore_soc_limits(self, data: Mapping[str, Any] | None) -> None:
        """Take the limits a sensor stored for the configured limit sensors, unless a number
        has been seen since the start."""
        stored = data.get("soc_limits") if data else None
        if not isinstance(stored, Mapping):
            return
        for entity_id in (self._min_soc_id, self._max_soc_id):
            value = stored.get(entity_id) if entity_id else None
            if (
                entity_id
                and entity_id not in self._last_soc_limits
                and isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(value)
            ):
                self._last_soc_limits[entity_id] = float(value)

    def subscribe_battery(self, cb: BatteryCallback) -> Callable[[], None]:
        """Register a battery sensor's callback; it gets the state after every slot job."""
        self._battery_subscribers.append(cb)

        def _unsubscribe() -> None:
            if cb in self._battery_subscribers:
                self._battery_subscribers.remove(cb)

        return _unsubscribe

    @property
    def standby_enabled(self) -> bool:
        """The standby power sensor exists only with at least one BMS input (ADR-018 D4)."""
        return bool(self._bms_input_ids)

    @property
    def standby_state(self) -> DrainState | None:
        """The standby machine's state, ``None`` before the sensor restored (ADR-018)."""
        return self._standby_state

    def restore_standby(self, data: Mapping[str, Any] | None) -> DrainState:
        """Start the standby machine from the data the sensor restored (ADR-018 §5).

        ``data`` is what ``calculation.drain_restore_data`` produced before the
        restart, or ``None`` when nothing was restored. Without usable data the
        machine starts empty and its first feed replays the last 24 hours. Returns
        the state it starts from; from now on slot jobs feed it.
        """
        restored = drain_state_from_restore(data) if data else None
        self._standby_state = restored if restored is not None else DrainState()
        return self._standby_state

    def subscribe_standby(self, cb: StandbyCallback) -> Callable[[], None]:
        """Register the standby sensor's callback; it gets the state after every slot job."""
        self._standby_subscribers.append(cb)

        def _unsubscribe() -> None:
            if cb in self._standby_subscribers:
                self._standby_subscribers.remove(cb)

        return _unsubscribe

    # ------------------------------------------------------------------
    # PV delta integrals (ADR-027, TASK-0045d)
    # ------------------------------------------------------------------

    @property
    def pv_delta_enabled(self) -> bool:
        """The PV delta integrals exist only with at least one PV input (ADR-027 decision 3)."""
        return bool(self._pv_input_ids)

    @property
    def delta_integrals_enabled(self) -> bool:
        """Any delta integral exists: with a PV input, or with a household import (ADR-029).

        The reset of the *today* integrals at local midnight is scheduled while it holds.
        """
        return self.pv_delta_enabled or self._household_import_id is not None

    def restore_delta_integral(
        self,
        entity_id: str,
        kind: Kind,
        source: str | None,
        unit: str,
        value: float | None,
        last_reset: datetime | None,
        series: str | None = None,
    ) -> DeltaIntegral:
        """Register a delta integral sensor with what it restored (ADR-027 decision 5).

        ``value`` is ``None`` when nothing was restored (the sensor is then unavailable until
        its base arrives). A *today* integral whose ``last_reset`` is of an earlier local day
        starts at 0 with today's midnight. ``series`` names the series of a household
        consumption integral (its statistic ID; ``source`` is then ``None``). Returns the live
        integral the sensor shows.
        """
        return self._delta_integrals.restore(
            entity_id=entity_id,
            kind=kind,
            source=source,
            unit=unit,
            value=value,
            last_reset=last_reset,
            now=self._now(),
            tz=_local_tz(self._hass),
            series=series,
        )

    def subscribe_delta_integral(
        self, entity_id: str, cb: DeltaIntegralCallback
    ) -> Callable[[], None]:
        """Register a sensor's callback; it gets the integral after every change of it."""
        self._delta_subscribers[entity_id] = cb

        def _unsubscribe() -> None:
            if self._delta_subscribers.get(entity_id) is cb:
                del self._delta_subscribers[entity_id]

        return _unsubscribe

    def hand_over_delta_bases(
        self, bases: Mapping[str, Base], units: Mapping[str, str] | None = None
    ) -> None:
        """Give the sensors the base the derivation wrote (ADR-027 decision 5).

        ``bases`` is what ``history.async_derive_pv_delta_integrals`` returned, keyed by
        statistic ID. Each sensor then shows exactly its base and is available; from then on
        its input's deltas are booked. ``units`` optionally names the unit of each derived
        series. Nothing in the integration calls this yet (TASK-0045e).
        """
        self._notify_delta_integrals(
            self._delta_integrals.hand_over(bases, self._now(), _local_tz(self._hass), units=units)
        )

    async def async_run_formula_recalculation(self, signature: Mapping[str, Any]) -> bool:
        """The full history recalculation after a change of the formula (ADR-027 decision 6).

        Run in the background by ``async_setup_entry`` when the formula signature differs from the
        one stored in the entry data, under the recorder lock that the slot jobs and the button
        share. The steps (``_async_formula_steps``): the base of every integral that already has
        statistics, the full recalculation (the button's), the derivation of every integral that
        has none, and, when the PV inputs changed, the combined integrals derived again, and,
        when an input of the household consumption changed, its integrals derived again. The
        signature is stored in the entry's data last, and only if every step succeeded: a failing
        step logs a warning and stores nothing, the sensors stay unavailable, the slot jobs keep
        working and the next setup tries again. Returns whether it succeeded; a cancellation
        (the entry is unloaded) propagates.
        """
        step: list[str] = ["start"]
        try:
            async with self._recorder_job_lock():
                await self._async_formula_steps(step)
            step[0] = "store the signature"
            self._hass.config_entries.async_update_entry(
                self._entry,
                data={**self._entry.data, CONF_FORMULA_SIGNATURE: copy.deepcopy(dict(signature))},
            )
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - whatever fails, the next setup retries
            _LOGGER.warning(
                "Effy: the full recalculation after a change of the formula failed at '%s' "
                "(%s: %s); the delta integrals stay unavailable until the next setup, which "
                "tries again",
                step[0],
                type(err).__name__,
                err,
            )
            _LOGGER.debug("Effy: the failed formula recalculation", exc_info=True)
            return False
        _LOGGER.info("Effy: the full recalculation after a change of the formula is done")
        return True

    async def _async_formula_steps(self, step: list[str]) -> None:
        """The steps of ``async_run_formula_recalculation``; the caller holds the recorder lock.

        ``step`` names the step under way, for the warning of a failure.
        """
        options = self._entry.options
        pv_inputs = list(self._pv_input_ids)
        combined_ids = (PV_DELTA_TODAY_ENTITY_ID, PV_DELTA_TOTAL_ENTITY_ID)
        consumption_ids = (
            HOUSEHOLD_CONSUMPTION_TODAY_ENTITY_ID,
            HOUSEHOLD_CONSUMPTION_TOTAL_ENTITY_ID,
        )

        # An input that was removed and added again still has statistics: nothing is derived,
        # its base is its last stored row, handed over *before* the recalculation so that the
        # gap is booked as deltas. A sensor that restored a state keeps it. Which inputs have no
        # base is decided by whether they have statistics, not by the signature.
        step[0] = "read the bases"
        existing, existing_units = await async_read_delta_bases(
            self._hass, options, now=self._now(), storage=self._storage
        )
        previous = signature_pv_inputs(self._entry.data.get(CONF_FORMULA_SIGNATURE))
        # Q27 = A: a changed set of PV inputs (or none known) with combined statistics that
        # exist: they are derived again from the per-input statistics, while their sensors are
        # unavailable, after the derivation of the new inputs.
        rewrite_combined = any(statistic_id in existing for statistic_id in combined_ids) and (
            previous is None or set(previous) != set(pv_inputs)
        )
        # The same for the household consumption (ADR-029 decision 5): a changed household
        # import or export, grid import or export counter or EPS sensor (or none known) with
        # consumption statistics that exist: both are derived again from the rows the full
        # recalculation writes, while their sensors are unavailable.
        previous_consumption = signature_consumption_inputs(
            self._entry.data.get(CONF_FORMULA_SIGNATURE)
        )
        rewrite_consumption = any(
            statistic_id in existing for statistic_id in consumption_ids
        ) and (previous_consumption is None or previous_consumption != consumption_inputs(options))
        rewritten = {
            *(combined_ids if rewrite_combined else ()),
            *(consumption_ids if rewrite_consumption else ()),
        }
        if rewritten:
            self._notify_delta_integrals(self._delta_integrals.invalidate(sorted(rewritten)))
        waiting = {
            statistic_id: base
            for statistic_id, base in existing.items()
            if statistic_id not in rewritten
            and (integral := self._delta_integrals.get(statistic_id)) is not None
            and not integral.available
        }
        if waiting:
            self.hand_over_delta_bases(
                waiting, {statistic_id: existing_units[statistic_id] for statistic_id in waiting}
            )

        step[0] = "recalculate the history"
        await self._async_recalculate_history_locked()

        step[0] = "derive the integrals"
        bases = dict(
            await async_derive_pv_delta_integrals(
                self._hass, options, now=self._now(), storage=self._storage
            )
        )
        if rewrite_combined:
            step[0] = "derive the combined integrals again"
            combined, _combined_units = await async_rederive_pv_combined(
                self._hass, options, now=self._now(), storage=self._storage
            )
            bases.update(combined)
        step[0] = "derive the household integrals"
        bases.update(
            await async_derive_household_integrals(
                self._hass,
                options,
                rewrite=rewrite_consumption,
                now=self._now(),
                storage=self._storage,
            )
        )
        if bases:
            step[0] = "hand over the bases"
            units = await self._storage.statistics_units(list(bases))
            self.hand_over_delta_bases(bases, units)

    def _delta_skip(self) -> frozenset[str]:
        """The PV inputs and the consumption series without a base: a run neither computes nor
        books their deltas (the series is keyed by its statistic ID)."""
        sources = list(self._pv_input_ids)
        if self._household_import_id is not None:
            sources.append(HOUSEHOLD_CONSUMPTION_ENTITY_ID)
        return self._delta_integrals.skip_sources(sources)

    def _book_deltas(self, deltas: Mapping[str, tuple[float, str]] | None) -> None:
        """Book the deltas of a run whose write has succeeded (ADR-027 decision 2)."""
        self._notify_delta_integrals(self._delta_integrals.book(deltas))

    def _notify_delta_integrals(self, changed: Iterable[DeltaIntegral]) -> None:
        for integral in changed:
            cb = self._delta_subscribers.get(integral.entity_id)
            if cb is not None:
                cb(integral)

    def _schedule_midnight(self) -> None:
        """Schedule the reset of the *today* integrals for the next local midnight."""
        due = next_local_midnight(self._now(), _local_tz(self._hass))
        self._midnight_due = due
        self._unsub_midnight = async_track_point_in_utc_time(
            self._hass, self._on_midnight, due.astimezone(timezone.utc)
        )

    @callback  # type: ignore[untyped-decorator]
    def _on_midnight(self, _now: Any) -> None:
        """Local midnight: both *today* kinds go to 0 with the midnight as ``last_reset``.

        The midnight is the one the timer was set for, not the time the callback runs at.
        The *total* is never reset. Always schedules the next midnight.
        """
        due = self._midnight_due or next_local_midnight(self._now(), _local_tz(self._hass))
        self._notify_delta_integrals(self._delta_integrals.reset_today(due))
        self._schedule_midnight()

    # ------------------------------------------------------------------
    # Setup / teardown
    # ------------------------------------------------------------------

    @callback  # type: ignore[untyped-decorator]
    def async_setup(self) -> None:
        """Subscribe to the recorder's statistics event and start the watchdog timer.

        Live-path disabled: no state-change listeners are registered and no
        LiveReading cache is seeded — see module banner and
        disabled/coordinator_live.py.
        """
        self._setup_at = self._now()
        self._unsub_recorder_event = self._hass.bus.async_listen(
            EVENT_RECORDER_5MIN_STATISTICS_GENERATED, self._on_recorder_statistics
        )
        self._schedule_next_slot_timer()
        if self.delta_integrals_enabled:
            self._schedule_midnight()

    @callback  # type: ignore[untyped-decorator]
    def async_shutdown(self) -> None:
        """Remove the event listener, cancel the watchdog timer and any in-flight slot job."""
        if self._unsub_recorder_event is not None:
            self._unsub_recorder_event()
            self._unsub_recorder_event = None
        if self._unsub_slot_timer is not None:
            self._unsub_slot_timer()
            self._unsub_slot_timer = None
        if self._unsub_midnight is not None:
            self._unsub_midnight()
            self._unsub_midnight = None
        task = self._slot_job_task
        if task is not None and not task.done():
            task.cancel()
        self._slot_job_task = None

    # ------------------------------------------------------------------
    # Subscriber management
    # ------------------------------------------------------------------

    def subscribe(self, entity_id: str, cb: SubscriberCallback) -> Callable[[], None]:
        """Register a child sensor callback.

        Returns an unsubscribe callable (call it from async_will_remove_from_hass).
        Kept working while the live path is disabled so EffySensor doesn't
        need changes: it just won't receive any pushes yet (see
        _on_slot_timer).
        """
        self._subscribers[entity_id] = cb

        def _unsubscribe() -> None:
            self._subscribers.pop(entity_id, None)

        return _unsubscribe

    def register_published(self, descriptor: Mapping[str, Any]) -> Callable[[], None]:
        """Register an Effy sensor's descriptor (ADR-021); returns its unregister callable.

        Keyed by ``entity_id``. The returned callable removes the entry only if it is
        still the one registered here, so an entity that was removed and added again
        under the same ID is not unregistered by the stale callable of its predecessor.
        """
        stored = dict(descriptor)
        entity_id = str(stored["entity_id"])
        self._published[entity_id] = stored

        def _unregister() -> None:
            if self._published.get(entity_id) is stored:
                del self._published[entity_id]

        return _unregister

    def published_descriptors(self) -> list[dict[str, Any]]:
        """Copies of the descriptors of every Effy sensor that exists right now."""
        return [dict(d) for d in self._published.values()]

    def subscribe_recalculated_from(self, cb: RecalculatedFromCallback) -> Callable[[], None]:
        """Register EffyRecalculatedFromSensor's callback (ADR-012).

        Returns an unsubscribe callable. Unlike subscribe(), this isn't
        keyed by entity_id — there is exactly one "recalculated from"
        sensor per config entry.
        """
        self._recalculated_from_subscribers.append(cb)

        def _unsubscribe() -> None:
            if cb in self._recalculated_from_subscribers:
                self._recalculated_from_subscribers.remove(cb)

        return _unsubscribe

    def set_recalculated_from(self, ts: datetime) -> None:
        """Report the earliest slot touched by a recalculation (ADR-012).

        Called by this coordinator's own slot timer (_on_slot_timer) and,
        externally, by button.py after a manual history rewrite — both
        recalculation entry points funnel through this single method so
        EffyRecalculatedFromSensor doesn't need to know which one fired.
        Always overwrites (not a running minimum): the sensor reflects
        what the *most recent* recalculation touched, not the oldest ever
        seen.
        """
        self.recalculated_from = ts
        for cb in list(self._recalculated_from_subscribers):
            cb(ts)

    def subscribe_updates(self, entity_id: str, cb: EntityUpdateCallback) -> Callable[[], None]:
        """Register a derived entity's "push latest value after recalculation" callback.

        Keyed by the derived entity's own entity_id (e.g.
        sensor.effy_pv_roof, sensor.effy_pv_roof_power,
        sensor.effy_pv_roof_smoothed) — not the source sensor. Used by
        EffySensor / EffyDerivedPowerSensor / EffySmoothedSensor so they
        know when a recalculation has written new statistics for them and
        what to push as their new live state; see notify_updated() below
        for the ``(value, unit)`` shape and ADR-016 for why a real value
        is pushed here rather than "unknown".

        Returns an unsubscribe callable (call it from async_will_remove_from_hass).
        """
        self._update_subscribers[entity_id] = cb

        def _unsubscribe() -> None:
            self._update_subscribers.pop(entity_id, None)

        return _unsubscribe

    def notify_updated(
        self,
        entity_ids: Iterable[str],
        last_values: dict[str, tuple[float, str]] | None = None,
    ) -> None:
        """Push each subscribed entity's latest recalculated value as its live state.

        Called after a recalculation (this coordinator's own slot timer,
        or a manual history rewrite via button.py) has written new
        statistics — entity_ids is exactly the set of effy_* entity_ids
        that got new data *this run*
        (history.async_recalculate_recent / async_recalculate_history's
        third return value), not every configured sensor, so an entity
        untouched this cycle is left alone.

        ``last_values`` (the fourth return value of those same history.py
        functions) maps a touched entity_id to the ``(value, unit)`` of
        the *last* (most recent) slot written for it this run
        (ADR-016). For every entity_id in entity_ids, the corresponding
        subscriber callback is called with that ``(value, unit)`` pair —
        or ``(None, None)`` if entity_ids contains an id ``last_values``
        doesn't (shouldn't normally happen, since both come from the same
        recalculation call, but kept defensive rather than a KeyError).

        This is a genuine, immediately-visible live state update, not a
        backdated one: it's timestamped "now" like any ordinary state
        change, landing in whatever 5-minute slot is currently open — the
        *statistics* write above is what actually corrects the
        already-closed slot the value truly belongs to (ADR-011 still
        applies there: no public API backdates a live state into a closed
        slot). ADR-016 covers why this "right value, provisionally wrong
        slot" tradeoff is preferable to showing "unknown" until the next
        cycle corrects it. It also, as before, guarantees a state_changed
        event fires for the benefit of dashboard cards that only refresh
        on that event (e.g. history/statistics graph cards).

        Silently ignores any entity_id with no current subscriber (e.g. a
        sensor.effy_*_power entity that hasn't finished async_added_to_hass
        yet, or was never created because its source isn't energy-family) —
        this is a best-effort UI nicety, not a correctness-critical path.
        """
        last_values = last_values or {}
        for entity_id in entity_ids:
            cb = self._update_subscribers.get(entity_id)
            if cb is not None:
                value, unit = last_values.get(entity_id, (None, None))
                cb(value, unit)

    # ------------------------------------------------------------------
    # Slot-aligned timer — computes the just-finished slot via the
    # history-path logic (ADR-011)
    # ------------------------------------------------------------------

    def _now(self) -> datetime:
        """The current time (a method so tests can control it)."""
        return datetime.now(tz=timezone.utc)

    @callback  # type: ignore[untyped-decorator]
    def _on_recorder_statistics(self, _event: Any) -> None:
        """The recorder compiled (and is about to commit) a 5-minute slot.

        Only schedules the slot job: no recorder access, nothing blocking —
        this runs inside the recorder's compile and must stay a plain
        ``@callback`` (TASK-0006).
        """
        self._start_slot_job(self._now())

    @callback  # type: ignore[untyped-decorator]
    def _on_slot_timer(self, now: Any) -> None:
        """Watchdog: the wall-clock timer fired SLOT_TIMER_LAG_SECONDS after a boundary.

        Starts a slot job only if none was started for ``self._watchdog`` — and
        before the first job, only once that long has passed since setup
        (TASK-0007a): the first job after a restart is held until the first
        recorder event, because HA's catch-up compile of the slots missed
        during downtime may not have reached a slot yet, and a row Effy
        inserted first would make the recorder's insert fail. A silently
        missing event still cannot stop the recalculation. In normal operation
        the recorder event keeps arriving and this never starts one. Always
        reschedules itself, whatever the outcome.
        """
        if not isinstance(now, datetime):
            now = self._now()
        reference = self._last_slot_job_at or self._setup_at
        if reference is None or now - reference >= self._watchdog:
            # No event proves the recorder compiled anything: work as of 30 s earlier,
            # so every slot the job writes was compiled before its writes are queued
            # (TASK-0035, ADR-020 Amendment).
            self._start_slot_job(now, lag=RECORDER_SETTLE)
        self._schedule_next_slot_timer()

    @staticmethod
    def _last_completed_slot(now: datetime) -> datetime:
        """Start of the last completed slot as of ``now`` (never the current one)."""
        slot_seconds = SLOT_MINUTES * 60
        epoch = now.timestamp()
        return datetime.fromtimestamp(
            epoch - (epoch % slot_seconds) - slot_seconds, tz=timezone.utc
        )

    def _start_slot_job(self, now: datetime, lag: timedelta = timedelta(0)) -> None:
        """Start one slot job for the last completed slot as of ``now`` minus ``lag``.

        ``lag`` is zero for a job the recorder's event started (the event comes from
        inside the compile of that slot) and ``RECORDER_SETTLE`` for the watchdog's.

        Unless one was already started for that slot (a duplicate event, or
        the watchdog right after an event). A job still *probing* for an
        older slot is cancelled first and never runs its body; one that has
        already started its body is left to finish (a newer job queues
        behind it on the lock).
        """
        as_of = now - lag
        slot = self._last_completed_slot(as_of)
        if slot == self._slot_job_slot:
            return
        previous = self._slot_job_task
        if previous is not None and not previous.done() and self._slot_job_probing:
            previous.cancel()
        # All state before ``async_create_task``: the task may start eagerly.
        self._slot_job_slot = slot
        self._slot_job_probing = True
        self._last_slot_job_at = now
        self._slot_job_task = self._hass.async_create_task(self._async_slot_job(as_of, slot, lag))

    async def _async_slot_job(
        self, now: datetime, slot: datetime, lag: timedelta = timedelta(0)
    ) -> None:
        """One slot job: probe until the last completed slot is readable, then run the body once.

        Retries after ``self._probe_interval`` with an ``await`` on the loop,
        at most ``self._max_probes`` times. A sensor that never delivers
        does not block the job: after the bounded retries the body runs
        anyway (a failing probe likewise, ADR-000 §8).
        """
        try:
            try:
                ready = await async_probe_last_slot_ready(
                    self._hass, self._entry.options, now, storage=self._storage
                )
                retries = 0
                while not ready and retries < self._max_probes:
                    await asyncio.sleep(self._probe_interval.total_seconds())
                    retries += 1
                    ready = await async_probe_last_slot_ready(
                        self._hass, self._entry.options, now, storage=self._storage
                    )
            except asyncio.CancelledError:
                if self._slot_job_slot != slot:
                    return  # superseded by a newer slot's job: end quietly
                raise  # shutdown: a real cancellation
            except Exception:
                _LOGGER.exception("Effy: slot probe failed — running the slot job without waiting")
            self._slot_job_probing = False
            await self._async_recalculate_recent_and_report(slot, lag)
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Effy: slot job failed (slot %s)", slot)

    def _recorder_job_lock(self) -> asyncio.Lock:
        """The one lock of the recent and the history recalculation.

        Created for the running loop: an ``asyncio.Lock`` binds to the loop
        it first has to wait on, and only tests reuse a coordinator across
        loops.
        """
        loop = asyncio.get_running_loop()
        state = self._lock_state
        if state is None or state[0] is not loop:
            state = (loop, asyncio.Lock())
            self._lock_state = state
        return state[1]

    async def _async_recalculate_recent_and_report(
        self, slot: datetime | None = None, lag: timedelta = timedelta(0)
    ) -> None:
        """Run async_recalculate_recent and forward its results (ADR-012,
        gap-interpolation feature, and the "push unknown" UX fix).

        The body of a slot job. Holds the recalculation lock for the whole
        run — ``now`` is taken only once the lock is held, so a job that
        waited behind a history recalculation reads current data.

        ``slot`` is the last completed slot the job serves. When it is the last
        slot of its hour, the hour's long-term row is rewritten afterwards,
        still under the lock (TASK-0007a, ADR-011 Amendment 2026-10-16): the
        recorder rolls the hour up before Effy can update that last slot.
        """
        async with self._recorder_job_lock():
            now = self._now() - lag
            if slot is not None and not lag:
                # An event job proved ``slot`` compiled and nothing after it. If it waited
                # for the lock for minutes, a later slot may be completed but not yet
                # compiled: it is left to that slot's own job (TASK-0035).
                now = min(now, slot + 2 * timedelta(minutes=SLOT_MINUTES) - timedelta(seconds=1))
            # The fifth value, the PV deltas of this run (ADR-027 decision 2), is booked as
            # soon as the write has succeeded (it raises otherwise); an input without a base
            # is left out of the run (``delta_skip``).
            _written, earliest, touched, last_values, deltas = await async_recalculate_recent(
                self._hass,
                self._entry.options,
                now,
                energy_reading_cache=self.last_valid_energy_readings,
                trigger_since=recent_trigger_since(self._last_recent_run, now),
                storage=self._storage,
                delta_skip=self._delta_skip(),
                noise=self._noise.levels,
            )
            self._book_deltas(deltas)
            # Only reached when the cycle completed (an exception above leaves
            # the marker alone, so the next cycle's trigger window covers this
            # one too). max(): cycles may overlap and finish out of order.
            if self._last_recent_run is None or now > self._last_recent_run:
                self._last_recent_run = now
            if touched:
                self.notify_updated(touched, last_values)
            if slot is not None and (slot + timedelta(minutes=SLOT_MINUTES)).minute == 0:
                await self._async_rewrite_hour(slot, last_values)
            await self._async_recover_estimates(now)
            await self._async_update_standby(now)
            await self._async_update_efficiency(now)
            await self._async_update_battery(now)
            await self._async_update_noise_levels(now)
            await self._async_update_loss(now)
            await self._async_update_offset_scores(now)
            await self._async_update_noise_deducted_history(now)
            await self._async_update_noise_deducted(now, slot)
            # The closing step (ADR-012 Amendment 2026-10-18, ADR-021): the update of
            # the recalculated-from sensor tells a listener that the statistics and
            # the states of this recalculation are final, so it comes last. The hour
            # rewrite, the standby update and the efficiency update log their own failures
            # and cannot skip it.
            if earliest is not None:
                self.set_recalculated_from(earliest)
        # the offset percentile search needs no recorder: it runs with the lock released
        await self._async_score_offset_candidates()

    async def _async_recover_estimates(self, now: datetime) -> None:
        """Seed the estimates that are missing with the sensors' last recorded values.

        An estimate that a restore did not bring back (its state was lost to an empty
        rebuild, ADR-018 and ADR-023 decision 9) is still in the recorder, because
        the sensors are recorded. Looked for once per start and after a history rebuild, with
        the recalculation lock held; a recorder that has nothing leaves the sensors as they
        are, and a failure is logged and tried again at the next job.
        """
        if self._estimates_recovered:
            return
        standby, efficiency = self._standby_state, self._efficiency_state
        missing = (standby is not None and standby.estimate is None) or (
            efficiency is not None
            and (efficiency.charge.value is None or efficiency.discharge.value is None)
        )
        if not missing:
            self._estimates_recovered = True
            return
        try:
            means = await async_read_last_recorded_means(self._hass, now, storage=self._storage)
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Effy: reading the last recorded estimates failed")
            return
        self._estimates_recovered = True
        if standby is not None:
            seeded_standby = drain_seed_estimate(standby, means.get("standby"))
            if seeded_standby is not standby:
                self._standby_state = seeded_standby
                for standby_cb in list(self._standby_subscribers):
                    standby_cb(seeded_standby)
        if efficiency is not None:
            seeded_run = run_seed_estimates(
                efficiency, means.get("charging"), means.get("discharging")
            )
            if seeded_run is not efficiency:
                self._efficiency_state = seeded_run
                for efficiency_cb in list(self._efficiency_subscribers):
                    efficiency_cb(seeded_run)

    async def _async_update_standby(self, now: datetime) -> None:
        """Feed the standby machine and tell its sensor (ADR-018).

        Called with the recalculation lock held, after the recent recalculation
        wrote the statistics the machine reads. Does nothing without a BMS input or
        before the sensor restored. A failure is logged and never fails the slot
        job (ADR-000 §8): the state is left as it was, so the next job feeds the
        same slots again.
        """
        state = self._standby_state
        if state is None or not self._bms_input_ids:
            return
        try:
            new_state = await async_update_standby(
                self._hass,
                self._entry.options,
                state,
                now,
                storage=self._storage,
                noise=self._noise.levels,
            )
            new_state = await async_fill_bursts(
                self._hass,
                self._entry.options,
                new_state,
                now,
                storage=self._storage,
                noise=self._noise.levels,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Effy: updating the standby power estimate failed")
            return
        self._standby_state = new_state
        for cb in list(self._standby_subscribers):
            cb(new_state)

    async def _async_burst_slots(self, now: datetime) -> frozenset[datetime] | None:
        """The heating-burst slots the standby machine keeps, its list filled first where it does
        not cover the history window (``async_fill_bursts``). ``None`` without a machine:
        the reader replays it then."""
        if self._standby_state is None or not self._bms_input_ids:
            return None
        self._standby_state = await async_fill_bursts(
            self._hass,
            self._entry.options,
            self._standby_state,
            now,
            storage=self._storage,
            noise=self._noise.levels,
        )
        return drain_burst_slots(self._standby_state)

    def _standby_estimate(self) -> float | None:
        """The standby power (W) the standby machine holds, ``None`` before it has one: the
        efficiency machine and the loss fit take no recorded standby outside its plausible band
        (``standby_plausible``)."""
        state = self._standby_state
        return state.estimate if state is not None else None

    async def _async_update_efficiency(self, now: datetime) -> None:
        """Feed the efficiency machine and tell its sensors (ADR-023).

        Called with the recalculation lock held, after the standby update: the statistics
        both of them wrote are what the machine reads. Does nothing without a complete
        counter pair or before a sensor restored. A failure is logged and never fails
        the slot job (ADR-000 §8): the state is left as it was, so the next job feeds
        the same slots again.
        """
        state = self._efficiency_state
        if state is None or not self.efficiency_enabled:
            return
        try:
            new_state = await async_update_efficiency(
                self._hass,
                self._entry.options,
                state,
                now,
                storage=self._storage,
                noise=self._noise.levels,
                standby_estimate=self._standby_estimate(),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Effy: updating the charge and discharge efficiency failed")
            return
        self._efficiency_state = new_state
        for cb in list(self._efficiency_subscribers):
            cb(new_state)

    async def _async_update_battery(self, now: datetime) -> None:
        """Feed the battery machine and tell its sensors (ADR-023).

        Called with the recalculation lock held, after the efficiency update: the statistics
        both of them wrote are what the machine reads. Does nothing without the full battery
        configuration or before a sensor restored. A failure is logged and never fails the
        slot job (ADR-000 §8): the state is left as it was, so the next job feeds the same
        slots again.
        """
        state = self._battery_state
        if state is None or not self.battery_enabled:
            return
        try:
            new_state = await async_update_battery(
                self._hass,
                self._entry.options,
                state,
                now,
                storage=self._storage,
                resolution=self._learned_resolution(),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Effy: updating the battery efficiency failed")
            return
        self._battery_state = new_state
        for cb in list(self._battery_subscribers):
            cb(new_state)

    @property
    def loss_state(self) -> LossState | None:
        """The loss fit's state, ``None`` until the first slot job or rebuild loaded it
        (ADR-030 decision 5)."""
        return self._loss_state

    async def async_load_loss_state(self) -> None:
        """Load the loss fit before the sensors are added: with the PV noise switch on the
        efficiency sensors read its pinned factors at their first value (ADR-030 Amendment
        2026-12-21), and would show the measured one until the first slot job."""
        if self._bms_input_ids:
            await self._async_loaded_loss_state()

    async def _async_loaded_loss_state(self) -> LossState:
        """The loss fit's state, restored from its store at the first use; a store that cannot
        be read or holds unusable data starts the fit from nothing, which the next job feeds
        from the recorder (catch-up)."""
        if self._loss_state is None:
            restored: LossState | None = None
            try:
                data = await self._loss_store.async_load()
                restored = loss_state_from_restore(data) if isinstance(data, dict) else None
                self._loss_replay_due = isinstance(data, dict) and loss_state_is_joint(data)
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.exception("Effy: restoring the loss fit failed")
            self._loss_state = restored if restored is not None else LossState()
            self._loss_pinned = loss_pinned_fit(self._loss_state)
        return self._loss_state

    def _keep_loss_state(self, state: LossState) -> None:
        self._loss_state = state
        pinned, before = loss_pinned_fit(state), self._loss_pinned
        self._loss_pinned = pinned
        self._loss_store.async_delay_save(lambda: loss_restore_data(state), _LOSS_SAVE_DELAY)
        # the charge and discharge efficiency read the pinned factors, with the switch on only
        if (
            pinned != before
            and pv_noise_deduction_on(self._entry.options)
            and self._efficiency_state is not None
        ):
            for cb in list(self._efficiency_subscribers):
                cb(self._efficiency_state)

    def efficiency_reading(self, kind: str, run: RunState | None = None) -> EfficiencyReading:
        """The charge (``charging``) or discharge (``discharging``) efficiency of ``run`` (the
        efficiency machine; the coordinator's own when ``None``) as the sensors show it: the
        pure-run measurement with the PV noise switch off, the product of the pinned stage 1 loss
        factors of the path with it on (the measurement where stage 1 has no fit for the path),
        ADR-030 Amendment 2026-12-21."""
        machine = run if run is not None else self._efficiency_state
        charging = kind == "charging"
        estimate = None if machine is None else machine.charge if charging else machine.discharge
        path = (
            (self._grid_import_id, self._charge_id)
            if charging
            else (self._discharge_id, self._grid_export_id)
        )
        return efficiency_reading(
            estimate, self._loss_pinned, path, pv_noise_deduction_on(self._entry.options)
        )

    async def _async_update_loss(self, now: datetime) -> None:
        """Feed the loss fit the slots it has not seen (ADR-030 decision 5).

        Called with the recalculation lock held, after the standby and the noise levels: the
        fit measures and changes no value, whatever the switch says. Does nothing without a BMS
        input or before the standby machine restored (its bursts are what the fit leaves out).
        A failure is logged and never fails the slot job (ADR-000 §8): the state is left as it
        was, so the next job feeds the same slots again.
        """
        standby = self._standby_state
        if standby is None or not self._bms_input_ids:
            return
        try:
            state = await self._async_loaded_loss_state()
            if self._loss_replay_due:
                new_state = await async_rebuild_loss(
                    self._hass,
                    self._entry.options,
                    now,
                    standby,
                    self._noise.levels,
                    storage=self._storage,
                )
                self._loss_replay_due = False
            else:
                new_state = await async_update_loss(
                    self._hass,
                    self._entry.options,
                    state,
                    now,
                    standby,
                    self._noise.levels,
                    storage=self._storage,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Effy: updating the loss fit failed")
            return
        if new_state is not state:
            self._keep_loss_state(new_state)
        if self._loss_published is None or self._loss_publish_due:
            await self._async_publish_loss(now)

    @property
    def loss_published(self) -> LossPublished | None:
        """What the loss fit diagnostic sensor shows, ``None`` until the first publication
        (TASK-0062)."""
        return self._loss_published

    def subscribe_loss(self, cb: LossCallback) -> Callable[[], None]:
        """Register the loss fit sensor's callback; it gets every new publication."""
        self._loss_subscribers.append(cb)

        def _unsubscribe() -> None:
            if cb in self._loss_subscribers:
                self._loss_subscribers.remove(cb)

        return _unsubscribe

    async def _async_publish_loss(self, now: datetime) -> None:
        """Compute what the loss fit sensor shows from the fit and the noise levels as they are
        now (ADR-030 decision 5; the schedule is decision 3's, see ``__init__``). The bootstrap
        runs in an executor. A failure is logged and never fails the job: the publication stays
        due, so the next job tries again."""
        state = self._loss_state
        if state is None:
            return
        today = now.astimezone(_local_tz(self._hass)).date().isoformat()
        outputs = [eid for eid in (self._charge_id, self._grid_export_id) if eid]
        try:
            if self._pv_scales is None:
                self._pv_scales = await async_read_pv_scales(
                    self._hass, self._entry.options, storage=self._storage
                )
            published = await self._hass.async_add_executor_job(
                partial(
                    loss_published,
                    state,
                    self._noise.levels,
                    outputs,
                    today,
                    scales=self._pv_scales,
                )
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Effy: publishing the loss fit failed")
            return
        self._loss_publish_due = False
        self._loss_published = self._with_offset_search(published)
        for cb in list(self._loss_subscribers):
            cb(self._loss_published)

    def _with_offset_search(self, published: LossPublished) -> LossPublished:
        """``published`` with the last scoring of the offset percentile candidates, if any."""
        result = self._offsets.result
        if result is None:
            return published
        return LossPublished(
            published.count, {**published.attributes, "noise_offset_search": result}
        )

    async def _async_update_offset_scores(self, now: datetime) -> None:
        """Score the offset percentile candidates once a day (ADR-030 decision 6, Amendment
        2026-12-18).

        Called with the recalculation lock held. Due at the first job of each local day, after
        the levels were learned again (a history recalculation) and after the option of the
        search, the scoring slots or the percentile in use changed. Reads the history window and
        keeps the slots for ``_async_score_offset_candidates``, which runs the search once the
        lock is released. Whatever the switch says: it only reports, a level, a
        series or a recalculation never changes. Does nothing without a PV input or a BMS
        input. A failure is logged and never fails the slot job (ADR-000 §8); it is not retried
        before the next day, the scoring being the heaviest read there is.
        """
        if not self._pv_input_ids or not self._bms_input_ids:
            return
        today = now.astimezone(_local_tz(self._hass)).date()
        algorithm = noise_offset_search(self._entry.options)
        in_use = noise_offset_percentile(self._entry.options)
        variant = noise_offset_score(self._entry.options)
        scoring = self._offsets
        if (
            scoring.scored_on == today
            and scoring.scored_for == (algorithm, in_use, variant)
            and not scoring.due
        ):
            return
        # a changed option is due at once (there is no update listener, ADR-019 amendment)
        scoring.scored_on = today
        scoring.scored_for = (algorithm, in_use, variant)
        scoring.due = False
        standby = self._standby_state
        try:
            slots = await async_read_offset_scoring_slots(
                self._hass,
                self._entry.options,
                now,
                storage=self._storage,
                reference=None if standby is None else standby.estimate,
                bursts=await self._async_burst_slots(now),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Effy: reading the slots to score the offset percentile failed")
            return
        scoring.request = _OffsetRequest(slots, algorithm, in_use, today.isoformat(), variant)

    async def _async_score_offset_candidates(self) -> None:
        """Run the search over the slots ``_async_update_offset_scores`` read, in an executor, and
        put every scored candidate onto the loss fit sensor's attributes.

        Called after the recalculation lock was released: the search is the heaviest computation
        there is and needs nothing of the recorder, so it must not hold the lock. A result that
        a later search (another option) has overtaken is dropped. A failure is logged and keeps
        the last result (ADR-000 §8).
        """
        scoring = self._offsets
        request, scoring.request = scoring.request, None
        if request is None:
            return
        scoring.sequence += 1
        sequence = scoring.sequence
        try:
            payload = await self._hass.async_add_executor_job(
                noise_offset_published,
                request.slots,
                request.algorithm,
                request.in_use,
                request.date,
                request.variant,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Effy: scoring the offset percentile candidates failed")
            return
        if sequence != scoring.sequence:
            return
        scoring.result = payload
        if self._loss_published is not None:
            self._loss_published = self._with_offset_search(self._loss_published)
            for cb in list(self._loss_subscribers):
                cb(self._loss_published)

    async def _async_rebuild_loss(self) -> None:
        """Reset the loss fit and replay it over the history window (ADR-030 decision 5).

        Called by the history recalculation's caller with the recalculation lock held, after
        the standby rebuild (whose bursts it leaves out): the statistics the recalculation
        rewrote are what is replayed. A replay with nothing to fit keeps the old state. A
        failure is logged and the old state stays: it never fails the history recalculation
        (ADR-000 §8).
        """
        standby = self._standby_state
        if standby is None or not self._bms_input_ids:
            return
        try:
            previous = await self._async_loaded_loss_state()
            rebuilt = await async_rebuild_loss(
                self._hass,
                self._entry.options,
                self._now(),
                standby,
                self._noise.levels,
                storage=self._storage,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Effy: rebuilding the loss fit failed")
            return
        self._keep_loss_state(loss_keep_state(rebuilt, previous))
        self._loss_replay_due = False
        await self._async_publish_loss(self._now())

    @property
    def noise_levels(self) -> Mapping[str, NoiseLevels]:
        """The noise levels learned per PV input; an input with no silent reading has none yet."""
        return self._noise.levels

    @property
    def noise_discovered(self) -> date | None:
        """The (local) date of the last discovery of the noise levels."""
        return self._noise.discovered

    async def _async_update_noise_levels(self, now: datetime) -> None:
        """The daily refit of the noise levels (ADR-030 decision 3, TASK-0054).

        Called with the recalculation lock held, after the machines whose bursts and activity
        the discovery reads. Does nothing without a PV
        input or when today's discovery is made. With the switch on (the levels are frozen until
        Re-calculate History) or once the window reached the history days (the levels stay) it
        runs only while a PV input has no levels, and adds those alone. It writes only the
        entry's data: nothing Effy computes while the switch is off.
        """
        if not self._pv_input_ids:
            return
        today = now.astimezone(_local_tz(self._hass)).date()
        switch_on = pv_noise_deduction_on(self._entry.options)
        if not noise_refit_due(self._noise, switch_on, today, self._pv_input_ids):
            return
        await self.async_learn_noise_levels(
            now, today, keep_held=noise_levels_frozen(self._noise, switch_on)
        )

    async def async_learn_noise_levels(
        self, now: datetime, today: date | None = None, *, keep_held: bool = False
    ) -> bool:
        """Learn the noise levels from the recorder now and keep them in the entry's data.

        The caller holds the recalculation lock. Whatever the switch says: the daily refit calls
        it only when due, and Re-calculate History (TASK-0059) is the one other caller. With
        ``keep_held`` the levels held (frozen) stay, and only an input without levels gets the
        learned ones. A failure is logged and never fails the slot job (ADR-000 §8): the levels
        stay as they were and the next job tries again. Returns whether it succeeded.
        """
        if today is None:
            today = now.astimezone(_local_tz(self._hass)).date()
        try:
            levels, complete = await async_learn_noise_levels(
                self._hass,
                self._entry.options,
                now,
                storage=self._storage,
                bursts=await self._async_burst_slots(now),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Effy: learning the PV noise levels failed")
            return False
        learned = NoiseLearned(
            levels={k: v for k, v in levels.items() if v is not None},
            discovered=today,
            complete=complete,
        )
        changed = True
        if keep_held:
            held = self._noise.levels
            learned = replace(
                learned,
                levels={**learned.levels, **held},
                complete=self._noise.complete,
            )
            changed = learned.levels != held
        self._noise = learned
        if changed:
            self._loss_publish_due = True
            self._offsets.due = True
            self._noise_history_due = self._noise_history_force = True
        try:
            self._hass.config_entries.async_update_entry(
                self._entry,
                data={**self._entry.data, CONF_NOISE_LEVELS: noise_learned_to_data(learned)},
            )
        except Exception:
            _LOGGER.exception("Effy: keeping the PV noise levels failed")
            return False
        return True

    async def _async_update_noise_deducted_history(self, now: datetime) -> None:
        """Fill the past of the noise-deducted series when it is due (ADR-030 decision 3, 7).

        Called with the recalculation lock held, after the daily refit and before the live
        slots: due at the first job after a start (the stored series is used as it is when it
        covers the window) and after every refit, which changed the levels (forced). With the
        switch on the levels are frozen, so after the first job nothing is due.
        """
        if self._noise_history_due:
            await self.async_push_noise_deducted_history(now, force=self._noise_history_force)

    async def async_push_noise_deducted_history(self, now: datetime, force: bool = False) -> bool:
        """Push the past of the noise-deducted series with the levels held (TASK-0056).

        The caller holds the recalculation lock. The slot job calls it when due; Re-calculate
        History (TASK-0059) calls it with ``force`` after it has learned the new levels. It
        writes only ``sensor.effy_<slug>_noise_deducted``: no stored effective row, no entity
        and not the recalculated-from sensor change. A failure is logged and never fails the
        caller (ADR-000 §8): the series stays as it was. Returns whether it succeeded.
        """
        if not self._pv_input_ids:
            return True
        try:
            await async_push_noise_deducted_history(
                self._hass,
                self._entry.options,
                self._noise.levels,
                now,
                storage=self._storage,
                force=force,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Effy: pushing the past of the noise-deducted series failed")
            return False
        if force or not self._noise_history_force:
            self._noise_history_due = self._noise_history_force = False
        return True

    async def _async_update_noise_deducted(self, now: datetime, slot: datetime | None) -> None:
        """Write the live noise-deducted series and push its last value (ADR-030 decision 7).

        Called with the recalculation lock held, after the daily refit, whatever the switch
        says: it needs only the levels held and the raw states. It writes only the series
        ``sensor.effy_<slug>_noise_deducted`` (and its hour when ``slot`` completes one), moves
        no other Effy entity and not the recalculated-from sensor. A failure is logged and never
        fails the slot job (ADR-000 §8); the next job writes the same slots again.
        """
        if not self._pv_input_ids:
            return
        try:
            last_values = await async_update_noise_deducted(
                self._hass,
                self._entry.options,
                self._noise.levels,
                now,
                storage=self._storage,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Effy: writing the noise-deducted series failed")
            return
        if not last_values:
            return
        self.notify_updated(last_values, last_values)
        if slot is not None and (slot + timedelta(minutes=SLOT_MINUTES)).minute == 0:
            await self._async_rewrite_hour(slot, last_values)

    async def _async_rewrite_hour(
        self, slot: datetime, last_values: dict[str, tuple[float, str]]
    ) -> None:
        """Rewrite the long-term row of the hour that ``slot`` completes.

        Called with the recalculation lock held. A failure is logged and not
        retried: the next history recalculation corrects the hour, and it must
        never fail the slot job (ADR-000 §8).
        """
        units = {entity_id: unit for entity_id, (_value, unit) in last_values.items()}
        if not units:
            return
        hour_start = slot.replace(minute=0, second=0, microsecond=0)
        try:
            await async_rewrite_hourly(
                self._hass,
                units,
                hour_start,
                storage=self._storage,
                entry_options=dict(self._entry.options),  # the PV share's hour is recomputed
                noise=self._noise.levels,
            )
        except Exception:
            _LOGGER.exception("Effy: rewriting the hourly statistics of %s failed", hour_start)

    async def async_recalculate_history_and_report(self) -> int:
        """Run the full history recalculation (button) under the same lock.

        Reports the earliest changed slot (ADR-012 Amendment 2026-10-25) and
        pushes the last values exactly as the button did before TASK-0006
        (ADR-012, ADR-016). Returns the
        number of slots written. Exceptions propagate to the caller.
        """
        async with self._recorder_job_lock():
            return await self._async_recalculate_history_locked(relearn_noise=True)

    async def _async_relearn_noise_levels(self) -> None:
        """Re-calculate History relearns the noise levels first (ADR-030 decisions 3, 9).

        The button is the one moment the levels change once the switch is on, and it relearns
        them with the switch on or off, from the window the recorder has. It comes before the
        history run, so a run with the switch on rewrites the stored slots with the new levels
        and books the difference once (a negative PV delta step, ADR-027 decision 1). The
        implicit recalculation after a change of the formula is not the human's press and leaves
        the levels alone. The caller holds the recorder lock and has cleared the storage. A
        failure is logged inside and leaves the levels as they were: it never fails the
        recalculation (ADR-000 §8).
        """
        if not self._pv_input_ids:
            return
        await self.async_learn_noise_levels(self._now())

    async def _async_recalculate_history_locked(self, *, relearn_noise: bool = False) -> int:
        """The full history recalculation of the button; the caller holds the recorder lock.

        The button and the implicit recalculation after a change of the formula
        (``async_run_formula_recalculation``) are this one body, so that they cannot differ;
        only the button's press relearns the noise levels (``relearn_noise``, ADR-030 decision 3).
        """
        # The button reads fresh (ADR-025 decision 8): what is held may predate a purge,
        # an edit of the recorder's history or a changed unit. What this run reads
        # then fills the cache for the slot jobs that follow.
        self._storage.clear()
        self._pending_export = None
        if relearn_noise:
            # before the run: with the switch on it rewrites the stored slots with these levels.
            # What the learning read stays in the cache; every write of the run forgets its ids.
            await self._async_relearn_noise_levels()
        # With the debug export on, the cache of this run is the export (TASK-0037):
        # the lock keeps other recalculations out.
        export_kwargs: dict[str, Any] = {}
        if self._entry.options.get(CONF_DEBUG_EXPORT):
            export_kwargs["export"] = self._debug_export_hook()
        # The PV deltas (fifth value) are booked as soon as the write has succeeded, like
        # the slot job's; the button never writes the integrals' statistics (ADR-027
        # decision 4).
        (
            written,
            recalculated_from,
            touched,
            last_values,
            deltas,
        ) = await async_recalculate_history(
            self._hass,
            self._entry.options,
            energy_reading_cache=self.last_valid_energy_readings,
            storage=self._storage,
            delta_skip=self._delta_skip(),
            noise=self._noise.levels,
            **export_kwargs,
        )
        self._book_deltas(deltas)
        if self._pending_export is not None:
            # before the rebuilds move the standby estimate: the export's replay takes these
            self._pending_export.noise_levels = noise_learned_to_data(self._noise)
            self._pending_export.standby_reference = (
                None if self._standby_state is None else self._standby_state.estimate
            )
        if touched:
            self.notify_updated(touched, last_values)
        # The standby, efficiency and battery machines are rebuilt over the rewritten
        # statistics (ADR-018 Amendment 2026-11-01, ADR-023 decision 9); here, at the
        # caller, not inside the recalculation. Standby first: the efficiency replay
        # reads the standby statistic the recorder holds, not the machine.
        self._rebuild_summary = {}
        await self._async_rebuild_standby()
        # The loss fit follows the standby, whose bursts it leaves out, and the noise levels
        # (relearned by ``async_recalculate_history_and_report`` before this run).
        await self._async_rebuild_loss()
        await self._async_rebuild_efficiency()
        await self._async_rebuild_battery()
        self._estimates_recovered = False
        await self._async_recover_estimates(self._now())
        # The export is written after the rebuilds: their reads (SoC, the
        # standby statistic) are in the cache only now, and their outcome is in the file.
        await self._async_write_pending_export()
        # The closing step comes last (ADR-012 Amendment 2026-10-18, ADR-021).
        if recalculated_from is not None:
            self.set_recalculated_from(recalculated_from)
        return written

    def _debug_export_hook(self) -> Callable[[ExportRecord], Awaitable[None]]:
        """What the history run calls once it has written (TASK-0037).

        It only keeps the record: the file is written by ``_async_write_pending_export``
        after the standby, efficiency and battery rebuilds (TASK-0038), with the lock held,
        so the cache holds their reads too. The snapshot is taken on the event loop; the
        encoding, the writing and the pruning of old files run in an executor.
        """

        async def export(record: ExportRecord) -> None:
            self._pending_export = record

        return export

    async def _async_write_pending_export(self) -> None:
        """Write the file of this run, after the rebuilds; never fails the run (ADR-000 §8)."""
        record, self._pending_export = self._pending_export, None
        if record is None:
            return
        began = time.monotonic()
        try:
            record.result["rebuilds"] = dict(self._rebuild_summary)
            cache = self._storage.snapshot()
            meta = await self._export_meta()
            config = copy.deepcopy(dict(self._entry.options))
            outcome: ExportOutcome = await self._hass.async_add_executor_job(
                partial(
                    export_to_file,
                    self._hass.config.path(DIRECTORY),
                    self._entry.entry_id,
                    record,
                    config=config,
                    cache=cache,
                    meta=meta,
                )
            )
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.warning(
                "Effy: the debug export failed (%s: %s); the recalculation is not affected",
                type(err).__name__,
                err,
            )
            return
        _LOGGER.info(
            "Effy: debug export %.0f KiB in %.2f s -> %s%s",
            outcome.size / 1024,
            time.monotonic() - began,
            outcome.path,
            f", left out for size: {', '.join(outcome.omitted)}" if outcome.omitted else "",
        )

    def _note_rebuild(self, name: str, state: DrainState | RunState | BatteryState) -> None:
        """What a rebuild produced, for the export's ``result``: where it began, what it counted."""
        if self._pending_export is None:
            return
        self._rebuild_summary[name] = rebuild_summary(state)

    async def _export_meta(self) -> dict[str, Any]:
        """The ``meta`` section: versions, the time zone and when the file was written."""
        effy_version = ha_version = "unknown"
        try:
            from homeassistant.const import __version__ as ha_version_string
            from homeassistant.loader import async_get_integration

            ha_version = str(ha_version_string)
            integration = await async_get_integration(self._hass, DOMAIN)
            effy_version = str(integration.version)
        except Exception:  # a version that cannot be read is no reason to lose the export
            _LOGGER.debug("Effy: a version for the debug export is unknown", exc_info=True)
        return {
            "effy_version": effy_version,
            "ha_version": ha_version,
            "time_zone": str(getattr(getattr(self._hass, "config", None), "time_zone", "unknown")),
            "written_at": self._now().isoformat(),
        }

    async def _async_rebuild_standby(self) -> None:
        """Reset the standby machine and replay it over the history window (ADR-018).

        Called by the history recalculation's caller with the recalculation lock held, so
        the statistics it just rewrote are what is replayed. Does nothing without a BMS
        input or before the sensor restored. A failure is logged and the old state stays:
        it never fails the history recalculation (ADR-000 §8). A replay that counted nothing
        keeps the old estimate (ADR-018 Amendment 2026-11-29): the efficiency sensors wait
        for a standby value.
        """
        if self._standby_state is None or not self._bms_input_ids:
            return
        try:
            rebuilt = await async_rebuild_standby(
                self._hass,
                self._entry.options,
                self._now(),
                storage=self._storage,
                reference=self._standby_state.estimate,
                noise=self._noise.levels,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Effy: rebuilding the standby power estimate failed")
            return
        self._note_rebuild("standby", rebuilt)
        rebuilt = drain_keep_estimate(rebuilt, self._standby_state)
        self._standby_state = rebuilt
        for cb in list(self._standby_subscribers):
            cb(rebuilt)

    async def _async_rebuild_efficiency(self) -> None:
        """Reset the efficiency machine and replay it over the history window (ADR-023).

        Called by the history recalculation's caller with the recalculation lock held,
        so the statistics it just rewrote are what is replayed. Does nothing without a
        complete counter pair or before a sensor restored. A failure is logged and the
        old state stays: it never fails the history recalculation (ADR-000 §8).
        """
        if self._efficiency_state is None or not self.efficiency_enabled:
            return
        try:
            rebuilt = await async_rebuild_efficiency(
                self._hass,
                self._entry.options,
                self._now(),
                storage=self._storage,
                noise=self._noise.levels,
                standby_estimate=self._standby_estimate(),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Effy: rebuilding the charge and discharge efficiency failed")
            return
        self._note_rebuild("efficiency", rebuilt)
        rebuilt = run_keep_estimates(rebuilt, self._efficiency_state)
        self._efficiency_state = rebuilt
        for cb in list(self._efficiency_subscribers):
            cb(rebuilt)

    async def _async_rebuild_battery(self) -> None:
        """Reset the battery machine and replay it over the history window (ADR-023).

        Called by the history recalculation's caller with the recalculation lock held, after
        the efficiency rebuild. Does nothing without the full battery configuration or before
        a sensor restored. A failure is logged and the old state stays: it never fails the
        history recalculation (ADR-000 §8).
        """
        if self._battery_state is None or not self.battery_enabled:
            return
        try:
            rebuilt = await async_rebuild_battery(
                self._hass,
                self._entry.options,
                self._now(),
                storage=self._storage,
                resolution=self._learned_resolution(),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Effy: rebuilding the battery efficiency failed")
            return
        self._note_rebuild("battery", rebuilt)
        rebuilt = battery_keep_estimate(rebuilt, self._battery_state)
        self._battery_state = rebuilt
        for cb in list(self._battery_subscribers):
            cb(rebuilt)

    def _schedule_next_slot_timer(self) -> None:
        """(Re)schedule the slot-aligned timer for its next trigger point."""
        delay = _next_slot_trigger_delay(datetime.now(tz=timezone.utc))
        self._unsub_slot_timer = async_call_later(self._hass, delay, self._on_slot_timer)

    # ------------------------------------------------------------------
    # Manual trigger (called once by the sensor platform on first load)
    # ------------------------------------------------------------------

    def force_refresh(self) -> None:
        """Placeholder while the live path is disabled — see module banner.

        Previously triggered an immediate live recalculation. No
        recalculation source currently exists (state-change-driven live
        accumulation is disabled; history-driven slot computation is not
        yet wired to this coordinator), so this intentionally does nothing
        beyond logging. sensor.py still calls this unconditionally on
        setup — kept as a harmless no-op rather than removed, so that call
        site doesn't need touching for this temporary state.
        """
        _LOGGER.debug(
            "Effy coordinator: force_refresh() called, but recalculation is "
            "currently disabled (see module banner) — no-op"
        )
