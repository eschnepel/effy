# Task: Learn and keep the noise levels per config entry

- **Status:** done (2026-12-16)
- **Capability:** CAP-16
- **Related ADRs:** \[ADR-030 (decisions 2, 3, 6), ADR-018 (heating bursts),
  ADR-025 (recorder read cache), ADR-021 (published configuration)\]
- **Dependencies:** \[TASK-0052-pv-noise-levels-pure,
  TASK-0053-noise-switch-and-offset-percentile-options\]. Shares
  `coordinator.py`, `history.py` and `storage.py` with the later CAP-16 tasks.
- **Gate:** ADR-030 accepted by the human on 2026-12-14. Gate 1 and Gate 2
  approved by the human on 2026-12-15 after review. Implemented 2026-12-16.

## Goal

Effy learns each PV input's two noise levels from the recorder's statistics of
the PV sensor (`max` and `mean` per 5-minute slot) over a rolling window of the
history days (the setting, default 28), stores them per config entry with the
date of the last discovery, and refits them on the schedule of ADR-030 decision
3\. The levels are stored and refreshed; the deducted series and the other
consumers come in the next tasks.

## Acceptance Criteria

- Given a PV input with silent readings in the recorder, then the levels come
  from the awake silent slots of the days the recorder still holds (up to the
  history days), by TASK-0052's rules, heating bursts excluded; with no minimum
  number of readings.
- Given the switch off and fewer than the history days available, then both
  levels of every PV input are refitted once a day from the days available; the
  refit touches nothing that Effy computes while the switch is off.
- Given the window reaches the history days with the switch still off, then the
  daily refit stops and the levels stay until Re-calculate History.
- Given the switch turned on at any fill level, then the levels freeze at their
  current values and change only when the human presses Re-calculate History; a
  level learned from a partial window stays until then.
- Given a restart, then the levels and the date of the last discovery are
  restored per config entry, and the daily refit resumes without waiting a day.
- Given an input with no silent reading, then it has no levels yet.
- Given the switch off, then every existing test passes unchanged and the
  history, the series and the published values are as before.

## Definition of Done

- Tests green · `ruff format` clean · `mypy` and `ruff check` show no new
  finding
- Replay on the curated fixture gives the levels of TASK-0052 for the fixture's
  means
- No new external dependencies
