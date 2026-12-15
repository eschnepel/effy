# Task: Re-calculate History with the switch on

- **Status:** todo — Gate 2 approved
- **Capability:** CAP-16
- **Related ADRs:** \[ADR-030 (decisions 3, 8, 9), ADR-024 (write only changed
  rows), ADR-027 (PV delta of a run, derivation, hand-over)\]
- **Dependencies:** [TASK-0057-switch-on-waterfall-reads-noise-deducted]. Shares
  `history.py`, `coordinator.py` and `button.py`.
- **Gate:** ADR-030 accepted by the human on 2026-12-14. Gate 1 and Gate 2
  approved by the human on 2026-12-15 after review. Not started.

## Goal

The Re-calculate History button is the one moment the noise levels change once
the switch is on, and the one moment the stored slots follow the switch. The run
books the difference once, as a negative step in the PV delta integrals. Not
pressing the button leaves the history as it is.

## Acceptance Criteria

- Given the button pressed, then the levels of every PV input are recalculated
  from the window available, with the switch on or off, and the new levels are
  stored per config entry.
- Given the switch on and the button pressed, then stored slots are rewritten
  noise-deducted; each PV delta is computed from the old stored values (ADR-027
  decision 1) and the difference is booked once, a negative step in the PV delta
  integrals.
- Given the switch on and the button not pressed, then the stored history does
  not change.
- Given the switch saved in the options, then no recalculation starts (ADR-027).
- Given the switch off and the button pressed, then the run is today's run,
  except that the levels are recalculated; no stored effective row differs.
- Given a recalculation with the switch on, then rows that are unchanged are not
  written again (ADR-024) and `recalculated_from` is the earliest change.

## Definition of Done

- Tests green (replay with a stored history of the switch off, then the button
  with it on) · `ruff format` clean · `mypy` and `ruff check` show no new
  finding
- README updated where the button is described
- No new external dependencies
