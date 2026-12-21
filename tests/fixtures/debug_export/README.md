# Debug export fixtures

Anonymized debug exports (TASK-0037), replayed with the real code by
`tests/test_debug_export_fixtures.py`. Stored as `*.json.gz` (compact JSON, gzip
without a timestamp).

| Folder | What it holds | Who writes it |
| -- | -- | -- |
| `curated/` | Real exports of an installation, anonymized | A maintainer, with the tool below |
| `synthetic/` | Exports made by the developers to test the test system (e.g. `FAIL`) | The developers |

Both folders are picked up automatically: no test code changes per fixture, and
no fixture is zero cases, not a failure.

## Adding one

1. Switch on the `debug_export` option and press **Re-calculate History**; the
   log line names the file under `<config>/effy_debug/`.

1. Import it:

   ```
   python utils/import_debug_export.py path/to/effy-export-....json --name what_it_shows
   ```

   The tool replaces the entity IDs by role (`sensor.grid_import_energy`, ...),
   shifts all times by a whole number of days to a fixed date, sets the time
   zone to `UTC` and prints a report of what it did. Read the report before
   committing. It refuses a file in which an original entity ID would remain.

1. Run the tests. A new fixture holds the rebuild results of the Effy that wrote
   it; if the calculation has changed since, the case fails and leaves the
   regenerated fixture (see below): check the new numbers are the right ones and
   copy it over.

## The curated fixtures

| File | Source | Holds |
| -- | -- | -- |
| `charge_smear_tick.json.gz` | an earlier export | the case of a charge counter that smears a tick over slots (see the git history of the file) |
| `history_20261204.json.gz` | export of 2026-12-04, shifted to 2026-03-15 | 28 days, four PV strings with the 5-minute `mean` only (no `max`, no `pv_noise_deduction` option), the four BMS counters and the SoC as raw states (the SoC read only up to the last slot) |
| `history_20261221.json.gz` | export of 2026-12-21 08:49 UTC, Effy 1.0.0 on HA 2026.12.3, shifted by -281 days to 2026-03-15 | 28 days (2026-02-15 06:40 to 03-15 08:40, 8,089 slots), nothing omitted for size (cache 30.0 MB of 52.4 MB), the switch **on**, `noise_offset_score: pv_slots`, `noise_offset_search: wider_gap`, `noise_offset_percentile: 20`; four PV strings with 5-minute `mean` **and** `max` (8,026 rows each); the four BMS counters and the SoC as raw states; the derived power series, the standby statistic and its `written` rows. 3.5 MB gzipped, nothing dropped |

`history_20261221` was exported before `inputs` recorded the noise levels and
the standby estimate the rebuilds took; `tests/replay.py::replay_rebuild_inputs`
learns the levels again from the cache (the button's learning reads are in it)
and takes the last value of the standby statistic as the estimate. Both
reproduce the recorded rebuilds exactly, which `test_export_20261221_fixture.py`
shows. A new export records them (`inputs.noise_levels`,
`inputs.standby_reference`).

## What the anonymization keeps and what it loses

Kept, because the replay reads it: all numbers, the structure, the numbers and
flags of the configuration and the offered choices of `noise_offset_search`
(`wider_gap`, `two_best`) and `noise_offset_score` (`pv_slots`, `all_slots`);
the fixed IDs of Effy's own statistics (`sensor.effy_effective_pv_sum_now`,
`sensor.effy_standby_power`, ...), so the `written` rows keep their names. Any
other text in the configuration is replaced by `anonymized` and named in the
report (`redacted_config_keys`); any other value of those two keys too.

What a replay of an anonymized fixture cannot do:

- **Compare which rows the run wrote.** `observed.unchanged_rows` is keyed by a
  hash of the statistic ID and the absolute times and values of the rows, which
  no rename or shift survives, so it is dropped; the replay then writes every
  row (a failed read writes everything, ADR-024). What it can still check is
  that every row of `written` is reproduced to the value
  (`test_export_20261221_fixture`); that no other row would have been written is
  not checked. Rebuilding the keys would need the replay of the original export
  to capture each call's rows, which the importer (stdlib only) cannot do; the
  recommendation is to keep it that way.
- **Replay in the installation's time zone.** The zone becomes `UTC`: the local
  midnight of a daily figure moves by an hour (the slots, the hours and the
  day-long learning window do not).
- **Compare the dates.** Times move by a whole number of days, so the day of the
  week and the season are not those of the export (the anchor 2026-03-15 is
  shared by all fixtures).

The standby, efficiency and battery rebuilds are run again from the fixture's
cache alone (a read the file does not hold raises) and compared field by field
with `result.rebuilds`: where each machine began and ended, what it counted and
its value. Numbers compare with a relative tolerance of 1e-9, everything else
exactly.

The history recalculation itself is replayed only for a fixture that is not
anonymized: its cache is keyed by a hash of the IDs and the real times, which no
renaming survives.

## The optional `meta.fixture.expected`

`PASS` (the default) or `FAIL`. `FAIL` marks a fixture that must be rejected,
for example a tampered result: the case passes only if the replay disagrees with
it.

## When a `PASS` fixture starts failing "correctly"

If the calculation changed on purpose, the failing case leaves a copy with the
regenerated rebuild results at `_generated/<folder>/<same name>` (gitignored,
there only between a failing run and the next). If the change is intended, copy
it over the stale fixture.
