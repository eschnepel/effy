# Task: Feed the loss fit from the recorder, restore it and rebuild it with the history

- **Status:** done (2026-12-16)
- **Capability:** CAP-16
- **Related ADRs:** \[ADR-030 (decisions 3, 5), ADR-018 (standby, drain
  intervals, `DRAIN_PLAUSIBLE_BAND`), ADR-023 (feed and restore, decisions 7 and
  9), ADR-025\]
- **Dependencies:** \[TASK-0060-loss-fit-pure-solver,
  TASK-0054-learn-and-keep-noise-levels\]. Shares `coordinator.py`, `history.py`
  and `storage.py`.
- **Gate:** ADR-030 accepted by the human on 2026-12-14. Gate 1 and Gate 2
  approved by the human on 2026-12-15 after review. Done 2026-12-16.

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

## Evidence

- **Where it lives.** `history.async_update_loss` feeds the slots
  (`async_read_loss_pv` reads the noise-deducted PV series,
  `async_read_efficiency_energy` the derived series and the standby, so no new
  reading of the counters), `async_rebuild_loss` replays from empty over
  `efficiency_rebuild_window`; the coordinator feeds it after the standby update
  and the noise levels (`_async_update_loss`) and rebuilds it right after the
  standby rebuild (`_async_rebuild_loss`, hooked at the call site, with
  `loss_keep_state` keeping the previous state where a replay finds nothing to
  fit). The state has its own `Store` (`effy.loss_fit.<entry id>`, delayed
  save), because the sums with 28 per-day copies are too large for the entry's
  data; it is loaded at the first job, under the lock, and the machine catches
  up from the recorder (at most 3 days, 125 min settling, like ADR-023 decision
  9).
- **The slot's values.** The mean of each derived series and of the standby (kWh
  back to W), and the raw `mean` of each power-family PV input run through
  `noise_deducted` with its levels (the recorder holds only slot means, like the
  fixture of TASK-0060); an input without levels keeps its reading. A PV input
  with no statistic in a slot has no power (an inverter that sleeps writes no
  row); a slot without a counter or standby statistic is unknown and left out.
  Every other slot enters, including the ones with no input active (they only
  move `last_slot`) and those below the counter resolution.
- **Bursts.** A slot covered by `drain_burst_slots` of the standby state is left
  out, and so is any slot from the first slot of an armed or pending interval on
  (`drain_unconfirmed_from`): whether it is a burst is not known until the
  standby confirms it, so the fit waits. The rebuild takes the bursts from the
  rebuilt standby state, which holds the whole window's. One change to the
  standby machine: a burst whose confirmation the restored estimate had already
  seen (`suppress_until`) is now recorded in `bursts` too, so a replay after a
  restart finds the bursts of the slots the fit still has to take; the estimate
  is untouched.
- **Fixture.** The curated fixture replayed through `async_update_loss` (levels
  at the screenshot's ceilings, `window` 30 days) gives the counts and the fit
  of the pure test of TASK-0060 (`tests/test_loss_feed.py`). The slot job in
  chunks equals a full rebuild, and a restart in the middle equals one run.
