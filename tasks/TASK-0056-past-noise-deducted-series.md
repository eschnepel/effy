# Task: The past noise-deducted series from the recorder's raw states

- **Status:** done (2026-12-17)
- **Capability:** CAP-16
- **Related ADRs:** \[ADR-030 (decisions 3, 7), ADR-024 (write only changed
  rows), ADR-025 (recorder read cache), ADR-012/013 (event-to-slot
  aggregation)\]
- **Dependencies:** [TASK-0055-live-noise-deducted-series-sensor]. Shares
  `history.py` and `coordinator.py`.
- **Gate:** ADR-030 accepted by the human on 2026-12-14. Gate 1 and Gate 2
  approved by the human on 2026-12-15 after review. Implemented 2026-12-17.

## Goal

The noise-deducted series has a history: Effy fills it from the raw states of
the PV sensor that the recorder still holds, once on a fresh install and on the
daily schedule of ADR-030 decision 3, without changing any stored effective row.

## Acceptance Criteria

- Given Effy's noise-deducted series already covers the whole configured history
  window, then Effy uses it and reads nothing more.
- Given it does not, then Effy reads the raw states of the PV sensor, gates and
  deducts every reading, aggregates them per slot time-weighted (states are
  change events) and pushes the 5-minute means as a one-time write; rows that
  are already stored and equal are not written again (ADR-024).
- Given a fresh install, then this discovery and write run once by themselves
  from whatever the recorder holds; until then a PV input without levels has its
  source reading as noise-deducted value.
- Given the switch off and fewer than the history days available, then the daily
  refit of TASK-0054 is followed by a push of the series for the whole available
  window, so the series stays consistent with the current levels; the push
  touches only `sensor.effy_<slug>_noise_deducted`.
- Given a window longer than the recorder's retention, then nothing before the
  retention is read and the smoothed series stand.
- Given a push, then stored effective rows, Loss, PV share and every other
  series are unchanged; they change only on Re-calculate History.
- Given the replayed curated fixture, then the slot means of the series equal
  what the live code of TASK-0055 gives for the same readings.

## Definition of Done

- Tests green (replay and unit) · `ruff format` clean · `mypy` and `ruff check`
  show no new finding
- No new external dependencies
