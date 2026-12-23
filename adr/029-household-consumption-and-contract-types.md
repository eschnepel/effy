# ADR-029 – Household Consumption and the Typed Published Contract

**Date:** 2026-11-13 **Status:** Accepted 2026-11-13 — by the human in chat
("ADR is accepted"). The decisions are the human's answers of 2026-11-13 in a
design interview (grill-with-docs); the text was written by the Lead Agent and
has not been read line by line by the human, who reviews the file changes
afterwards. Terms follow `GLOSSARY.md`.

---

## Context

The human wants a sensor for the household's consumption. Effy's loss balance is
at the battery system; the house sits behind the system's AC port and has its
own meter at the grid connection. The consumption is what the meter and the
port's flows leave for the house.

While planning it the human found the published contract (ADR-021) not yet fit
to carry more sensors: `series` mixes the processing stage (`effective`,
`smoothed`), the kind of quantity (`standby_power`, `*_efficiency`) and the
scope (`pv_sum`), and the energy sensors of ADR-027 would hold the time span in
the series name (`pv_delta_integral_today`). `function` is empty for most
entries. No other project reads the contract yet, so it can be reworked now
without a migration. TASK-0045f, which publishes the CAP-13 sensors, has not
started and takes over the rework.

## Decision

### Household consumption

1. **Household meter inputs.** Two optional pickers in the config and options
   flows: **Household import** and **Household export**. Each is a sensor in W,
   kW, Wh or kWh. Household export needs household import; without household
   import there is no household sensor. A sensor that has another role, is in
   the additional sensors list, or is chosen twice is refused (ADR-019's rule
   that a sensor has one role).

1. **Signed import.** A power-family household import sensor with no household
   export sensor is signed: its positive part is household import, its negative
   part household export (the EPS sensor's split, ADR-026). With a household
   export sensor, each sensor is taken as it is and a negative reading counts as
   0\. A counter with no export sensor gives an export of 0.

1. **Formula.** Per slot, in W:

   ```
   consumption = max(0, hi − he + sys_export + eps_out − sys_import)
   ```

   `hi`, `he` are household import and export, `sys_export` and `sys_import` the
   battery system's grid export and grid import counters, `eps_out` the positive
   part of the EPS sensor. All are the series before the loss is distributed
   (derived power or smoothed), not the effective values: the balance is at the
   AC port, where the loss share of an input does not exist. The EPS input is
   not subtracted. A slot without a household import value has no row; any other
   missing term counts as 0.

1. **Series.** The household meter sensors get the series an input gets before
   the loss (ADR-012, ADR-013, ADR-014: derived power for an energy-family
   sensor, smoothed for a power-family one) by the same code, are in no loss,
   effective, standby, efficiency or battery calculation (as ADR-028's
   additional sensors) and are not in the waterfall's slot union.

1. **Sensors.** `sensor.effy_household_consumption_now` (W, `measurement`, power
   series written like the PV sum) and, by the mechanism of ADR-027 generalised
   from the PV inputs to any series, the energy sensors
   `sensor.effy_household_consumption_today` (`last_reset` at local midnight)
   and `sensor.effy_household_consumption_total`, kWh, state class `total`. They
   exist while household import is configured.

1. **Formula signature.** Both household sensors are part of the formula
   signature of ADR-027 decision 6; a change recalculates by itself and derives
   the consumption energy sensors again.

### The typed contract

7. **Keys.** The attribute `sensors` is no longer one dict per sensor but a list
   of **groups**: one group per distinct combination of the attributes `series`,
   `quantity` (`power`, `energy`, `efficiency`, `share`), `scope` (`source`,
   `combined`, `system`), `span` (`slot`, `today`, `total`), `role`,
   `direction`, `function` and `aggregations`, each with the list `sensors` of
   the entity IDs of the Effy sensors that have exactly these attributes. A
   reader picks by attributes and takes the entity IDs, instead of filtering a
   flat list. `series` stays; its values no longer repeat the quantity.

   ```yaml
   sensors:
     - series: effective
       quantity: power
       scope: source
       span: slot
       role: pv
       direction: input
       function: pv
       aggregations: [mean, state]
       sensors: [sensor.effy_pv1, sensor.effy_pv2]
   sources:
     sensor.pv1: [sensor.effy_pv1, sensor.effy_pv1_delta_integral_today]
     sensor.pv2: [sensor.effy_pv2, sensor.effy_pv2_delta_integral_today]
   ```

   Groups are sorted by the values of the attributes in that order, the entity
   IDs inside a group sorted. The old key `source_entity_id` has no place in a
   group. A second attribute of the sensor, `sources`, is keyed by the
   configured source sensor and lists every Effy sensor that depends on it (its
   effective, derived and smoothed series, its PV energy sensor), sorted. Effy
   sensors that stand for no single source (`combined` and `system` scope) are
   in no list.

1. **Series values.** `effective`, `derived`, `smoothed`, `standby`, `charge`,
   `discharge`, `battery`, `roundtrip`, `pv`, `consumption`. (Renamed:
   `derived_power` → `derived`; `standby_power` → `standby`; the four
   efficiencies lose `_efficiency`; `pv_share` → `pv`. Gone: `pv_sum`,
   `pv_delta_integral`, `pv_delta_integral_today`, `pv_delta_integral_total`.)
   The words delta, integral, sum and deltasum describe how Effy books energy,
   not what it is, and stay out of the contract; entity IDs are unchanged.

1. **`function` on every group.** The key is present everywhere. Its values are
   `grid_import`, `discharge`, `charge`, `grid_export`, `eps`, `unknown` as
   before, plus `pv` (a PV input, was `null`, and the PV sum and the PV energy
   sensors), `standby`, `efficiency`, `share`, `household_import`,
   `household_export`, and `consumption` for the household consumption sensors
   (the entries that had no key take the value of their `series`; the PV ones
   are typed `pv`, by the human's decision of 2026-11-13).

1. **`role`** gains `household`; **`direction`**: the household import meter
   `input`, the export meter `output`, both `both` when the series is signed
   (decision 2); the consumption entries `output`.

1. **Version.** `EFFY_PUBLISHED_SCHEMA_VERSION` becomes 2: values and the
   `function` of existing entries change.

### Published entries

| Entry | series | quantity | scope | span | role | direction | function |
| -- | -- | -- | -- | -- | -- | -- | -- |
| PV input | effective / derived / smoothed | power | source | slot | pv | input | pv |
| PV input, noise-deducted | noise_deducted | power | source | slot | pv | input | pv |
| Grid import counter | effective / derived / smoothed | power | source | slot | bms | input | grid_import |
| Discharge counter | effective / derived / smoothed | power | source | slot | bms | input | discharge |
| Charge counter | derived / smoothed | power | source | slot | bms | output | charge |
| Grid export counter | derived / smoothed | power | source | slot | bms | output | grid_export |
| EPS sensor, input half | effective | power | source | slot | eps | input | eps |
| EPS sensor, signed | smoothed | power | source | slot | eps | both | eps |
| Additional sensor | derived / smoothed | power | source | slot | other | unknown | unknown |
| Standby power | standby | power | system | slot | bms | output | standby |
| Charge efficiency | charge | efficiency | system | slot | bms | output | efficiency |
| Discharge efficiency | discharge | efficiency | system | slot | bms | output | efficiency |
| Battery efficiency | battery | efficiency | system | slot | bms | output | efficiency |
| Roundtrip efficiency | roundtrip | efficiency | system | slot | bms | output | efficiency |
| Effective PV Sum now | effective | power | combined | slot | pv | input | pv |
| PV energy today, per PV input | effective | energy | source | today | pv | input | pv |
| PV energy today, all PV | effective | energy | combined | today | pv | input | pv |
| PV energy total, all PV | effective | energy | combined | total | pv | input | pv |
| PV share now | pv | share | system | slot | pv | input | share |
| Loss fit | loss | count | system | slot | bms | output | loss_fit |
| Household import meter | derived / smoothed | power | source | slot | household | input (`both` if signed) | household_import |
| Household export meter | derived / smoothed | power | source | slot | household | output | household_export |
| Household consumption now | consumption | power | system | slot | household | output | consumption |
| Household consumption today | consumption | energy | system | today | household | output | consumption |
| Household consumption total | consumption | energy | system | total | household | output | consumption |

## Alternatives considered

- **One signed household meter sensor** (like the EPS sensor): rejected by the
  human; two pickers, with the sign rule of decision 2 for a meter that has only
  one sensor.
- **The EPS input subtracted like the system's grid import:** rejected; energy
  another inverter feeds into the port is not taken from the house.
- **Effective values for the system's grid import:** rejected; the loss share is
  lost inside the system, not at the AC port.
- **Additive contract keys, version 1:** rejected; nobody reads the contract, so
  the cleaner model costs nothing now and is hard to change later.
- **A separate copy of the delta mechanism for consumption (option B) or a plain
  live `total_increasing` sensor (option C):** rejected; the first duplicates
  ADR-027, the second is wrong after a history rewrite.
- **Key `period` for the time span:** rejected; the glossary reserves "period"
  against slot.
- **A flat list of one dict per sensor, as in version 1:** rejected by the
  human; a reader picks by attributes, so the attributes are the keys and the
  sensors the values.
- **Keeping `source_entity_id` per sensor by making `sensors` a list of dicts:**
  rejected; the human's layout lists plain entity IDs, and asked for the sources
  as an attribute of their own, keyed by source sensor and listing the sensors
  that depend on it.

## Consequences

- The attribute is shorter: the attributes of a group are written once, which
  also stretches the 16 KiB limit of Home Assistant's attribute storage.

- TASK-0045f publishes every sensor under the new model, existing entries
  included; the existing contract tests change with it. `effy_exports.py` is the
  one place of the symbols.

- The `function` of a PV input changes from `null` to `pv`: a reader written
  against version 1 sees `schema_version` 2 and is stale by the rule of ADR-021.

- ADR-027's PV delta code is generalised to one series source; CAP-13 code that
  is `done` is touched by TASK-0050.

- ADR-021 gets an amendment (written with this ADR, in force with it), as do
  ADR-019 (the household roles) and ADR-027 (the mechanism generalised, the
  signature extended).

- Until the history recalculation of the formula signature has run, a new
  household entry has no history.

**Decided by:** the human, 2026-11-13 (chat); text by the Lead Agent, not yet
read line by line by the human.

## Amendment — 2026-11-14 (implementation, TASK-0048)

**Reason:** the implementation of the household meter inputs had to settle
points the decisions leave open.

**Decision:**

1. **Role check at read time.** A sensor chosen as household import that also
   has another role (a PV input, a BMS counter, the EPS sensor, the state of
   charge, the capacity) is not a household sensor: the options flow refuses it,
   and `inputs.household_import_id` drops it from a hand-edited entry. The
   household export is dropped when it has another role, is the household import
   itself, or there is no valid household import (decision 1: without an import
   there is no household sensor). A sensor that is both in the additional list
   and a household sensor is a household sensor; `inputs.additional_ids` drops
   it from the list at read time (ADR-028 amendment 2026-11-12, point 4,
   extended).
1. **Unique ID.** The Effy entity of a household sensor has the unique ID
   `<entry_id>_household-<slug>_power` (or `_smoothed`); its entity ID is the
   input's, `sensor.effy_<slug>_power` / `_smoothed`. The marker is not a prefix
   of ADR-028's `additional-` and the other way round, so each registry cleanup
   (one shared helper, one call per marker) finds exactly its own entities. A
   sensor still configured keeps both of its possible entities.
1. **Not published here.** The household entities are built by the code that
   builds an input's and an additional sensor's, but are not registered with
   `register_published`: `describe_source_series` has no household role yet.
   TASK-0045f registers them.
1. **The series is the measured one.** The household series are fetched,
   converted and smoothed with the inputs and kept out of the slot union and the
   slot loop (ADR-028 amendment points 2 and 3 apply unchanged). A power-family
   series is never clamped, so the negative part of a power import sensor stays
   in it, with or without a household export sensor. What decision 2 calls
   signed concerns how the series is read:
   `inputs.household_import_is_signed(options)` is true when there is a
   household import and no (valid) household export; TASK-0049 splits the series
   only then and clamps both at 0 otherwise, and TASK-0045f gives the smoothed
   import series the direction `both` only then.
1. **Formula signature.** The signature of ADR-027 decision 6 holds the
   household import and export under their option keys `household_import_sensor`
   and `household_export_sensor`, as `inputs` reads them (`None` when unset or
   dropped), so an invalid hand edit does not change it. An entry that stored
   the earlier signature differs from it and recalculates once more.
1. **Validation.** Role conflicts share the check of ADR-019
   (`sensor_in_two_roles`); the household import and then the export are checked
   after the additional list, so the error sits on the household picker, also
   for a sensor of the additional list. A household export without an import is
   refused on the export picker (`household_export_needs_import`); a unit other
   than W, kW, Wh or kWh is refused on the picker of that sensor
   (`household_unit_not_supported`); a sensor without a unit or without a state
   is accepted.

**Known limit (not run against a real Home Assistant):** a sensor moved from a
role to the household meter keeps its old role entity in the registry, as
ADR-028 recorded for the additional sensors; the new entity has the same entity
ID and a different unique ID, so the registry may give it another entity ID
until the old entity is removed by hand.

**Decided by:** Lead Agent (◇ formalization), to be confirmed by the human

## Amendment — 2026-11-14 (implementation, TASK-0049)

**Reason:** the implementation of the household consumption power series had to
settle points that decision 3 leaves open.

**Decision:**

1. **Slots.** The series has one row for every slot in which the household
   import has a value, not for the waterfall's slots: such a slot may be one
   that no other sensor has, and the other terms are then 0. It exists for an
   entry with a household import also when no input or output has a row at all.
   The first result of `history._compute_effective_slots` therefore holds one
   series that is not an input's effective series (like the PV sum and the PV
   share); a test that compares the effective series leaves it out.
1. **Terms.** `sys_export` is the reading of the grid export counter plus the
   output half of the EPS sensor (`split_eps_readings`); `sys_import` is the
   reading of the grid import counter. No other sensor is a term: not the PV
   inputs, the discharge counter, the charge counter or the EPS input half. The
   readings are those the waterfall is given, so an input that is a power sensor
   enters smoothed (gaps of up to two slots bridged) and an output enters as
   recorded: a gap in a power-family grid export counts as 0 in its slots, as
   any other missing term does.
1. **The signed split.** `calculation.household_consumption` takes
   `signed_import=True` only for a power-family household import with no
   household export sensor (`inputs.household_import_is_signed`, and the import
   is not an energy counter); a counter is never read with a sign, so its export
   is 0. A household export reading is not used when the import is split.
1. **Entity.** `sensor.effy_household_consumption_now`, unique ID
   `<entry_id>_household_consumption_now`, exists while `household_import_id` is
   set (an export alone is no household sensor); otherwise a registered entity
   is removed from the registry and its statistics stay. It is written like the
   PV sum (statistic ID = entity ID, unit W, hourly row the mean) and not yet
   published (TASK-0045f).

**Decided by:** Lead Agent (confirmed by the human with "Proceed" after the
TASK-0048 hand-over, to be confirmed on review)

## Amendment — 2026-11-14 (implementation, TASK-0050)

**Reason:** generalising the delta mechanism of ADR-027 for the household
consumption energy sensors (decision 5) had to settle points the decisions leave
open.

**Decision:**

1. **Names stay, general mechanics go underneath.** Every PV-named symbol, ID
   and key of CAP-13 is unchanged (the entity registry and the tests depend on
   them). `DeltaIntegrals` knows three kinds of integral: per PV input,
   combined, and *series* (`DeltaIntegral.series`, the key of the series);
   `EffyDeltaIntegralSensor` is the one class, `EffyPvDeltaIntegralSensor` its
   PV case (a subclass that adds nothing); `history._delta_series` and
   `_series_deltas` replace the two PV-only functions; `_import_integral_series`
   is the one writer of every delta integral's history. The two derivations stay
   two entry points (`async_derive_pv_delta_integrals`,
   `async_derive_household_integrals`); `async_read_delta_bases` reads the bases
   of both. The glossary adds the general terms (delta, delta integral) and
   keeps the PV ones as the PV cases.
1. **The series key.** The delta of the consumption series is keyed by the
   series' statistic ID (`sensor.effy_household_consumption_now`), as a PV
   input's is by its source entity ID; `delta_skip` holds the series while
   neither of its two sensors has a base. One available sensor is enough to book
   the delta, an unavailable one books nothing.
1. **Derived again only when the consumption changed (Q27 = A).** The stored
   signature's household import and export, grid import and export counter and
   EPS sensor (`inputs.consumption_inputs`, `signature_consumption_inputs`) are
   compared with the entry's; a difference, or none known, with consumption
   statistics that exist, derives both sensors again in the same pass as the
   combined PV ones, after the full recalculation has written the new
   consumption rows (`async_derive_household_integrals(rewrite=True)`: cleared
   after the read, written from the stored rows, unavailable meanwhile). Another
   change of the formula keeps them, and a change of the PV inputs alone does
   not touch them.
1. **The source is the stored power series.** There is no per-input layer under
   the consumption, so a derivation again reads the rows of the consumption
   power series that exist, 5-minute rows and hourly rows within
   `max_history_days` (ADR-027 decision 5). The running total of the *total*
   sensor therefore counts from the start of that window after a derivation, not
   from the first day Effy ever recorded.
1. **Lifecycle.** The midnight reset runs while a PV input or a household import
   exists (`delta_integrals_enabled`). The sensors are created with a household
   import and removed from the registry without one (an export alone is no
   household sensor); their statistics stay. Not yet published (TASK-0045f).

**Decided by:** Lead Agent ("Proceed" after the TASK-0049 hand-over), to be
confirmed by the human

## Amendment — 2026-11-15 (implementation, TASK-0045f)

**Reason:** Decision 8 keeps the words delta, integral and sum out of the
contract values, and said "entity IDs are unchanged". It did not say whether the
fixed entity IDs of the sensors with exactly one instance (the PV sum, the
combined PV energy, the PV share, the household consumption) belong to the
contract. `effy_exports.py` listed the standby and efficiency IDs but not these,
so `const.py` kept their literals.

**Decision:** Every Effy sensor with a fixed entity ID is part of the contract:
its entity ID is a symbol of `effy_exports.py` (`EFFY_PV_SUM_ENTITY_ID`,
`EFFY_PV_ENERGY_TODAY_ENTITY_ID`, `EFFY_PV_ENERGY_TOTAL_ENTITY_ID`,
`EFFY_PV_SHARE_ENTITY_ID`, `EFFY_HOUSEHOLD_CONSUMPTION_ENTITY_ID`,
`EFFY_HOUSEHOLD_CONSUMPTION_TODAY_ENTITY_ID`,
`EFFY_HOUSEHOLD_CONSUMPTION_TOTAL_ENTITY_ID`, next to the existing standby and
efficiency ones), and `const.py` imports them. The IDs are values, not words of
the contract's vocabulary, so the combined PV energy keeps `deltasum` in its ID.
A reader may find these sensors by their attributes or by their ID. The entity
IDs of sensors per source (their slug is the user's) have no symbol.
`schema_version` stays 2: the IDs are additive.

**Decided by:** human (2026-11-15).

**Also settled in TASK-0045f (no change of decision):** the efficiency sensors'
unique ID suffix and translation key were the published series values and are
now literals of their own in `const.py` (`charge_efficiency`, ...), because
renaming the series must not change a unique ID. The household import meter's
smoothed series has direction `both` exactly when `household_import_is_signed`
holds, a counter's derived series never does.

## Amendment — 2026-12-16 (implementation, TASK-0055)

**Reason:** ADR-030 decision 7 publishes the noise-deducted series of each PV
input (`sensor.effy_<slug>_noise_deducted`), which is no stage of the data the
series values of decision 8 name.

**Decision:** `series` gets one more value, `noise_deducted` (a PV input's raw
readings with the noise level gate applied and the noise level offset deducted).
The sensor has `quantity` `power`, `scope` `source` (listed under its input in
`sources`), `span` `slot`, `role` `pv`, `direction` `input`, `function` `pv` and
the aggregations `mean` and `state`: the row "PV input, noise-deducted" of the
table above. A reader that does not know the value ignores the group.
`schema_version` stays 2: the value is additive.

## Amendment — 2026-12-23 (implementation, TASK-0062)

**Reason:** ADR-030 decision 5 publishes the loss fit diagnostic sensor, which
is no power, energy, efficiency or share.

**Decision:** `series` gets the value `loss`, `quantity` the value `count` (the
state is the number of elements with a fit) and `function` the value `loss_fit`.
The sensor has `scope` `system`, `span` `slot`, `role` `bms`, `direction`
`output` and the aggregations `mean`, `min` and `max`. The values are additive:
`schema_version` stays 2.
