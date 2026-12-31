"""
History recalculation for Effy.

Uses a mix of the Home Assistant statistics API and raw state history to:
1. Get a 5-minute-resolution reading for every configured sensor —
   ``statistics_during_period``'s ``mean`` for MEASUREMENT/TOTAL-as-power
   sensors (gap-interpolated for *input* sensors, see point 4 below), or a
   trapezoidal-rule redistribution of raw state history for
   TOTAL_INCREASING/TOTAL-as-energy sensors (ADR-012,
   ``calculation.trapezoidal_slot_contributions`` — replaces ADR-009's
   neighbor-steal smoothing).
2. Apply the same loss-distribution algorithm as the live sensor
   (``distribute_loss`` from calculation.py — see ADR-001) — using the
   gap-interpolated series from point 4 for power-family inputs, not the
   raw gappy one.
3. Write back corrected statistics for all effy_* output sensors,
   **overwriting** any existing rows for the same slots (ADR-004): the
   post-waterfall "effective" value (input sensors only, as before), and,
   new in ADR-012, the raw pre-waterfall "derived power" for every
   energy-family sensor (inputs and outputs) as a separate `effy_*_power`
   statistic.
4. Bridge short (<= ``calculation.INTERPOLATION_MAX_GAP_SLOTS``) runs of
   missing slots in a power-family *input* sensor's ``mean`` via linear
   interpolation (``calculation.interpolate_slot_gaps``) before step 2
   runs, and separately expose that same interpolated series as its own
   `effy_*_smoothed` statistic — output sensors and energy-family sensors
   are unaffected (out of scope for this feature).
5. Write an explicit 0, not nothing, for a genuinely idle energy-family
   stretch — online-but-unchanging (e.g. an empty battery's 0 discharge,
   several zero-import days) or offline-then-recovered with a net-zero
   delta alike (ADR-013). The trapezoidal cap itself
   (``calculation.TRAPEZOID_MAX_MINUTES``) is 120 minutes, not 15
   (ADR-014 — 15 minutes was too tight for real low-resolution meters,
   producing a visibly oscillating derived-power curve). RECENT_RECALC_WINDOW
   (the slot-timer-driven "recent" recalc's own look-back) is deliberately
   small and, since ADR-014, deliberately decoupled from that cap — it
   controls how many slots get *rewritten* each cycle, not how far back
   raw history is read to correctly anchor them. A staged lookback
   (``_fetch_last_valid_state_before``, 30 min → 1 day → the full
   configured history range) finds the real pre-outage baseline on the
   rare occasions a cycle's own small window starts mid-outage, regardless
   of how far back that baseline is — staged specifically to bound cost
   when this fires for many sensors at once (e.g. right after a Home
   Assistant restart).

State-class handling (ADR-003)
-------------------------------
TOTAL_INCREASING  → energy-family; per-slot value from the trapezoidal
                    rule over raw state history (ADR-012), not the
                    statistics API's ``change`` field anymore.
TOTAL / MEASUREMENT → power-family; request ``mean`` from the statistics
                    API, gap-interpolated for input sensors (point 4
                    above), otherwise unchanged.

All sources are written back with both ``mean`` and ``state`` — the
latter is the same per-slot value (there is exactly one reading per
5-minute slot, so "last/only reading in the interval" and "mean of the
interval" coincide at short-term resolution). Filling ``state`` is
required for consumers that read the raw per-period value directly
instead of ``mean`` — e.g. the ``apexcharts-card`` frontend card renders
gaps for statistics rows where ``state`` is null, even when ``mean`` is
populated (see ADR-003 amendment below).

Units (ADR-002): statistic values are read and written in the sensor's
original unit (W, kW, Wh, kWh); normalization to W happens exactly once,
inside ``distribute_loss``.

----------------------------------------------------------------------------
WARNING – INTERNAL RECORDER API USAGE (ADR-003 5-minute requirement)
----------------------------------------------------------------------------
ADR-003 requires Effy to provide genuine 5-minute statistics in the
recorder for its `effy_*` sensors. Home Assistant's public, stable API
(`async_add_external_statistics` / `async_import_statistics`) can ONLY
write hourly long-term statistics – there is no public API to retroactively
write 5-minute short-term statistics (the `statistics_short_term` table).
Short-term statistics are normally produced exclusively by the recorder's
own periodic compiler, which always runs against "now", never against a
caller-supplied past timestamp, deriving them from real `states` rows for
that exact 5-minute window – not from arbitrary historical values supplied
by an integration.

To honour ADR-003 anyway, this module calls the recorder instance's own
``async_import_statistics(metadata, stats, table)`` method – a PUBLIC
``@callback`` on the ``Recorder`` class itself (see
``homeassistant/components/recorder/core.py``) – with
``table=StatisticsShortTerm`` instead of the hardcoded ``table=Statistics``
that the documented wrappers (`async_add_external_statistics` /
`async_import_statistics` module-level function) force. This method:

  - is called directly from the event loop (it is a ``@callback``, not a
    blocking function – calling it from a worker thread, e.g. via
    ``recorder.async_add_executor_job``, raises
    ``RuntimeError: Detected unsafe call not in recorder thread``, since
    `StatisticsMetaManager` asserts it is only ever touched from the
    recorder's own thread),
  - schedules an internal ``ImportStatisticsTask`` on the recorder's task
    queue, which the recorder thread processes asynchronously,
  - resolves/creates statistic metadata and performs a genuine
    update-or-insert per `(metadata_id, start)`, so re-running
    recalculation overwrites existing rows cleanly (ADR-004),
  - when writing to `StatisticsShortTerm`, also refreshes the recorder's
    internal `ShortTermStatisticsRunCache` so the live periodic compiler
    stays consistent with what we just wrote.

Because scheduling is fire-and-forget, this module calls
``await instance.async_block_till_done()`` after queuing all import tasks,
to ensure every task has actually been processed by the recorder thread
before returning a row count to the caller.

This still relies on ``table=StatisticsShortTerm`` being accepted by
``async_import_statistics`` / `ImportStatisticsTask`, which is an
implementation detail of internal recorder plumbing, not a documented,
versioned contract:

  - the ``table`` parameter and the existence of ``StatisticsShortTerm`` as
    an importable model are NOT guaranteed to keep their name, shape, or
    behaviour across HA core releases — a core update can silently break
    this module, requiring an update,
  - the public, documented wrappers (`async_add_external_statistics`,
    `async_import_statistics` at module level) deliberately hardcode
    ``table=Statistics`` and validate `source != DOMAIN`/`"recorder"` to
    prevent exactly this kind of direct short-term-table write; this
    module intentionally calls the lower-level, less-guarded method
    instead.

Two recorder tables are populated for every recalculated slot:

  - `statistics_short_term` (5-minute, ADR-003 requirement) – HA purges
    this table after the recorder's actually configured `purge_keep_days`
    (10 days by default, but read dynamically from `instance.keep_days`
    at runtime since users commonly change this setting), so only slots
    within that retention window are written here. Writing further back
    would be pointless: HA's own purge task deletes those rows again
    within hours of the next purge cycle regardless of what we write.
  - `statistics` (hourly, long-term, persists forever) – populated for the
    *entire* `max_history_days` window by averaging the 5-minute effective
    values per clock-hour, so historical data survives beyond the 10-day
    short-term retention window (e.g. for the Energy dashboard and
    long-range history graphs).
"""

from __future__ import annotations

import logging
from datetime import datetime

from homeassistant.components.recorder.db_schema import Statistics, StatisticsShortTerm

from ..cache import Cache
from ..calculation import (
    BatSlot,
    BatteryState,
    DrainPeak,
    DrainSeen,
    DrainState,
    IntegralStep,
    NoiseLevels,
    OUTAGE_BRIDGE,
    RunState,
    _parse_energy_state,
    battery_feed,
    combined_integral_rows,
    distribute_loss,
    effective_in_original_unit,
    integral_rows,
    interpolate_slot_gaps,
    run_feed,
    slot_energy_steps,
    trapezoidal_slot_contributions,
)
from ..inputs import bms_input_ids, pv_noise_deduction_on
from ..sensor_utils import RECORDER_SETTLE, settled_before
from ..storage import IntegralStat
from ..recorder_storage import RecorderStorage
from .ids import (
    _effy_entity_id,
    _effy_noise_deducted_entity_id,
    _effy_power_entity_id,
    _effy_smoothed_entity_id,
)
from .timings import (
    _NO_TIMINGS,
    _PhaseTimings,
    _environment_summary,
)
from ..recorder_storage import (
    _storage_or_default,
)
from .writer import (
    _PvDeltas,
    _active_export,
    _build_statistic_metadata,
    _count_hourly_left,
    _count_unchanged,
    _delta_series,
    _earliest_change,
    _mark_unchanged,
    _series_deltas,
    _write_and_forget,
)
from .common import (
    ExportHook,
    RECENT_RECALC_WINDOW,
    RECENT_REWRITE_MAX_LOOKBACK,
    _RecalcResult,
    _classify_sensors,
    _drop_open_slot,
    _last_slot_values,
    _levels_to_deduct,
    _readings_for_slot,
    _slot_floor,
    _stat_field_for,
    _unseen_settled_slots,
    create_storage,
    efficiency_rebuild_window,
    recent_trigger_since,
)
from .compute import (
    _RAW_HISTORY_BOUNDARY_MARGIN,
    _additional_series,
    _compute_effective_slots,
    _derived_rate_unit,
    _fetch_energy_raw_with_anchor,
    _household_consumption_series,
)
from .recalculate import (
    RECOVERABLE_ENTITY_IDS,
    _cache_counters,
    _note_cache_reads,
    _recalculate_history,
    _recalculate_recent,
    _run_export,
    async_probe_last_slot_ready,
    async_read_last_recorded_means,
    async_recalculate_history,
    async_recalculate_recent,
    async_rewrite_hourly,
)
from .integrals import (
    DeltaBase,
    _SERIES_START,
    _import_integral_series,
    _integral_statistics,
    _last_integral_row,
    _local_tz,
    _pv_delta_integral_id,
    async_derive_household_integrals,
    async_derive_pv_delta_integrals,
    async_read_delta_bases,
    async_rederive_pv_combined,
)
from .standby import (
    STANDBY_REPLAY_MAX,
    async_fill_bursts,
    async_read_drain_activity,
    async_read_drain_events,
    async_rebuild_standby,
    async_update_standby,
)
from .efficiency import (
    EFFICIENCY_CATCHUP_MAX,
    _slot_kwh,
    async_read_counter_resolution,
    async_read_efficiency_energy,
    async_rebuild_battery,
    async_rebuild_efficiency,
    async_update_battery,
    async_update_efficiency,
    battery_enabled,
    efficiency_enabled,
    efficiency_roles,
)
from .loss import (
    LOSS_CATCHUP_MAX,
    _read_fit_slots,
    _slot_watts,
    async_read_loss_pv,
    async_read_pv_scales,
    async_rebuild_loss,
    async_update_loss,
    loss_enabled,
)
from .noise import (
    _noise_deducted_series,
    _read_noise_silent_slots,
    async_learn_noise_levels,
    async_push_noise_deducted_history,
    async_read_offset_scoring_slots,
    async_update_noise_deducted,
)
from ..storage import StatRow

__all__ = [
    "Statistics",
    "StatisticsShortTerm",
    "datetime",
    "BatSlot",
    "BatteryState",
    "DrainPeak",
    "DrainSeen",
    "DrainState",
    "IntegralStep",
    "NoiseLevels",
    "OUTAGE_BRIDGE",
    "RunState",
    "_parse_energy_state",
    "battery_feed",
    "combined_integral_rows",
    "distribute_loss",
    "effective_in_original_unit",
    "integral_rows",
    "interpolate_slot_gaps",
    "run_feed",
    "slot_energy_steps",
    "trapezoidal_slot_contributions",
    "Cache",
    "IntegralStat",
    "RECORDER_SETTLE",
    "settled_before",
    "bms_input_ids",
    "pv_noise_deduction_on",
    "DeltaBase",
    "EFFICIENCY_CATCHUP_MAX",
    "ExportHook",
    "LOSS_CATCHUP_MAX",
    "RECENT_RECALC_WINDOW",
    "RECENT_REWRITE_MAX_LOOKBACK",
    "RECOVERABLE_ENTITY_IDS",
    "RecorderStorage",
    "STANDBY_REPLAY_MAX",
    "StatRow",
    "_LOGGER",
    "_NO_TIMINGS",
    "_PhaseTimings",
    "_PvDeltas",
    "_RAW_HISTORY_BOUNDARY_MARGIN",
    "_RecalcResult",
    "_SERIES_START",
    "_active_export",
    "_additional_series",
    "_build_statistic_metadata",
    "_cache_counters",
    "_classify_sensors",
    "_compute_effective_slots",
    "_count_hourly_left",
    "_count_unchanged",
    "_delta_series",
    "_derived_rate_unit",
    "_drop_open_slot",
    "_earliest_change",
    "_effy_entity_id",
    "_effy_noise_deducted_entity_id",
    "_effy_power_entity_id",
    "_effy_smoothed_entity_id",
    "_environment_summary",
    "_fetch_energy_raw_with_anchor",
    "_household_consumption_series",
    "_import_integral_series",
    "_integral_statistics",
    "_last_integral_row",
    "_last_slot_values",
    "_levels_to_deduct",
    "_local_tz",
    "_mark_unchanged",
    "_noise_deducted_series",
    "_note_cache_reads",
    "_pv_delta_integral_id",
    "_read_fit_slots",
    "_read_noise_silent_slots",
    "_readings_for_slot",
    "_recalculate_history",
    "_recalculate_recent",
    "_run_export",
    "_series_deltas",
    "_slot_floor",
    "_slot_kwh",
    "_slot_watts",
    "_stat_field_for",
    "_storage_or_default",
    "_unseen_settled_slots",
    "_write_and_forget",
    "async_derive_household_integrals",
    "async_derive_pv_delta_integrals",
    "async_fill_bursts",
    "async_learn_noise_levels",
    "async_probe_last_slot_ready",
    "async_push_noise_deducted_history",
    "async_read_counter_resolution",
    "async_read_delta_bases",
    "async_read_drain_activity",
    "async_read_drain_events",
    "async_read_efficiency_energy",
    "async_read_last_recorded_means",
    "async_read_loss_pv",
    "async_read_offset_scoring_slots",
    "async_read_pv_scales",
    "async_rebuild_battery",
    "async_rebuild_efficiency",
    "async_rebuild_loss",
    "async_rebuild_standby",
    "async_recalculate_history",
    "async_recalculate_recent",
    "async_rederive_pv_combined",
    "async_rewrite_hourly",
    "async_update_battery",
    "async_update_efficiency",
    "async_update_loss",
    "async_update_noise_deducted",
    "async_update_standby",
    "battery_enabled",
    "create_storage",
    "efficiency_enabled",
    "efficiency_rebuild_window",
    "efficiency_roles",
    "loss_enabled",
    "recent_trigger_since",
]

_LOGGER = logging.getLogger(__name__)
