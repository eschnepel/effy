# Task: Pure noise levels and the noise-deducted value

- **Status:** done (2026-12-15)
- **Capability:** CAP-16
- **Related ADRs:** \[ADR-030 (decisions 1, 2, 4), ADR-018 (silent slot, heating
  bursts), ADR-019 (PV inputs), ADR-000 §3/§6\]
- **Dependencies:** none. Shares `calculation.py` with TASK-0060.
- **Gate:** ADR-030 accepted by the human on 2026-12-14. Gate 1 and Gate 2
  approved by the human on 2026-12-15 after review. Implemented 2026-12-15.

## Goal

A pure, zero-mock layer that learns a PV input's two **noise levels** from its
raw readings and turns a raw reading into a **noise-deducted value**. No Home
Assistant, no recorder, no clock. This is the vocabulary every later CAP-16 task
builds on (glossary: noise level gate, noise level offset, noise-deducted value,
silent slot, source reading).

## Acceptance Criteria

- Given the per-slot maxima of a string's raw readings in its awake silent slots
  (maximum above 0, heating bursts excluded), then the **noise level gate** is
  the upper edge of the 1 W bin with the highest count; a tie goes to the higher
  bin; a slot where the string is asleep does not count.
- Given the per-slot means of the same slots, then the **noise level offset** is
  their `d`-th percentile (`d` a parameter, default 20).
- Given a reading, then at or below the gate it is exactly 0, above it it is
  `reading − offset`; what the deduction would give at or below the gate does
  not matter.
- Given an input with no silent reading, then it has no levels and its
  noise-deducted value equals its source reading; there is no minimum number of
  readings.
- Given the derived series of a slot, then the **silent slot** test for the
  noise logic says: no output has flow, the EPS sensor is silent, and at most
  one BMS input has flow. The standby logic's definition (exactly one BMS input
  with flow, no PV input active) stays the one it is, as a second source of the
  same glossary term; slots in a drain interval that ADR-018 discards as a burst
  never count.
- Given the awake silent slots of a string, then a histogram of the per-slot
  maxima (1 W bins from 0 to 60 W and one overflow bin) is available, and the
  gate is read from it.
- Given the curated fixture (`history_20261204.json.gz`), then 1,734 slots are
  silent and the p20 of the silent-slot means is 12.3 / 11.6 / 4.9 / 7.2 W for
  the four strings (ADR-030, decision 2).
- Given synthetic raw readings of a string that toggles between 0 W and an
  integer ceiling with real power above it in about 8 % of the slots, then the
  gate is the ceiling, not the p95 of the maxima.
- Given `calculation.py`, then it still imports no Home Assistant module and
  every existing test passes unchanged.

## Definition of Done

- Tests green (zero-mock for pure code) · `ruff format` clean · `mypy` and
  `ruff check` show no new finding
- Docs: nothing user-visible yet; glossary terms already exist and are used
  verbatim
- No new external dependencies
