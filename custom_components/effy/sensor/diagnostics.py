"""The recalculated-from and loss fit sensors."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.restore_state import RestoreEntity
from ..calculation import (
    LossPublished,
)
from ..catalog import (
    base_attributes,
    describe_loss_fit,
    published_attributes,
)
from ..const import (
    LOSS_FIT_KEY,
)
from ..coordinator import EffyCoordinator
from ..effy_exports import (
    EFFY_ATTR_MAX_HISTORY_DAYS,
    EFFY_ATTR_RESTORED_AS_OF,
    EFFY_ATTR_RESTORED_AT,
    EFFY_ATTR_SCHEMA_VERSION,
    EFFY_ATTR_SENSORS,
    EFFY_ATTR_SOURCES,
    EFFY_LOSS_FIT_ENTITY_ID,
    EFFY_RECALCULATED_FROM_ENTITY_ID,
)
from .base import (
    EffyEntity,
    _NO_STATE,
    _max_history_days,
)


def _utcnow() -> datetime:
    """The restoration time; a module function so a test can fix it."""
    return datetime.now(UTC)


def _loss_fit_unique_id(entry: ConfigEntry) -> str:
    return f"{entry.entry_id}_{LOSS_FIT_KEY}"


class EffyRecalculatedFromSensor(EffyEntity, RestoreEntity):  # type: ignore[misc]
    """Global timestamp of the earliest slot touched by the most recent
    recalculation (ADR-012), and the place where Effy publishes its
    configuration for other integrations (ADR-021).

    Unlike EffySensor/EffyDerivedPowerSensor, this one *is* live-updated
    even with the live path off: it subscribes to the coordinator's
    ``subscribe_recalculated_from`` channel, which both recalculation entry
    points (the slot job and the manual history rewrite) push to as their
    **closing step**, after their statistics and states are final. One per
    config entry — not tied to any single source sensor.

    Attributes (ADR-021): ``schema_version``, ``max_history_days`` and the
    ``sensors`` list of the registered Effy sensors, refreshed only in the
    closing step. ``force_update`` makes every closing step fire a
    ``state_changed`` event, even for an equal timestamp and equal attributes.
    After a reboot the state and the attributes come back as they were, marked
    by ``restored_as_of`` and ``restored_at`` until the next closing step.
    """

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_force_update = True
    _attr_name = "Recalculated from"

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: EffyCoordinator,
    ) -> None:
        super().__init__()
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._attr_unique_id = f"{entry.entry_id}_recalculated_from"
        self._attr_native_value: datetime | None = None
        # Until the first closing step (or a restore) ``sensors`` is absent: a
        # consumer reads that as "not ready yet" (ADR-021 §6).
        self._attrs: dict[str, Any] = base_attributes(_max_history_days(entry))
        self._fixed_entity_id = EFFY_RECALCULATED_FROM_ENTITY_ID

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self._attrs

    async def _async_attach(self) -> None:
        """Restore the last state, then subscribe to the closing-step channel.

        Restoring comes first, so a push can never be overwritten by it. If a
        recalculation already finished before this entity was added (shortly
        after a restart, while platform setup is still in progress), only the
        timestamp is taken over: the descriptors of the other sensors may not be
        registered yet, so the restored attributes stay until the next closing
        step writes the complete list.
        """
        await self._async_restore()
        self._release_on_removal(
            self._coordinator.subscribe_recalculated_from(self._on_recalculated_from)
        )
        if self._coordinator.recalculated_from is not None:
            self._attr_native_value = self._coordinator.recalculated_from

    async def _async_restore(self) -> None:
        """Take over the previous state and attributes, marked as restored (ADR-021 §6).

        Everything is restored as it was, ``sensors`` included. A previous state
        without usable attributes (the first start after the upgrade) keeps the
        current scalars and has no ``sensors``. ``restored_as_of`` is the previous
        state's own ``restored_as_of`` if it carried one, else its ``last_updated``.
        No usable previous state (``unknown``, ``unavailable``, absent, not a
        timestamp) restores nothing.
        """
        last = await self.async_get_last_state()
        if last is None or last.state in _NO_STATE:
            return
        try:
            restored = datetime.fromisoformat(last.state)
        except ValueError:
            return
        attrs = self._attrs
        schema_version = last.attributes.get(EFFY_ATTR_SCHEMA_VERSION)
        if isinstance(schema_version, int) and not isinstance(schema_version, bool):
            attrs[EFFY_ATTR_SCHEMA_VERSION] = schema_version
        max_history_days = last.attributes.get(EFFY_ATTR_MAX_HISTORY_DAYS)
        if isinstance(max_history_days, int) and not isinstance(max_history_days, bool):
            attrs[EFFY_ATTR_MAX_HISTORY_DAYS] = max_history_days
        # A set stored before version 2 comes back as it was (its flat list of sensors, no
        # ``sources``); the next closing step writes the version 2 shapes (ADR-021 section 6).
        sensors = last.attributes.get(EFFY_ATTR_SENSORS)
        if isinstance(sensors, list) and all(isinstance(s, dict) for s in sensors):
            attrs[EFFY_ATTR_SENSORS] = [dict(s) for s in sensors]
        sources = last.attributes.get(EFFY_ATTR_SOURCES)
        if isinstance(sources, dict) and all(
            isinstance(k, str) and isinstance(v, list) and all(isinstance(i, str) for i in v)
            for k, v in sources.items()
        ):
            attrs[EFFY_ATTR_SOURCES] = {k: list(v) for k, v in sources.items()}
        # The data age: a state restored twice (a second reboot before any closing step)
        # still says when the data was last written for real, not when it was restored.
        as_of = last.attributes.get(EFFY_ATTR_RESTORED_AS_OF)
        attrs[EFFY_ATTR_RESTORED_AS_OF] = (
            as_of if isinstance(as_of, str) else last.last_updated.isoformat()
        )
        attrs[EFFY_ATTR_RESTORED_AT] = _utcnow().isoformat()
        self._attr_native_value = restored

    @callback  # type: ignore[untyped-decorator]
    def _on_recalculated_from(self, ts: datetime) -> None:
        """The closing step of a recalculation: new state, fresh attributes, no
        ``restored_*`` (ADR-021 §4)."""
        self._attr_native_value = ts
        self._attrs = published_attributes(
            self._coordinator.published_descriptors(), _max_history_days(self._entry)
        )
        self.async_write_ha_state()


class EffyLossFitSensor(EffyEntity):
    """The loss fit diagnostic sensor (ADR-030 decision 5, TASK-0062).

    The state is the number of elements (inputs and outputs) with a fit; the attributes hold,
    per input, ``a``, ``c``, the slots it rests on, the interval of each and whether it sits at
    its bound, per output the same for ``a``, and for a PV string its noise level gate and
    offset and the histogram the gate was read from. The coordinator computes it, on the
    schedule of the noise levels (decision 3); the sensor only shows the last publication,
    which it takes from the coordinator when it is added. The fit is never applied to a value.
    It is unavailable until the first publication, and recorded like the other Effy sensors.
    """

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_translation_key = LOSS_FIT_KEY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: EffyCoordinator,
    ) -> None:
        super().__init__()
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._published: LossPublished | None = None
        self._fixed_entity_id = EFFY_LOSS_FIT_ENTITY_ID

    @property
    def unique_id(self) -> str:
        return _loss_fit_unique_id(self._entry)

    @property
    def available(self) -> bool:
        return self._published is not None

    @property
    def native_value(self) -> int | None:
        return None if self._published is None else self._published.count

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        return None if self._published is None else dict(self._published.attributes)

    async def _async_attach(self) -> None:
        self._published = self._coordinator.loss_published
        self._release_on_removal(self._coordinator.subscribe_loss(self._on_loss))
        self._release_on_removal(
            self._coordinator.register_published(describe_loss_fit(self.entity_id))
        )

    @callback  # type: ignore[untyped-decorator]
    def _on_loss(self, published: LossPublished) -> None:
        self._published = published
        self.async_write_ha_state()
