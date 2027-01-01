"""The input sensors by role (ADR-019), read once from the options."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ..inputs import (
    additional_ids,
    all_input_ids,
    bms_input_ids,
    charge_id,
    discharge_id,
    eps_id,
    grid_export_id,
    grid_import_id,
    household_export_id,
    household_import_id,
    max_soc_id,
    min_soc_id,
    output_ids,
    pv_input_ids,
    soc_id,
)


@dataclass
class Roles:
    """Which entity fills which role; ``None`` when a role is unset."""

    pv_input_ids: list[str]
    bms_input_ids: list[str]
    input_ids: list[str]
    output_ids: list[str]
    additional_ids: list[str]
    grid_import_id: str | None
    discharge_id: str | None
    charge_id: str | None
    grid_export_id: str | None
    eps_id: str | None
    household_import_id: str | None
    household_export_id: str | None
    soc_id: str | None
    min_soc_id: str | None
    max_soc_id: str | None

    @classmethod
    def of(cls, options: Mapping[str, Any]) -> Roles:
        return cls(
            pv_input_ids=pv_input_ids(options),
            bms_input_ids=bms_input_ids(options),
            input_ids=all_input_ids(options),
            output_ids=output_ids(options),
            additional_ids=additional_ids(options),
            grid_import_id=grid_import_id(options),
            discharge_id=discharge_id(options),
            charge_id=charge_id(options),
            grid_export_id=grid_export_id(options),
            eps_id=eps_id(options),
            household_import_id=household_import_id(options),
            household_export_id=household_export_id(options),
            soc_id=soc_id(options),
            min_soc_id=min_soc_id(options),
            max_soc_id=max_soc_id(options),
        )
