# Task: Feed the loss fit from the recorder, restore it and rebuild it with the history

- **Status:** todo — Gate 2 approved
- **Capability:** CAP-16
- **Related ADRs:** \[ADR-030 (decisions 3, 5), ADR-018 (standby, drain
  intervals, `DRAIN_PLAUSIBLE_BAND`), ADR-023 (feed and restore, decisions 7 and
  9), ADR-025\]
- **Dependencies:** \[TASK-0060-loss-fit-pure-solver,
  TASK-0054-learn-and-keep-noise-levels\]. Shares `coordinator.py`, `history.py`
  and `storage.py`.
- **Gate:** ADR-030 accepted by the human on 2026-12-14. Gate 1 and Gate 2
  approved by the human on 2026-12-15 after review. Not started.

## Goal

The loss fit of TASK-0060 runs on the human's real slots: fed after the standby
machine, restored after a restart with a catch-up, and rebuilt by Re-calculate
History, like the efficiency machines of ADR-023. It measures; it changes no
value.

## Acceptance Criteria

- Given a slot in which at least one input is active, silent or not, then it
  enters the fit; the slot's values are the aggregated means of the derived
  series, the noise-deducted PV series (with the levels, whatever the switch
  says) and the standby of ADR-018 as the virtual output. No slot is dropped for
  being at or below the counter resolution.
- Given a slot covered by a drain interval that ADR-018 discards as a burst,
  then it does not count; the standby ignores the same bursts.
- Given the EPS input and the additional sensors, then they are not covered.
- Given a restart, then the state is restored and the machine catches up from
  the recorder without a gap.
- Given Re-calculate History, then the fit is rebuilt after the standby and the
  levels, hooked at the call site, and `run_keep_estimates`-style keeping of the
  previous state applies where a replay learns none.
- Given the slot job and a full rebuild over the same slots, then the fit is the
  same (within the solver's tolerance).
- Given the curated fixture replayed, then the fit equals the pure test of
  TASK-0060.
- Given the switch on or off, then no other series, entity or published value
  differs from what the switch already decides.

## Definition of Done

- Tests green (feed, restore, replay) · `ruff format` clean · `mypy` and
  `ruff check` show no new finding
- No new external dependencies beyond TASK-0060's
