"""Entity IDs of the series Effy writes."""

from __future__ import annotations
from homeassistant.util import slugify
from ..const import (
    NOISE_DEDUCTED_SUFFIX,
)


def _effy_entity_id(source_entity_id: str) -> str:
    """Return the effy_* entity_id for a given input sensor (mirrors sensor.py)."""
    slug = slugify(source_entity_id.split(".")[-1])
    return f"sensor.effy_{slug}"


def _effy_power_entity_id(source_entity_id: str) -> str:
    """Return the effy_*_power entity_id for an energy-family sensor (ADR-012).

    Mirrors _effy_entity_id / sensor.py's slug derivation, with a "_power"
    suffix — this is the raw, pre-loss-distribution trapezoidal power
    derived from a TOTAL_INCREASING/energy source, distinct from the
    "effective" (post-waterfall) sensor _effy_entity_id names.
    """
    slug = slugify(source_entity_id.split(".")[-1])
    return f"sensor.effy_{slug}_power"


def _effy_smoothed_entity_id(source_entity_id: str) -> str:
    """Return the effy_*_smoothed entity_id for a power-family INPUT sensor.

    Mirrors _effy_entity_id / _effy_power_entity_id's slug derivation, with
    a "_smoothed" suffix — the gap-interpolated (interpolate_slot_gaps)
    series for a MEASUREMENT/TOTAL-as-power *input* sensor.
    """
    slug = slugify(source_entity_id.split(".")[-1])
    return f"sensor.effy_{slug}_smoothed"


def _effy_noise_deducted_entity_id(source_entity_id: str) -> str:
    """Return the effy_*_noise_deducted entity_id for a PV input (ADR-030 decision 7).

    Mirrors _effy_smoothed_entity_id's slug derivation, with a "_noise_deducted" suffix.
    """
    slug = slugify(source_entity_id.split(".")[-1])
    return f"sensor.effy_{slug}{NOISE_DEDUCTED_SUFFIX}"
