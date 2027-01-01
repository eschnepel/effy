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
from collections.abc import Callable, Iterable, Mapping
from datetime import date, datetime, timedelta, timezone
from typing import Any
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later, async_track_point_in_utc_time

from ..calculation import (
    DrainState,
    EfficiencyReading,
    LossState,
    LossPublished,
    RunState,
    BatteryState,
    CapacityResult,
    NoiseLevels,
    noise_learned_to_data,
)
from ..const import (
    CONF_DEBUG_EXPORT,
    CONF_FORMULA_SIGNATURE,
    HOUSEHOLD_CONSUMPTION_TODAY_ENTITY_ID,
    HOUSEHOLD_CONSUMPTION_TOTAL_ENTITY_ID,
    PV_DELTA_TODAY_ENTITY_ID,
    PV_DELTA_TOTAL_ENTITY_ID,
)
from ..delta_integrals import Base, DeltaIntegral, Kind
from ..const import DOMAIN
from ..inputs import (
    consumption_inputs,
    signature_consumption_inputs,
    signature_pv_inputs,
)
from ..history import (
    async_derive_household_integrals,
    async_derive_pv_delta_integrals,
    async_read_delta_bases,
    async_recalculate_history,
    async_recalculate_recent,
    async_rederive_pv_combined,
    create_storage,
    recent_trigger_since,
)
from ..sensor_utils import SLOT_MINUTES
from .roles import (
    Roles,
)
from .publication import (
    EntityUpdateCallback,
    Publication,
    RecalculatedFromCallback,
    SubscriberCallback,
)
from .trigger import (
    MAX_PROBES,
    PROBE_INTERVAL,
    SlotTrigger,
)
from .integrals import (
    DeltaIntegralCallback,
    Integrals,
)
from .export import (
    DebugExporter,
)
from .estimates import (
    BatteryCallback,
    EfficiencyCallback,
    Estimates,
    StandbyCallback,
)
from .loss import (
    Loss,
    LossCallback,
)
from .noise import (
    Noise,
)
from .trigger import (
    SLOT_TIMER_LAG_SECONDS,
    WATCHDOG,
    _next_slot_trigger_delay,
)
from .loss import (
    _LOSS_SAVE_DELAY,
    _LOSS_STORE_VERSION,
    _OffsetRequest,
    _OffsetScoring,
)

__all__ = [
    "DOMAIN",
    "async_call_later",
    "async_track_point_in_utc_time",
    "BatteryCallback",
    "DebugExporter",
    "DeltaIntegralCallback",
    "EfficiencyCallback",
    "EffyCoordinator",
    "EntityUpdateCallback",
    "Estimates",
    "Integrals",
    "Loss",
    "LossCallback",
    "MAX_PROBES",
    "Noise",
    "PROBE_INTERVAL",
    "Publication",
    "RecalculatedFromCallback",
    "Roles",
    "SLOT_TIMER_LAG_SECONDS",
    "SlotTrigger",
    "StandbyCallback",
    "SubscriberCallback",
    "WATCHDOG",
    "_LOSS_SAVE_DELAY",
    "_LOSS_STORE_VERSION",
    "_OffsetRequest",
    "_OffsetScoring",
    "_next_slot_trigger_delay",
]

_LOGGER = logging.getLogger(__package__)  # one logger name for the whole package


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

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        *,
        clock: Callable[[], datetime] | None = None,
        probe_interval: timedelta = PROBE_INTERVAL,
        max_probes: int = MAX_PROBES,
    ) -> None:
        self._hass = hass
        self._entry = entry
        # the current time; a test passes its own or replaces this attribute
        self.clock: Callable[[], datetime] = clock or (lambda: datetime.now(tz=timezone.utc))
        # The input sensors by role (ADR-019, ADR-023, ADR-028, ADR-029), shared by the
        # collaborators.
        self.roles = Roles.of(entry.options)

        # Volatile (in-memory only) cache of the last known *valid* raw reading per energy
        # entity (ADR-015): owned here, read and written by the history code, which gets it
        # by reference so that it survives across calls.
        self.last_valid_energy_readings: dict[str, tuple[datetime, str]] = {}

        # Everything the recalculations read from the recorder goes through this one
        # storage: a cache over the recorder (ADR-025). One per config entry, in memory,
        # never persisted; the history button clears it before it reads.
        self._storage: Any = create_storage(
            hass, clock=self._now, warn=_LOGGER.warning, max_ids=self.roles.pv_input_ids
        )

        # End time of the last slot job that completed, ``None`` after every start: the next
        # job's trigger window reaches back to it (ADR-014).
        self._last_recent_run: datetime | None = None

        # See _recorder_job_lock.
        self._lock_state: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None

        # The collaborators (ADR-000 §3). Each owns its state; none imports this class.
        self.publication = Publication()
        self.integrals = Integrals(hass, roles=self.roles, now=self._now)
        self.export = DebugExporter(hass, entry, storage=self._storage, now=self._now)
        self.estimates = Estimates(
            hass,
            entry,
            roles=self.roles,
            storage=self._storage,
            now=self._now,
            export=self.export,
            learned=lambda: self.noise.learned,
        )
        self.loss = Loss(
            hass,
            entry,
            roles=self.roles,
            storage=self._storage,
            now=self._now,
            estimates=self.estimates,
            learned=lambda: self.noise.learned,
        )
        self.noise = Noise(
            hass,
            entry,
            roles=self.roles,
            storage=self._storage,
            now=self._now,
            estimates=self.estimates,
            loss=self.loss,
            publication=self.publication,
        )
        self.trigger = SlotTrigger(
            hass,
            entry,
            storage=self._storage,
            now=self._now,
            job=lambda slot, lag: self._async_recalculate_recent_and_report(slot, lag),
            probe_interval=probe_interval,
            max_probes=max_probes,
        )

    def _now(self) -> datetime:
        """The current time, from ``clock``."""
        return self.clock()

    @property
    def recalculated_from(self) -> datetime | None:
        """The earliest slot the most recent recalculation touched (ADR-012)."""
        return self.publication.recalculated_from

    @recalculated_from.setter
    def recalculated_from(self, value: datetime | None) -> None:
        self.publication.recalculated_from = value

    @property
    def pv_input_ids(self) -> list[str]:
        """Source entity IDs of the PV inputs (ADR-019)."""
        return list(self.roles.pv_input_ids)

    @property
    def bms_input_ids(self) -> list[str]:
        """Source entity IDs of the BMS inputs (ADR-019); the drain sources of ADR-018."""
        return list(self.roles.bms_input_ids)

    @property
    def grid_import_id(self) -> str | None:
        """The grid import counter's entity ID, or ``None`` (ADR-023)."""
        return self.roles.grid_import_id

    @property
    def discharge_id(self) -> str | None:
        """The discharge counter's entity ID, or ``None`` (ADR-023)."""
        return self.roles.discharge_id

    @property
    def charge_id(self) -> str | None:
        """The charge counter's entity ID, or ``None`` (ADR-023)."""
        return self.roles.charge_id

    @property
    def grid_export_id(self) -> str | None:
        """The grid export counter's entity ID, or ``None`` (ADR-023)."""
        return self.roles.grid_export_id

    @property
    def eps_id(self) -> str | None:
        """The EPS/UPS sensor (ADR-026), or ``None``; the catalog describes its series by it."""
        return self.roles.eps_id

    @property
    def additional_ids(self) -> list[str]:
        """The additional sensors (ADR-028), a copy; the catalog describes their series by it."""
        return list(self.roles.additional_ids)

    @property
    def household_import_id(self) -> str | None:
        """The household import sensor (ADR-029), or ``None``."""
        return self.roles.household_import_id

    @property
    def household_export_id(self) -> str | None:
        """The household export sensor (ADR-029), or ``None``; never set without an import."""
        return self.roles.household_export_id

    @property
    def household_ids(self) -> list[str]:
        """The household sensors, import first (ADR-029), a copy; the entities are built from it."""
        return [i for i in (self.roles.household_import_id, self.roles.household_export_id) if i]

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
        pv_inputs = list(self.roles.pv_input_ids)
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
            self.integrals.invalidate(sorted(rewritten))
        waiting = {
            statistic_id: base
            for statistic_id, base in existing.items()
            if statistic_id not in rewritten
            and (integral := self.integrals.get(statistic_id)) is not None
            and not integral.available
        }
        if waiting:
            self.integrals.hand_over_delta_bases(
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
            self.integrals.hand_over_delta_bases(bases, units)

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
        self.trigger.setup()
        if self.integrals.delta_integrals_enabled:
            self.integrals.schedule_midnight()

    @callback  # type: ignore[untyped-decorator]
    def async_shutdown(self) -> None:
        """Remove the event listener, cancel the watchdog timer and any in-flight slot job."""
        self.trigger.shutdown()
        self.integrals.shutdown()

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
                delta_skip=self.integrals.skip(),
                noise=self.noise.learned.levels,
            )
            self.integrals.book(deltas)
            # Only reached when the cycle completed (an exception above leaves
            # the marker alone, so the next cycle's trigger window covers this
            # one too). max(): cycles may overlap and finish out of order.
            if self._last_recent_run is None or now > self._last_recent_run:
                self._last_recent_run = now
            if touched:
                self.publication.notify_updated(touched, last_values)
            if slot is not None and (slot + timedelta(minutes=SLOT_MINUTES)).minute == 0:
                await self.noise.rewrite_hour(slot, last_values)
            await self.estimates.recover(now)
            await self.estimates.update_standby(now)
            await self.estimates.update_efficiency(now)
            await self.estimates.update_battery(now)
            await self.noise.update_levels(now)
            await self.loss.update(now)
            await self.loss.update_offset_scores(now)
            await self.noise.update_history(now)
            await self.noise.update_deducted(now, slot)
            # The closing step (ADR-012 Amendment 2026-10-18, ADR-021): the update of
            # the recalculated-from sensor tells a listener that the statistics and
            # the states of this recalculation are final, so it comes last. The hour
            # rewrite, the standby update and the efficiency update log their own failures
            # and cannot skip it.
            if earliest is not None:
                self.publication.set_recalculated_from(earliest)
        # the offset percentile search needs no recorder: it runs with the lock released
        await self.loss.score_offsets()

    async def async_recalculate_history_and_report(self) -> int:
        """Run the full history recalculation (button) under the same lock.

        Reports the earliest changed slot (ADR-012 Amendment 2026-10-25) and
        pushes the last values exactly as the button did before TASK-0006
        (ADR-012, ADR-016). Returns the
        number of slots written. Exceptions propagate to the caller.
        """
        async with self._recorder_job_lock():
            return await self._async_recalculate_history_locked(relearn_noise=True)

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
        self.export.begin()
        if relearn_noise:
            # before the run: with the switch on it rewrites the stored slots with these levels.
            # What the learning read stays in the cache; every write of the run forgets its ids.
            await self.noise.relearn()
        # With the debug export on, the cache of this run is the export (TASK-0037):
        # the lock keeps other recalculations out.
        export_kwargs: dict[str, Any] = {}
        if self._entry.options.get(CONF_DEBUG_EXPORT):
            export_kwargs["export"] = self.export.hook()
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
            delta_skip=self.integrals.skip(),
            noise=self.noise.learned.levels,
            **export_kwargs,
        )
        self.integrals.book(deltas)
        # before the rebuilds move the standby estimate: the export's replay takes these
        self.export.amend(
            noise_levels=noise_learned_to_data(self.noise.learned),
            standby_reference=(
                None
                if self.estimates.standby_state is None
                else self.estimates.standby_state.estimate
            ),
        )
        if touched:
            self.publication.notify_updated(touched, last_values)
        # The standby, efficiency and battery machines are rebuilt over the rewritten
        # statistics (ADR-018 Amendment 2026-11-01, ADR-023 decision 9); here, at the
        # caller, not inside the recalculation. Standby first: the efficiency replay
        # reads the standby statistic the recorder holds, not the machine.
        self.export.start_rebuilds()
        await self.estimates.rebuild_standby()
        # The loss fit follows the standby, whose bursts it leaves out, and the noise levels
        # (relearned by ``async_recalculate_history_and_report`` before this run).
        await self.loss.rebuild()
        await self.estimates.rebuild_efficiency()
        await self.estimates.rebuild_battery()
        await self.estimates.recover(self._now(), again=True)
        # The export is written after the rebuilds: their reads (SoC, the
        # standby statistic) are in the cache only now, and their outcome is in the file.
        await self.export.write()
        # The closing step comes last (ADR-012 Amendment 2026-10-18, ADR-021).
        if recalculated_from is not None:
            self.publication.set_recalculated_from(recalculated_from)
        return written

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

    @property
    def efficiency_enabled(self) -> bool:
        """The efficiency machine runs with a complete pair: grid import and charge, or discharge
        and grid export (ADR-023 decision 1)."""
        return self.estimates.efficiency_enabled

    @property
    def efficiency_state(self) -> RunState | None:
        """The efficiency machine's state, ``None`` before a sensor restored (ADR-023)."""
        return self.estimates.efficiency_state

    def restore_efficiency(self, data: Mapping[str, Any] | None) -> RunState:
        """Start the efficiency machine from the data a sensor restored (ADR-023 decision 9)."""
        return self.estimates.restore_efficiency(data)

    def subscribe_efficiency(self, cb: EfficiencyCallback) -> Callable[[], None]:
        """Register an efficiency sensor's callback; it gets the state after every slot job."""
        return self.estimates.subscribe_efficiency(cb)

    @property
    def battery_enabled(self) -> bool:
        """The battery machine runs with the charge and discharge counters and the SoC sensor
        (ADR-023 decision 2); no complete pair is needed."""
        return self.estimates.battery_enabled

    @property
    def battery_state(self) -> BatteryState | None:
        """The battery machine's state, ``None`` before a sensor restored (ADR-023)."""
        return self.estimates.battery_state

    def soc_limits_restore_data(self) -> dict[str, Any]:
        """The last numbers of the limit sensors, for a battery sensor to store with its machine so
        that a restart does not start without them."""
        return self.estimates.soc_limits_restore_data()

    def battery_efficiency(self, state: BatteryState | None) -> float | None:
        """The global battery efficiency (a fraction) of ``state``: the combination of the SoC
        bands inside the BMS's current minimum and maximum (a limit that has no number is no
        limit)."""
        return self.estimates.battery_efficiency(state)

    def battery_capacity(self, state: BatteryState | None) -> CapacityResult | None:
        """The calculated battery capacity of ``state``: the mean of the rated capacities of the
        SoC bands inside the BMS's current minimum and maximum (a limit that has no number is no
        limit), weighted by their counted kWh moved; ``None`` while no band there has one
        (ADR-023 decision 15)."""
        return self.estimates.battery_capacity(state)

    def subscribe_soc_limits(self, cb: Callable[[], None]) -> Callable[[], None]:
        """Call ``cb`` when the min or max SoC sensor changes; a no-op without either."""
        return self.estimates.subscribe_soc_limits(cb)

    def restore_battery(self, data: Mapping[str, Any] | None) -> BatteryState:
        """Start the battery machine from the data a sensor restored (ADR-023 decision 9)."""
        return self.estimates.restore_battery(data)

    def subscribe_battery(self, cb: BatteryCallback) -> Callable[[], None]:
        """Register a battery sensor's callback; it gets the state after every slot job."""
        return self.estimates.subscribe_battery(cb)

    @property
    def standby_enabled(self) -> bool:
        """The standby power sensor exists only with at least one BMS input (ADR-018 D4)."""
        return self.estimates.standby_enabled

    @property
    def standby_state(self) -> DrainState | None:
        """The standby machine's state, ``None`` before the sensor restored (ADR-018)."""
        return self.estimates.standby_state

    def restore_standby(self, data: Mapping[str, Any] | None) -> DrainState:
        """Start the standby machine from the data the sensor restored (ADR-018 §5)."""
        return self.estimates.restore_standby(data)

    def subscribe_standby(self, cb: StandbyCallback) -> Callable[[], None]:
        """Register the standby sensor's callback; it gets the state after every slot job."""
        return self.estimates.subscribe_standby(cb)

    @property
    def pv_delta_enabled(self) -> bool:
        """The PV delta integrals exist only with at least one PV input (ADR-027 decision 3)."""
        return self.integrals.pv_delta_enabled

    @property
    def delta_integrals_enabled(self) -> bool:
        """Any delta integral exists: with a PV input, or with a household import (ADR-029)."""
        return self.integrals.delta_integrals_enabled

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
        """Register a delta integral sensor with what it restored (ADR-027 decision 5)."""
        return self.integrals.restore_delta_integral(
            entity_id, kind, source, unit, value, last_reset, series
        )

    def subscribe_delta_integral(
        self, entity_id: str, cb: DeltaIntegralCallback
    ) -> Callable[[], None]:
        """Register a sensor's callback; it gets the integral after every change of it."""
        return self.integrals.subscribe_delta_integral(entity_id, cb)

    def hand_over_delta_bases(
        self, bases: Mapping[str, Base], units: Mapping[str, str] | None = None
    ) -> None:
        """Give the sensors the base the derivation wrote (ADR-027 decision 5)."""
        self.integrals.hand_over_delta_bases(bases, units)

    def subscribe(self, entity_id: str, cb: SubscriberCallback) -> Callable[[], None]:
        """Register a child sensor callback."""
        return self.publication.subscribe(entity_id, cb)

    def register_published(self, descriptor: Mapping[str, Any]) -> Callable[[], None]:
        """Register an Effy sensor's descriptor (ADR-021); returns its unregister callable."""
        return self.publication.register_published(descriptor)

    def published_descriptors(self) -> list[dict[str, Any]]:
        """Copies of the descriptors of every Effy sensor that exists right now."""
        return self.publication.published_descriptors()

    def subscribe_recalculated_from(self, cb: RecalculatedFromCallback) -> Callable[[], None]:
        """Register EffyRecalculatedFromSensor's callback (ADR-012)."""
        return self.publication.subscribe_recalculated_from(cb)

    def set_recalculated_from(self, ts: datetime) -> None:
        """Report the earliest slot touched by a recalculation (ADR-012)."""
        self.publication.set_recalculated_from(ts)

    def subscribe_updates(self, entity_id: str, cb: EntityUpdateCallback) -> Callable[[], None]:
        """Register a derived entity's "push latest value after recalculation" callback."""
        return self.publication.subscribe_updates(entity_id, cb)

    def notify_updated(
        self,
        entity_ids: Iterable[str],
        last_values: dict[str, tuple[float, str]] | None = None,
    ) -> None:
        """Push each subscribed entity's latest recalculated value as its live state."""
        self.publication.notify_updated(entity_ids, last_values)

    @property
    def loss_state(self) -> LossState | None:
        """The loss fit's state, ``None`` until the first slot job or rebuild loaded it (ADR-030
        decision 5)."""
        return self.loss.loss_state

    async def async_load_loss_state(self) -> None:
        """Load the loss fit before the sensors are added: with the PV noise switch on the
        efficiency sensors read its pinned factors at their first value (ADR-030 Amendment
        2026-12-21), and would show the measured one until the first slot job."""
        await self.loss.async_load_loss_state()

    def efficiency_reading(self, kind: str, run: RunState | None = None) -> EfficiencyReading:
        """The charge (``charging``) or discharge (``discharging``) efficiency of ``run`` (the
        efficiency machine; the coordinator's own when ``None``) as the sensors show it: the
        pure-run measurement with the PV noise switch off, the product of the pinned stage 1
        loss factors of the path with it on (the measurement where stage 1 has no fit for the
        path), ADR-030 Amendment 2026-12-21."""
        return self.loss.efficiency_reading(kind, run)

    @property
    def loss_published(self) -> LossPublished | None:
        """What the loss fit diagnostic sensor shows, ``None`` until the first publication
        (TASK-0062)."""
        return self.loss.loss_published

    def subscribe_loss(self, cb: LossCallback) -> Callable[[], None]:
        """Register the loss fit sensor's callback; it gets every new publication."""
        return self.loss.subscribe_loss(cb)

    @property
    def noise_levels(self) -> Mapping[str, NoiseLevels]:
        """The noise levels learned per PV input; an input with no silent reading has none yet."""
        return self.noise.noise_levels

    @property
    def noise_discovered(self) -> date | None:
        """The (local) date of the last discovery of the noise levels."""
        return self.noise.noise_discovered

    async def async_learn_noise_levels(
        self, now: datetime, today: date | None = None, *, keep_held: bool = False
    ) -> bool:
        """Learn the noise levels from the recorder now and keep them in the entry's data."""
        return await self.noise.async_learn_noise_levels(now, today, keep_held=keep_held)

    async def async_push_noise_deducted_history(self, now: datetime, force: bool = False) -> bool:
        """Push the past of the noise-deducted series with the levels held (TASK-0056)."""
        return await self.noise.async_push_noise_deducted_history(now, force)
