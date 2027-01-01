"""The standby, efficiency and battery machines and the SoC limits."""

from __future__ import annotations
import asyncio
import logging
import math
from collections.abc import Callable, Mapping
from datetime import datetime
from enum import Enum
from typing import Any
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import (
    async_track_state_change_event,
)
from ..calculation import (
    DrainState,
    RunState,
    BatteryState,
    band_efficiency,
    drain_burst_slots,
    drain_keep_estimate,
    drain_seed_estimate,
    drain_state_from_restore,
    run_keep_estimates,
    run_seed_estimates,
    run_state_from_restore,
    battery_keep_estimate,
    capacity_result,
    CapacityResult,
    battery_state_from_restore,
    NoiseLearned,
)
from ..history import (
    async_read_last_recorded_means,
    async_fill_bursts,
    async_rebuild_battery,
    async_rebuild_efficiency,
    async_rebuild_standby,
    async_update_battery,
    async_update_efficiency,
    async_update_standby,
)
from .roles import (
    Roles,
)
from .export import (
    DebugExporter,
)

_LOGGER = logging.getLogger(__package__)  # one logger name for the whole package

# The standby power machine's state after every slot job (ADR-018 §5).
StandbyCallback = Callable[[DrainState], None]
# The efficiency machine's state after every slot job (ADR-023 decision 9).
EfficiencyCallback = Callable[[RunState], None]
# The battery machine's state after every slot job (ADR-023 decision 9).
BatteryCallback = Callable[[BatteryState], None]


class _Keep(Enum):
    """``preset`` leaves this machine as it is."""

    KEEP = 0


_KEEP = _Keep.KEEP


class Estimates:
    """The standby, efficiency and battery machines and the SoC limits."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        *,
        roles: Roles,
        storage: Any,
        now: Callable[[], datetime],
        export: DebugExporter,
        learned: Callable[[], NoiseLearned],
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._roles = roles
        self._storage = storage
        self._now = now
        self._export = export
        self._learned = learned

        # Standby power machine (ADR-018). ``_standby_state`` stays ``None`` until
        # the standby sensor has restored (restore_standby): feeding earlier
        # would replay without the restored aggregates and count twice.
        self._standby_state: DrainState | None = None
        self._standby_subscribers: list[StandbyCallback] = []
        # Efficiency machine (ADR-023): ``None`` until an efficiency sensor restored.
        self._efficiency_state: RunState | None = None
        self._efficiency_subscribers: list[EfficiencyCallback] = []
        self._battery_state: BatteryState | None = None
        self._battery_subscribers: list[BatteryCallback] = []
        # The last number each min/max SoC sensor had, by entity id (see ``_soc_limit``).
        self._last_soc_limits: dict[str, float] = {}
        # Whether the estimates that were missing have been looked for in the recorder.
        self._estimates_recovered = False

    @property
    def _noise(self) -> NoiseLearned:
        """The noise levels, read from their owner."""
        return self._learned()

    def notify_efficiency(self) -> None:
        """Let the efficiency sensors read their value again."""
        if self._efficiency_state is not None:
            for cb in list(self._efficiency_subscribers):
                cb(self._efficiency_state)

    def preset(
        self,
        *,
        standby: DrainState | None | _Keep = _KEEP,
        efficiency: RunState | None | _Keep = _KEEP,
        battery: BatteryState | None | _Keep = _KEEP,
    ) -> None:
        """Set machines as they stand, without a restore: the seam of the tests."""
        if not isinstance(standby, _Keep):
            self._standby_state = standby
        if not isinstance(efficiency, _Keep):
            self._efficiency_state = efficiency
        if not isinstance(battery, _Keep):
            self._battery_state = battery

    @property
    def efficiency_enabled(self) -> bool:
        """The efficiency machine runs with a complete pair: grid import and charge,
        or discharge and grid export (ADR-023 decision 1)."""
        return bool(self._roles.grid_import_id and self._roles.charge_id) or bool(
            self._roles.discharge_id and self._roles.grid_export_id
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
        return bool(self._roles.charge_id and self._roles.discharge_id and self._roles.soc_id)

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
            state.bands,
            self._soc_limit(self._roles.min_soc_id),
            self._soc_limit(self._roles.max_soc_id),
        )

    def battery_capacity(self, state: BatteryState | None) -> CapacityResult | None:
        """The calculated battery capacity of ``state``: the mean of the rated capacities of the
        SoC bands inside the BMS's current minimum and maximum (a limit that has no number is
        no limit), weighted by their counted kWh moved; ``None`` while no band there has one
        (ADR-023 decision 15)."""
        if state is None:
            return None
        return capacity_result(
            state.capacity,
            self._soc_limit(self._roles.min_soc_id),
            self._soc_limit(self._roles.max_soc_id),
        )

    def _learned_resolution(self) -> Mapping[str, float]:
        """The resolution of the counters that the efficiency machine has learned (kWh), which
        the battery machine's crossings need for their purity rule."""
        state = self._efficiency_state
        return state.resolution if state is not None else {}

    def subscribe_soc_limits(self, cb: Callable[[], None]) -> Callable[[], None]:
        """Call ``cb`` when the min or max SoC sensor changes; a no-op without either."""
        entity_ids = [i for i in (self._roles.min_soc_id, self._roles.max_soc_id) if i]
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
        for entity_id in (self._roles.min_soc_id, self._roles.max_soc_id):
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
        return bool(self._roles.bms_input_ids)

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

    async def recover(self, now: datetime, again: bool = False) -> None:
        """Seed the estimates that are missing with the sensors' last recorded values.

        An estimate that a restore did not bring back (its state was lost to an empty
        rebuild, ADR-018 and ADR-023 decision 9) is still in the recorder, because
        the sensors are recorded. Looked for once per start and after a history rebuild, with
        the recalculation lock held; a recorder that has nothing leaves the sensors as they
        are, and a failure is logged and tried again at the next job.
        """
        if again:
            self._estimates_recovered = False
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

    async def update_standby(self, now: datetime) -> None:
        """Feed the standby machine and tell its sensor (ADR-018).

        Called with the recalculation lock held, after the recent recalculation
        wrote the statistics the machine reads. Does nothing without a BMS input or
        before the sensor restored. A failure is logged and never fails the slot
        job (ADR-000 §8): the state is left as it was, so the next job feeds the
        same slots again.
        """
        state = self._standby_state
        if state is None or not self._roles.bms_input_ids:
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

    async def burst_slots(self, now: datetime) -> frozenset[datetime] | None:
        """The heating-burst slots the standby machine keeps, its list filled first where it does
        not cover the history window (``async_fill_bursts``). ``None`` without a machine:
        the reader replays it then."""
        if self._standby_state is None or not self._roles.bms_input_ids:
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

    async def update_efficiency(self, now: datetime) -> None:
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

    async def update_battery(self, now: datetime) -> None:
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

    async def rebuild_standby(self) -> None:
        """Reset the standby machine and replay it over the history window (ADR-018).

        Called by the history recalculation's caller with the recalculation lock held, so
        the statistics it just rewrote are what is replayed. Does nothing without a BMS
        input or before the sensor restored. A failure is logged and the old state stays:
        it never fails the history recalculation (ADR-000 §8). A replay that counted nothing
        keeps the old estimate (ADR-018 Amendment 2026-11-29): the efficiency sensors wait
        for a standby value.
        """
        if self._standby_state is None or not self._roles.bms_input_ids:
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
        self._export.note("standby", rebuilt)
        rebuilt = drain_keep_estimate(rebuilt, self._standby_state)
        self._standby_state = rebuilt
        for cb in list(self._standby_subscribers):
            cb(rebuilt)

    async def rebuild_efficiency(self) -> None:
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
        self._export.note("efficiency", rebuilt)
        rebuilt = run_keep_estimates(rebuilt, self._efficiency_state)
        self._efficiency_state = rebuilt
        for cb in list(self._efficiency_subscribers):
            cb(rebuilt)

    async def rebuild_battery(self) -> None:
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
        self._export.note("battery", rebuilt)
        rebuilt = battery_keep_estimate(rebuilt, self._battery_state)
        self._battery_state = rebuilt
        for cb in list(self._battery_subscribers):
            cb(rebuilt)
