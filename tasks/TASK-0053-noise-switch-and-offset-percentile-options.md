# Task: The noise switch and the offset percentile in the options flow

- **Status:** done (2026-12-15; implemented inline)
- **Capability:** CAP-16
- **Related ADRs:** \[ADR-030 (decisions 2, 8), ADR-027 (saving starts no
  recalculation)\]
- **Dependencies:** none. Shares `config_flow.py`, `inputs.py`, `const.py`, the
  translations and `README.md` with the other option tasks.
- **Gate:** ADR-030 accepted by the human on 2026-12-14. Gate 1 and Gate 2
  approved by the human on 2026-12-15 after review. Implemented 2026-12-15.

## Goal

The human can turn the noise-deducted PV on for the whole of Effy (working name
"raw or noise-deducted") and set the offset percentile `d`, both in the options
flow of the config entry (`EffyOptionsFlow`). The switch is **off by default**,
and with it off nothing existing changes. The options only exist and are read
here; nothing consumes them yet.

## Acceptance Criteria

- Given the options flow, then it offers the switch (default off) and the offset
  percentile `d` (default 20, a whole number from 0 to 100), next to the other
  options, in English and German, with a README row for each.
- Given an entry saved before this task, then it reads as switch off and `d` =
  20 without migration.
- Given the options saved with either value changed, then no recalculation
  starts (ADR-027), and the formula signature of ADR-027 is unchanged by them. ◇
  Lead formalization: the switch and `d` are not part of the signature, because
  the levels freeze at the switch (ADR-030 decision 3) and the history changes
  only on Re-calculate History.
- Given the switch off, then every existing test passes unchanged and no
  existing series, entity or published value differs.
- Given `d` outside 0 to 100, then the flow refuses it with a field error.

## Definition of Done

- Tests green · `ruff format` clean · `mypy` and `ruff check` show no new
  finding
- README and translations (en, de) updated
- No new external dependencies
