"""The loss fit: its state and store, what is published and the offset scoring."""

from __future__ import annotations
import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from functools import partial
from typing import Any
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from ..calculation import (
    DrainState,
    EfficiencyReading,
    LossFit,
    LossState,
    LossPublished,
    RunState,
    efficiency_reading,
    loss_keep_state,
    loss_pinned_fit,
    loss_published,
    loss_state_is_joint,
    noise_offset_published,
    loss_restore_data,
    loss_state_from_restore,
    NoiseLearned,
    OffsetScoreSlot,
)
from ..const import (
    DOMAIN,
)
from ..inputs import (
    noise_offset_percentile,
    noise_offset_score,
    noise_offset_search,
    pv_noise_deduction_on,
)
from ..history import (
    _local_tz,
    async_read_offset_scoring_slots,
    async_read_pv_scales,
    async_rebuild_loss,
    async_update_loss,
)
from .roles import (
    Roles,
)
from .estimates import (
    Estimates,
)

_LOGGER = logging.getLogger(__package__)  # one logger name for the whole package

LossCallback = Callable[[LossPublished], None]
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


class Loss:
    """The loss fit: its state and store, what is published and the offset scoring."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        *,
        roles: Roles,
        storage: Any,
        now: Callable[[], datetime],
        estimates: Estimates,
        learned: Callable[[], NoiseLearned],
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._roles = roles
        self._storage = storage
        self._now = now
        self._estimates = estimates
        self._learned = learned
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

    @property
    def _noise(self) -> NoiseLearned:
        """The noise levels, read from their owner."""
        return self._learned()

    @property
    def _standby_state(self) -> DrainState | None:
        return self._estimates.standby_state

    @property
    def _efficiency_state(self) -> RunState | None:
        return self._estimates.efficiency_state

    def levels_changed(self) -> None:
        """The noise levels were learned again: publish the fit and score the offsets anew."""
        self._loss_publish_due = True
        self._offsets.due = True

    @property
    def loss_state(self) -> LossState | None:
        """The loss fit's state, ``None`` until the first slot job or rebuild loaded it
        (ADR-030 decision 5)."""
        return self._loss_state

    async def async_load_loss_state(self) -> None:
        """Load the loss fit before the sensors are added: with the PV noise switch on the
        efficiency sensors read its pinned factors at their first value (ADR-030 Amendment
        2026-12-21), and would show the measured one until the first slot job."""
        if self._roles.bms_input_ids:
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
        if pinned != before and pv_noise_deduction_on(self._entry.options):
            self._estimates.notify_efficiency()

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
            (self._roles.grid_import_id, self._roles.charge_id)
            if charging
            else (self._roles.discharge_id, self._roles.grid_export_id)
        )
        return efficiency_reading(
            estimate, self._loss_pinned, path, pv_noise_deduction_on(self._entry.options)
        )

    async def update(self, now: datetime) -> None:
        """Feed the loss fit the slots it has not seen (ADR-030 decision 5).

        Called with the recalculation lock held, after the standby and the noise levels: the
        fit measures and changes no value, whatever the switch says. Does nothing without a BMS
        input or before the standby machine restored (its bursts are what the fit leaves out).
        A failure is logged and never fails the slot job (ADR-000 §8): the state is left as it
        was, so the next job feeds the same slots again.
        """
        standby = self._standby_state
        if standby is None or not self._roles.bms_input_ids:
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
        outputs = [eid for eid in (self._roles.charge_id, self._roles.grid_export_id) if eid]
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

    async def update_offset_scores(self, now: datetime) -> None:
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
        if not self._roles.pv_input_ids or not self._roles.bms_input_ids:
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
                bursts=await self._estimates.burst_slots(now),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Effy: reading the slots to score the offset percentile failed")
            return
        scoring.request = _OffsetRequest(slots, algorithm, in_use, today.isoformat(), variant)

    async def score_offsets(self) -> None:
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

    async def rebuild(self) -> None:
        """Reset the loss fit and replay it over the history window (ADR-030 decision 5).

        Called by the history recalculation's caller with the recalculation lock held, after
        the standby rebuild (whose bursts it leaves out): the statistics the recalculation
        rewrote are what is replayed. A replay with nothing to fit keeps the old state. A
        failure is logged and the old state stays: it never fails the history recalculation
        (ADR-000 §8).
        """
        standby = self._standby_state
        if standby is None or not self._roles.bms_input_ids:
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
