"""Constants for the Effy integration."""

from .calculation import (
    NOISE_DEFAULT_PERCENTILE,
    OFFSET_SCORE_ALL_SLOTS,
    OFFSET_SCORE_DEFAULT,
    OFFSET_SCORE_PV_SLOTS,
    OFFSET_SCORE_VARIANTS,
    OFFSET_SEARCH_ALGORITHMS,
    OFFSET_SEARCH_DEFAULT,
    OFFSET_SEARCH_TWO_BEST,
    OFFSET_SEARCH_WIDER_GAP,
)
from .effy_exports import (
    EFFY_HOUSEHOLD_CONSUMPTION_ENTITY_ID,
    EFFY_HOUSEHOLD_CONSUMPTION_TODAY_ENTITY_ID,
    EFFY_HOUSEHOLD_CONSUMPTION_TOTAL_ENTITY_ID,
    EFFY_PV_ENERGY_TODAY_ENTITY_ID,
    EFFY_PV_ENERGY_TOTAL_ENTITY_ID,
    EFFY_PV_SHARE_ENTITY_ID,
    EFFY_PV_SUM_ENTITY_ID,
)

DOMAIN = "effy"

# Inputs and outputs are configured by role. PV inputs are a list (ADR-019); the
# four BMS counters are one optional sensor each (ADR-023 decision 1): grid import
# and discharge are BMS inputs, charge and grid export are BMS outputs. The
# waterfall (ADR-001) still sees one mixed pool of inputs and the outputs; the role
# matters to the standby power sensor (ADR-018) and the efficiency sensors
# (ADR-023). The old ``bms_input_sensors`` / ``output_sensors`` keys are read nowhere
# (no migration, ADR-023 decision 1); the pre-ADR-019 key survives only as the
# migration literal in inputs.py.
CONF_PV_INPUT_SENSORS = "pv_input_sensors"
CONF_GRID_IMPORT_SENSOR = "grid_import_sensor"
CONF_DISCHARGE_SENSOR = "discharge_sensor"
CONF_CHARGE_SENSOR = "charge_sensor"
CONF_GRID_EXPORT_SENSOR = "grid_export_sensor"
CONF_MAX_HISTORY_DAYS = "max_history_days"

# The EPS/UPS port of the inverter (ADR-026): one optional signed power sensor, positive while
# energy leaves through the port, negative while it enters (another inverter feeds it). Neither
# a PV input nor a BMS counter; per slot it is split into an EPS output and an EPS input.
CONF_EPS_SENSOR = "eps_sensor"

# The battery efficiency's own option (ADR-023 decision 1), optional: the state of charge. It is
# neither an input nor an output of the waterfall; it exists only to measure the battery's own
# efficiency.
CONF_SOC_SENSOR = "soc_sensor"
# The BMS's own minimum and maximum state of charge, two optional sensors (in points, like the SoC
# sensor): the global battery efficiency only counts the SoC bands inside this range.
CONF_MIN_SOC_SENSOR = "min_soc_sensor"
CONF_MAX_SOC_SENSOR = "max_soc_sensor"
# The BMS's installed capacity (any unit): only its changes are used, to adjust the calculated
# battery capacity on a stack change (ADR-023 decision 15).
CONF_INSTALLED_CAPACITY_SENSOR = "installed_capacity_sensor"

# The additional sensors (ADR-028): an optional list of any sensor that is neither an input, an
# output, the EPS sensor nor the state of charge. Each gets the series an input gets
# before the loss is distributed (a derived power series for an energy-family sensor, a smoothed
# series for a power-family one) and takes part in no formula.
CONF_ADDITIONAL_SENSORS = "additional_sensors"
# Their unit is not restricted (ADR-028 amendment 2026-12-09): the series is meant for the
# correlation analysis of any sensor. Only these four are power or energy units that Effy converts.
POWER_FAMILY_UNITS = ("W", "kW", "Wh", "kWh")
# The unique ID of an additional sensor's Effy entity is ``<entry_id>_additional-<slug>_power`` (or
# ``_smoothed``). The hyphen cannot be part of a slug, so no input's entity can have such an ID,
# and the registry cleanup of a sensor taken out of the list finds exactly the additional ones.
ADDITIONAL_UNIQUE_ID_MARKER = "additional-"

# The household meter (ADR-029 decision 1, TASK-0048): the meter at the house's grid connection, a
# different measuring point from the battery system's grid import and export counters. Two
# optional pickers, the household import and the household export (a household export needs a
# household import). Each gets the series an input gets before the loss is distributed and takes
# part in no formula; TASK-0049 reads the series for the household consumption.
CONF_HOUSEHOLD_IMPORT_SENSOR = "household_import_sensor"
CONF_HOUSEHOLD_EXPORT_SENSOR = "household_export_sensor"
# Their unit, if they report one, is one of these (ADR-002, ADR-029 decision 1).
HOUSEHOLD_UNITS = POWER_FAMILY_UNITS
# The unique ID of a household sensor's Effy entity is ``<entry_id>_household-<slug>_power`` (or
# ``_smoothed``). Like ``additional-`` the hyphen cannot be part of a slug, so the registry cleanup
# of a sensor taken out of the options finds exactly the household entities and never an input's
# or an additional sensor's.
HOUSEHOLD_UNIQUE_ID_MARKER = "household-"

# Write a debug export file with every history recalculation of the button (TASK-0037,
# ADR-025 Amendment 2026-11-03). Off unless set.
CONF_DEBUG_EXPORT = "debug_export"
# The formula signature (ADR-027 decision 6, TASK-0045e) is kept in the entry's *data*, not its
# options: storing it reloads nothing.
CONF_FORMULA_SIGNATURE = "formula_signature"

DEFAULT_MAX_HISTORY_DAYS = 28

# The noise switch (ADR-030 decision 8, TASK-0053): one switch for the whole of Effy, "raw or
# noise-deducted", off by default, and the noise level offset percentile ``d`` (decision 2), a
# whole number from 0 to 100, default 20. Neither is part of the formula signature (ADR-027): the
# levels freeze at the switch and the history changes only on Re-calculate History.
CONF_PV_NOISE_DEDUCTION = "pv_noise_deduction"
CONF_NOISE_OFFSET_PERCENTILE = "noise_offset_percentile"
DEFAULT_PV_NOISE_DEDUCTION = False
DEFAULT_NOISE_OFFSET_PERCENTILE = int(NOISE_DEFAULT_PERCENTILE)
# How Effy searches the offset percentile candidates it scores each day (ADR-030 decision 6,
# Amendment 2026-12-18, TASK-0063): "wider_gap" (default) or "two_best". Advice only: it changes
# which candidates are scored and reported, never a level, a series or the formula signature.
CONF_NOISE_OFFSET_SEARCH = "noise_offset_search"
NOISE_OFFSET_SEARCH_WIDER_GAP = OFFSET_SEARCH_WIDER_GAP
NOISE_OFFSET_SEARCH_TWO_BEST = OFFSET_SEARCH_TWO_BEST
NOISE_OFFSET_SEARCH_CHOICES = OFFSET_SEARCH_ALGORITHMS
DEFAULT_NOISE_OFFSET_SEARCH = OFFSET_SEARCH_DEFAULT
# Which slots that scoring fits and measures on (Amendment 2026-12-19): "pv_slots" (default,
# variant B: slots with a PV reading and no BMS input flow) or "all_slots" (variant A: every slot
# with a PV reading or a BMS input). Advice only, like the search.
CONF_NOISE_OFFSET_SCORE = "noise_offset_score"
NOISE_OFFSET_SCORE_PV_SLOTS = OFFSET_SCORE_PV_SLOTS
NOISE_OFFSET_SCORE_ALL_SLOTS = OFFSET_SCORE_ALL_SLOTS
NOISE_OFFSET_SCORE_CHOICES = OFFSET_SCORE_VARIANTS
DEFAULT_NOISE_OFFSET_SCORE = OFFSET_SCORE_DEFAULT
# The learned noise levels (ADR-030 decisions 2, 3, TASK-0054) are kept per config entry in its
# *data*, like the formula signature: storing them reloads nothing.
CONF_NOISE_LEVELS = "noise_levels"
# The EPS sensor reports power in one of these units, any other is an error (ADR-026 decision 1).
EPS_UNITS = ("W", "kW")

# The PV combined series (ADR-027 decision 1, TASK-0045a): the effective values of all PV
# inputs added up per slot, in W. Its statistic ID is the entity ID of the sensor "Effective PV
# Sum now"; the series is written into ``per_sensor`` like any effective series. Published
# (TASK-0045f); the entity ID is a symbol of ``effy_exports.py``.
PV_SUM_ENTITY_ID = EFFY_PV_SUM_ENTITY_ID
PV_SUM_UNIQUE_ID_SUFFIX = "effective_pv_sum_now"
PV_SUM_TRANSLATION_KEY = "effective_pv_sum_now"

# The household consumption series (ADR-029 decision 3, TASK-0049): per slot, in W,
# ``max(0, hi - he + system export + EPS output - system import)`` from the series before the
# loss. Its statistic ID is the entity ID of the sensor "Household consumption now"; written into
# ``per_sensor`` like the PV sum. It exists while a household import is configured. Published
# (TASK-0045f); the entity ID is a symbol of ``effy_exports.py``.
HOUSEHOLD_CONSUMPTION_ENTITY_ID = EFFY_HOUSEHOLD_CONSUMPTION_ENTITY_ID
HOUSEHOLD_CONSUMPTION_UNIQUE_ID_SUFFIX = "household_consumption_now"
HOUSEHOLD_CONSUMPTION_TRANSLATION_KEY = "household_consumption_now"

# The household consumption energy sensors (ADR-029 decision 5, TASK-0050): the delta mechanism of
# ADR-027 on the consumption power series. ``today`` has a ``last_reset`` at local midnight,
# ``total`` none; both kWh, state class ``total``. They exist while a household import is
# configured. Published (TASK-0045f); the entity IDs are symbols of ``effy_exports.py``.
HOUSEHOLD_CONSUMPTION_TODAY_ENTITY_ID = EFFY_HOUSEHOLD_CONSUMPTION_TODAY_ENTITY_ID
HOUSEHOLD_CONSUMPTION_TOTAL_ENTITY_ID = EFFY_HOUSEHOLD_CONSUMPTION_TOTAL_ENTITY_ID
HOUSEHOLD_CONSUMPTION_TODAY_UNIQUE_ID_SUFFIX = "household_consumption_today"
HOUSEHOLD_CONSUMPTION_TOTAL_UNIQUE_ID_SUFFIX = "household_consumption_total"
HOUSEHOLD_CONSUMPTION_TODAY_TRANSLATION_KEY = "household_consumption_today"
HOUSEHOLD_CONSUMPTION_TOTAL_TRANSLATION_KEY = "household_consumption_total"

# The PV share series (ADR-027 amendment 2026-11-09, TASK-0046): per slot the percentage of the
# effective inputs that PV and the EPS input make up, 0..100. Its statistic ID is the entity ID of
# the sensor "PV share now"; written into ``per_sensor`` like any effective series, with the
# slot's denominator as the weight of the hourly row. Published (TASK-0045f); the entity ID is
# a symbol of ``effy_exports.py``.
PV_SHARE_ENTITY_ID = EFFY_PV_SHARE_ENTITY_ID
PV_SHARE_UNIQUE_ID_SUFFIX = "pv_share_now"
PV_SHARE_TRANSLATION_KEY = "pv_share_now"

# The noise-deducted series of a PV input (ADR-030 decision 7, TASK-0055): ``sensor.effy_<slug>_
# noise_deducted``, the raw readings gated by the noise level gate and deducted by the noise level
# offset, aggregated per slot by Effy itself, whatever the noise switch says. Published.
NOISE_DEDUCTED_SUFFIX = "_noise_deducted"
NOISE_DEDUCTED_TRANSLATION_KEY = "pv_noise_deducted"

# The PV delta integrals (ADR-027 decision 3, TASK-0045c): a per-input one,
# ``sensor.effy_<slug>_delta_integral_today``, and the combined *today* and *total* ones.
# The combined IDs read ``deltasum`` so that no slug can make a per-input ID equal to one
# of them (ADR-027 Amendment 2026-11-10). They are published (TASK-0045f) as PV energy sensors;
# the two combined entity IDs are symbols of ``effy_exports.py``, like every fixed ID.
PV_DELTA_INTEGRAL_TODAY_SUFFIX = "_delta_integral_today"
PV_DELTA_TODAY_ENTITY_ID = EFFY_PV_ENERGY_TODAY_ENTITY_ID
PV_DELTA_TOTAL_ENTITY_ID = EFFY_PV_ENERGY_TOTAL_ENTITY_ID
# The unique IDs (``<entry_id>_…``) follow the entity IDs, ``deltasum`` included: a per-input
# unique ID ``<entry_id>_<slug>_delta_integral_today`` of a source named ``pv`` would otherwise
# be the combined one's. The translation keys name the three kinds of sensor (TASK-0045d).
PV_DELTA_TODAY_UNIQUE_ID_SUFFIX = "pv_deltasum_integral_today"
PV_DELTA_TOTAL_UNIQUE_ID_SUFFIX = "pv_deltasum_integral_total"
PV_DELTA_INPUT_TRANSLATION_KEY = "pv_input_delta_integral_today"
PV_DELTA_TODAY_TRANSLATION_KEY = "pv_delta_integral_today"
PV_DELTA_TOTAL_TRANSLATION_KEY = "pv_delta_integral_total"

# The published contract (schema version, aggregations, entity IDs, keys) lives in
# effy_exports.py, a standalone file other projects copy (ADR-021 Amendment 2026-10-23).

# The unique ID suffix and the translation key of the four efficiency sensors (ADR-023). They
# were the published ``series`` values until ADR-029 renamed these (``charge`` ...); a unique ID
# must not change with that, so they are spelled out here.
CHARGE_EFFICIENCY_KEY = "charge_efficiency"
DISCHARGE_EFFICIENCY_KEY = "discharge_efficiency"
BATTERY_EFFICIENCY_KEY = "battery_efficiency"
# The calculated battery capacity (ADR-023 decision 15): the unique ID suffix and translation key.
BATTERY_CAPACITY_KEY = "battery_capacity_calculated"
ROUNDTRIP_EFFICIENCY_KEY = "roundtrip_efficiency"
# The loss fit diagnostic sensor (ADR-030 decision 5): the unique ID suffix and translation key.
LOSS_FIT_KEY = "loss_fit"
