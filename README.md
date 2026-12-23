# Effy – Effective PV Loss Distribution

A [Home Assistant](https://www.home-assistant.io/) custom integration that
calculates the conversion/wiring losses of a PV + BMS system and distributes
them **absolutely evenly** across all active input sources using a waterfall
model.

---

## Installation

### Via HACS (recommended)

1. Add this repository as a
   [custom repository](https://hacs.xyz/docs/faq/custom_repositories/) in HACS
   (category: Integration).
1. Search for **Effy** in HACS and install it.
1. Restart Home Assistant.
1. Go to **Settings → Integrations → Add Integration** and search for **Effy**.

### Manual installation

1. Copy `custom_components/effy/` into `config/custom_components/effy/`.
1. Restart Home Assistant.
1. Go to **Settings → Integrations → Add Integration** and search for **Effy**.

---

## Recorder

Effy's `sensor.effy_*` entities are recorded like any other sensor; nothing
needs to be excluded from the recorder. Effy writes statistics for these
entities itself, but never inserts a row the recorder is about to insert: it
starts its work from the recorder's own 5-minute statistics event, never writes
a statistic for the slot that is still open, and only updates a row after the
recorder has compiled it (ADR-011, ADR-016, ADR-020). The same holds for the
**Re-calculate History** button: it writes every slot and hour the recorder has
finished with, but not a slot that ended less than 30 seconds ago and not an
hour that is still open or just closed. The slot job writes those rows
afterwards, each slot's row once the recorder has compiled it and the hour's row
just after the hour ends, so pressing the button in the middle of an hour is
safe.

If you added this to `configuration.yaml` for an earlier version, you may remove
it and restart Home Assistant:

```yaml
recorder:
  exclude:
    entity_globs:
      - sensor.effy_*
```

Because the entities are recorded, a slot for which Effy has no data (for
example during an outage of your source sensors) keeps the recorder's own row
for the first slot of the outage, which holds the last value Effy reported; the
following slots stay empty. Effy requires Home Assistant 2026.3 or newer.

### If the log says `Blocked attempt to insert duplicated statistic rows`

This is Home Assistant's recorder, not Effy, and it means one 5-minute slot
could not be compiled because a row for it already existed. Versions of Effy
before TASK-0035 caused it when **Re-calculate History** was pressed during an
hour: Effy had written the hourly row of that hour, and the recorder's roll-up
at the end of the hour then failed.

What it cost: the recorder drops the whole slot when this happens, for every
entity of every integration, not only for Effy's. If the slot was the last of an
hour (the slot starting at minute 55), the long-term row of that hour is missing
for all entities, and the 5-minute row of that slot is missing too. The
following slots are compiled normally, and a restart does not retry the lost
one. Whether your Energy dashboard shows a gap or attributes that hour to the
next one was not verified.

How to repair it: update Effy and press **Re-calculate History** once. It writes
Effy's own missing rows of every slot that is over. The rows of other entities
cannot be rebuilt by Effy, and no supported repair in Home Assistant has been
verified; the other 5-minute rows of that hour are still there until the
recorder purges them.

## Configuration

All parameters are set via the UI (Config Flow + Options Flow).

| Parameter | Description | Default |
| -- | -- | -- |
| **PV input sensors** | PV strings (a list) | – |
| **Grid import counter** | BMS input: energy the BMS takes from the grid | – |
| **Discharge counter** | BMS input: energy the battery gives to the BMS (battery side) | – |
| **Charge counter** | BMS output: energy into the battery (battery side) | – |
| **Grid export counter** | BMS output: energy the BMS gives to the grid | – |
| **EPS/UPS sensor** | Optional: one signed power sensor of the inverter's EPS/UPS port, state class `measurement`, in W or kW: positive while energy leaves through the port, negative while another inverter feeds it | – |
| **Additional sensors** | Optional: a list of any other sensor, in any unit; each gets a derived power (energy counter) or a smoothed series, and takes part in no calculation | – |
| **Household import** | Optional: the house meter's reading of the energy the house takes from the grid, any `sensor` in W, kW, Wh or kWh; it gets a derived power or a smoothed series and takes part in no calculation | – |
| **Household export** | Optional, needs a household import: the house meter's reading of the energy the house gives to the grid, same rules | – |
| **State of charge sensor** | Optional, for the battery efficiency: the battery's SoC in %, state class `measurement` | – |
| **Minimum / maximum state of charge sensor** | Optional, need the SoC sensor: the BMS's own limits in % (a sensor, number or input_number entity); the global battery efficiency and the calculated battery capacity only count the SoC bands inside this range | – |
| **Installed capacity sensor** | Optional, needs the SoC sensor: the BMS's installed battery capacity in any unit (a sensor, number or input_number entity). Only its changes are used: when battery modules are added or removed, the calculated battery capacity is adjusted instead of waiting for the old measurements to fade | – |
| **Max history days** | How many days of 5-min statistics to reprocess | 28 |
| **Deduct the PV noise** | One switch for the whole of Effy, "raw or noise-deducted" (ADR-030): off, Effy works with the raw PV readings; on, the waterfall, the Loss, the PV share, the effective PV series and sum and the PV delta integrals use each PV input's noise-deducted value (see "How the algorithm works"). Slots computed from then on are written noise-deducted; stored slots change only when you press Re-calculate History. Changing it starts no recalculation | off |
| **Noise level offset percentile** | The percentile `d` of the noise level offset, a whole number from 0 to 100 (ADR-030 decision 2); a value outside the range is refused. Like the switch it starts no recalculation | 20 |
| **Offset percentile search** | How Effy searches the candidates for the offset percentile that it scores every day on the loss fit sensor (ADR-030 decision 6): *Wider gap* (default) or *Two best*, see "Which offset percentile fits your site?". Advice only: it changes nothing Effy calculates, so it starts no recalculation | Wider gap |
| **Offset percentile scoring slots** | Which slots the daily scoring fits and measures on: *PV slots only* (default) or *All slots*, see "Which offset percentile fits your site?". Advice only, like the search: it starts no recalculation | PV slots only |

The four BMS counters are one optional picker each. At least one input in total
is required (a PV sensor, the grid import or the discharge counter) and at least
one output (the charge or the grid export counter); a sensor cannot have two
roles, and the charge and grid export sensors need a device class (power or
energy). The loss calculation treats all inputs as one pool and the outputs as
the other — the roles tell Effy which counter is which, for the standby power
sensor and for the efficiency sensors.

The **EPS/UPS sensor** (ADR-026) is for an inverter whose emergency power supply
port feeds backup loads and, when another inverter is connected to it, can also
take energy in. Pick the one power sensor that reports the port with a sign:
positive when energy leaves through the port, negative when it enters. It must
be a power sensor (device class `power`) with state class `measurement`, and a
unit, if it has one, must be W or kW; otherwise saving is refused. It is neither
a PV input nor a BMS counter: a sensor cannot have it and another role, and it
counts for neither of the two minimums above. Per slot Effy treats a positive
value as an output (the backup loads no longer count as loss) and a negative
value as an input that takes a loss share like any other. While the port is in
use the standby and efficiency sensors have fewer quiet or pure slots to work
with, because Effy cannot tell the port's energy from the battery's: with a
backup load that never pauses they may stop updating. An entry without this
option changes nothing.

The **additional sensors** (ADR-028) are for a sensor that is not an input, an
output, the EPS/UPS sensor, the state of charge or its limits, but whose series
you want treated the way Effy treats an input's, for example the house's grid
import. Pick any `sensor` entity; Effy chooses by its family, as for an input:
an energy counter (`total_increasing` or `total`, in Wh or kWh) gets the derived
power sensor `sensor.effy_<name>_power` (a low-resolution counter becomes a
smooth power in W, and a counter that stops reporting reads 0, not a gap), a
power sensor gets `sensor.effy_<name>_smoothed` (a gap of up to two 5-minute
slots is bridged, a longer one stays a gap). There is **no effective sensor**
and the sensor is in no formula: the loss, the shares, the PV sums, the standby
and efficiency sensors are the same with or without the list. A sensor that has
another role, or is listed twice, is refused. The unit is not restricted, so
that any sensor (a temperature, a voltage, a weather value, ...) can be
correlated with the others in the downloaded data: the smoothed series keeps the
unit of the sensor, and an energy counter in a unit other than Wh or kWh gets a
rate in `<unit>/h` instead of W. Taking a sensor out of the list removes its
Effy sensor from the entity registry; its statistics stay. The history of a
newly added sensor is filled by the full history recalculation: the list is part
of Effy's formula signature, so adding or removing a sensor starts that
recalculation by itself once the entry is set up (the history button does the
same by hand). An entry without the list changes nothing.

The **household meter** (ADR-029) is the meter at the house's grid connection, a
different measuring point from the battery system's grid import and grid export
counters above: the **household import** is the energy the house takes from the
grid and the optional **household export** the energy it gives to it. Pick any
`sensor` entity for each; a household export needs a household import. Effy
gives each the series an input gets before the loss is distributed, chosen by
its family as for the additional sensors: an energy counter gets the derived
power sensor `sensor.effy_<n>_power`, a power sensor gets
`sensor.effy_<n>_smoothed` (a gap of up to two 5-minute slots is bridged). There
is **no effective sensor** and the sensors are in no formula: the loss, the
shares, the PV sums, the standby and efficiency sensors are the same with or
without them. A power sensor that is the only household sensor is read with its
sign: its negative part is the household export (an energy counter has no sign,
and with a household export sensor each sensor is taken as it is and a negative
reading counts as 0). The sign only matters where the series is used; the series
Effy writes is the measured one. A sensor that has another role, is in the
additional sensors list, or is chosen as both household import and export is
refused; if it reports a unit, the unit must be W, kW, Wh or kWh. Taking a
sensor out of the options removes its Effy sensor from the entity registry; its
statistics stay. Both are part of Effy's formula signature, so a change starts
the full recalculation by itself once the entry is set up. These sensors are the
input of "Household consumption now" (see "Effy sensors"); they are not part of
the published list yet. An entry without them changes nothing.

The **state of charge sensor** is for the battery efficiency only (ADR-023): it
is neither an input nor an output, so the loss calculation and every other
sensor are the same with or without it. The optional **minimum** and **maximum
state of charge sensors** (the BMS's own limits, in %) need the state of charge
sensor; the global battery efficiency only counts the SoC bands that lie wholly
inside the range they show right now. A limit that is unavailable is no limit.
The optional **installed capacity sensor** (the BMS's own figure, in any unit;
it needs the state of charge sensor too) is read for its *changes* only, never
for its value; see "Calculated battery capacity". An entry without these options
changes nothing.

**Upgrading:** the former BMS input list and output list are ignored; nothing is
migrated. Until you assign the charge or grid export counter in Effy's options,
Effy does not set up (the entry shows a setup error and no statistics are
written); saving the options reloads it. An entry that still has the pre-ADR-019
single input list has it moved into the PV list automatically, and then needs
the counters as well.

Sensors may be in **W, kW, Wh, or kWh**. Effy converts all values to
W-equivalent average power internally. Output sensors are written in W (or kW),
regardless of whether the source sensor uses Wh or kWh — the output represents
average power over the interval, which is the physically meaningful quantity.

---

## Effy sensors

For every input sensor one effective sensor is created:

| Source entity ID | Effy entity ID | Effy entity name |
| -- | -- | -- |
| `sensor.pv_south` | `sensor.effy_pv_south` | PV South (effective) |
| `sensor.bms_bat_import` | `sensor.effy_bms_bat_import` | BMS bat import (effective) |

Each effective sensor exposes three extra attributes for diagnostics:

- `source_entity` – the original entity ID
- `total_loss_w` – total system loss in W for the current reading
- `loss_share_w` – the share of that loss assigned to this sensor in W

### PV noise-deducted series

Per PV input Effy creates `sensor.effy_<name>_noise_deducted` ("PV South
(noise-deducted)", W, state class measurement), whatever the noise switch says
(ADR-030). A string with no real power toggles between 0 W and a ceiling; the
**noise-deducted series** is the string's raw readings with the **noise level
gate** applied first (a reading at or below it counts as exactly 0) and the
**noise level offset** deducted after (a reading above it counts as
`reading − offset`, never below 0). Effy calculates the 5-minute slot means
itself from the raw states of the PV sensor (its own short-term cache),
time-weighted and gated reading by reading, so the recorder's late compilation,
or its absence, does not matter. An input with no noise levels yet has its
source reading as noise-deducted value. The sensor shows the live value: the PV
sensor's current reading, gated and deducted, on every change of that reading
(the 5-minute slot means are the series Home Assistant records and Effy
publishes). It is recorded by Home Assistant like the other Effy sensors, is
published in the contract below and serves the surplus calculation. With the
switch off nothing else Effy shows changes.

The series has a history. On a fresh install Effy reads, once and by itself, the
raw states of each PV sensor that the recorder still holds (never earlier than
the recorder's retention, and not more than the history days), gates and deducts
every reading, averages it per 5-minute slot, time-weighted, and writes the
means as a one-time write (5-minute rows, and the hourly rows of the whole
hours); rows that are already stored and equal are not written again. A series
that already reaches back to the start of that window is used as it is and
nothing more is read. While the switch is off and the recorder holds fewer days
than the history days, the daily refit of the noise levels is followed by the
same write for the whole available window, so the series stays consistent with
the current levels; with the switch on the levels are frozen and nothing is
written again until **Re-calculate History** learns them anew. A PV input that
has no levels yet (the switch set on at setup, an added or renamed input) is
learned once a day until it has them, whatever the switch says and even after
the window is full; the levels of the other inputs do not change. Only this
series is written: stored effective rows, the Loss, the PV share and every other
series stay as they are and change only on Re-calculate History. Before the
recorder's retention there is nothing to read, and the smoothed series stand.

### PV share now

With a PV input or an EPS sensor in the configuration, Effy also creates
`sensor.effy_pv_share_now` ("PV share now"): the part of the outputs that PV and
the EPS input fed, in percent (0 to 100, unit `%`). For every 5-minute slot

```
share = 100 × (effective PV + effective EPS input) / (all effective inputs)
```

where the effective inputs are the effective values of every PV input, the EPS
input, grid import and discharge, all in W. Because the effective inputs add up
to the outputs (see "How the algorithm works"), this is the part of what left
the system that PV and the EPS input supplied. A slot in which nothing fed an
output is 0 %, not a gap.

- **The hourly value is energy-weighted**: the PV energy of the hour over the
  energy of all inputs, not the mean of the twelve slot percentages. An hour
  with 100 % of 100 W and 0 % of 300 W is 25 %, not 50 %.
- **Slot-local, by design.** Effy cannot observe which input fed which output.
  PV that charged the battery and comes back as discharge counts as discharge in
  the slot in which it is discharged, not as PV. The share therefore tells you
  where each slot's energy came from, not where the energy of the day ultimately
  came from.
- The statistics of the series are written like those of an effective sensor,
  and a history recalculation fills the history of a new entry.

### PV sum now and PV energy

With at least one PV input in the configuration (see "Configuration") Effy
creates the PV sum and the PV energy sensors. An entry without a PV input has
none of them, and the ones an earlier configuration created are removed from the
entity registry (their statistics stay).

| Sensor | Entity ID | What it is |
| -- | -- | -- |
| Effective PV Sum now | `sensor.effy_effective_pv_sum_now` | The effective values of all PV inputs added up per slot, in W (a kW input is converted). The EPS sensor and the BMS inputs are not in it. Written like an effective series; a history recalculation fills its history |
| PV energy today, per PV input | `sensor.effy_<slug>_delta_integral_today` | The energy of one PV input since local midnight, in Wh or kWh like the input's effective sensor |
| PV energy today, all PV | `sensor.effy_pv_deltasum_integral_today` | All PV inputs added up, in kWh, since local midnight |
| PV energy total, all PV | `sensor.effy_pv_deltasum_integral_total` | All PV inputs added up, in kWh, since the running total began |

The energy sensors are `total` sensors with device class energy, so the Energy
dashboard and the statistics cards can use them. The two *today* kinds start at
0 at local midnight and carry a `last_reset` for it; the *total* kind never
resets.

An example. A PV input of 600 W and a second of 0.4 kW (400 W) with the system's
outputs at 900 W: the loss is 100 W and each input takes half of it. The
effective values are 550 W and 0.35 kW, the PV sum is 900 W, and in a full hour
the energy sensors gain 550 Wh, 0.35 kWh and 0.9 kWh. With the outputs at 700 W
the loss is 300 W, the effective values are 450 W and 0.25 kW, the sum 700 W.

**What the energy sensors count.** Not the energy of the slot clock, but what
each recalculation *changed*. Every run (the job after each 5-minute slot, the
history button, the full recalculation) compares the effective values it writes
with the ones that are stored, adds up `(new − stored) × 5/60 h` over the rows
it wrote (the new value alone where there was no row), and books that into the
sensors once the write has succeeded. Two consequences:

- **A new slot books its own energy** shortly after the slot closed, when the
  recorder has compiled it. The statistics of these sensors are compiled by Home
  Assistant from their states, so they are one slot late against the physical
  slot, and the *change* of an hour (the statistic type `change`) is what was
  booked while that hour lasted: the hour 03:00 holds the slots 02:55 to 03:50,
  not 03:00 to 03:55.
- **A correction lands in today.** If you correct the history of an input and
  press the history button, or the formula changes the effective values of
  earlier days, the difference is booked at that moment, not into the days it
  belongs to. The *today* sensors can therefore go below 0 after a correction
  (an input whose 1550 Wh of the last three hours turned out to be 0 changes a
  *today* of 1000 Wh to −550 Wh), and the *total* shows the corrected energy
  again.

The combined sensors are always the per-input sensors added up: after a booking,
*today, all PV* is the sum of the per-input *today* sensors in kWh.

**The history.** Effy writes the statistics of these sensors once, the *delta
derivation*, after a full history recalculation (the entry's setup starts it by
itself when it is needed, see below): for a sensor without statistics it writes
the running total of all rows of the history and, per row, the energy since
local midnight of the row's day, from the stored rows of the effective series.
From then on Home Assistant compiles them and Effy writes none. A sensor stays
unavailable until its base (the last derived row) is written.

**When Effy recalculates by itself.** The entry keeps a *formula signature* in
its data: the PV inputs, the grid import, discharge, charge and grid export
counters, the EPS sensor, the additional sensors and the household import and
export, the sensors that decide what the history is. At setup Effy compares it
with the one the entry stored. If they differ, or none is stored (every existing
entry once, after the update that brought these sensors), Effy runs the full
history recalculation and the derivation in the background and stores the new
signature last. Changing anything else (the history days, the SoC sensor and its
limits, the noise switch and its offset percentile, the debug export) starts
nothing.

When the PV inputs change, the two combined sensors are written again as the
addition of the configured inputs' per-input statistics, and the per-input ones
of the inputs that stay are not touched. **A known limit of that rewrite:** the
first row of every per-input series only fixes where the addition starts, so the
energy of the oldest slot of the history (5 minutes of PV) is missing from the
combined statistics afterwards: the combined *total* is that much short from its
first row on, and the combined *today* is short for the rows of the oldest day
only. The live sensors continue from the last row, so the *total* sensor is
short by the same amount.

### Household consumption now

With a household import sensor configured (see "Configuration"), Effy also
creates `sensor.effy_household_consumption_now` ("Household consumption now"):
the power the household used, in W (device class power, state class
`measurement`). For every 5-minute slot

```
consumption = max(0, hi − he + sys_export + eps_out − sys_import)
```

where `hi` and `he` are the household import and export, `sys_export` and
`sys_import` the battery system's grid export and grid import counters and
`eps_out` the positive part of the EPS sensor (energy that leaves the system
through the EPS port counts as household use). Every term is converted to W
first, so a sensor in kW and one in W add up. Example: `hi` 300 W, `he` 0,
`sys_export` 200 W, `eps_out` 50 W, `sys_import` 100 W: 450 W.

- **The balance is at the system's AC port.** The house sits on the grid side of
  the port, behind the household meter; what the meter and the port's flows
  leave over is what the house used. For that reason all terms are the series
  *before* the loss is distributed (derived power for an energy counter,
  smoothed for a power sensor), never the effective values: the loss share of an
  input does not exist at the port. The EPS input is **not** subtracted, and PV,
  discharge and charge are not in the formula.
- **A slot without a household import value has no row.** Any other missing term
  counts as 0. A power sensor that is an input, the household import included,
  has a gap of up to two 5-minute slots bridged first and a longer one stays a
  gap; an output is not smoothed, so a gap in the system's grid export counts as
  0 in its slots.
- **A result below 0 is 0**, not negative: meter noise and the timing offset
  between the household meter and the system's counters can make the sum
  negative.
- **A signed household import.** A power sensor for the household import with no
  household export sensor is read with its sign: the positive part is `hi`, the
  negative part `he`. With a household export sensor each sensor is taken as it
  is and a negative reading counts as 0; an energy counter with no export sensor
  has `he = 0`.
- The sensor is in no loss, effective, share, standby, efficiency or battery
  calculation: the effective sensors are the same with and without the household
  sensors. Its statistics are written like those of the PV sum, a history
  recalculation fills the history of a new entry, and it is removed from the
  entity registry when the household import is removed from the options (its
  statistics stay).

### Household consumption today and total

With a household import sensor configured, Effy also creates two energy sensors
for the consumption above, `sensor.effy_household_consumption_today` ("Household
consumption today") and `sensor.effy_household_consumption_total` ("Household
consumption total"). Both are in kWh, device class energy, state class `total`,
so Home Assistant compiles their statistics and the Energy dashboard can use
them: the energy of any period is the change of its statistics.

- **Today** has a `last_reset` at local midnight that Effy resets at wall-clock
  midnight; **total** has none and only grows (or is corrected).
- **How they are booked.** They are not an integral of the power sensor's
  states. Whenever Effy writes rows of the consumption power series, the energy
  by which it changed the stored rows, `(new − stored) × 5/60 h`, is added to
  both at the time of the write; a row that is already what Effy would write
  adds nothing and a run that writes nothing books nothing. A slot's energy is
  therefore booked when its row is written, after the slot has ended: the
  sensors are **one slot late**, as are the live value of the power sensor and
  the PV delta integrals. The energy of an hour shows in the change of that
  hour.
- **They follow corrections.** A recalculation (the button, the recalculation
  after a change of the formula) that changes rows of the consumption series
  books the difference: more energy for a slot that turned out higher, less for
  one that turned out lower. *Today* may therefore go below 0 for a while.
- **History.** At the first full recalculation Effy derives the history of both
  from the stored consumption rows, once: 5-minute rows where they exist, hourly
  rows further back, hourly rows only for closed hours. The sensors are
  `unavailable` until that is written. A change of the household import or
  export, the grid import or export counter or the EPS sensor changes the whole
  consumption series, so the full recalculation starts by itself and both are
  cleared and derived again from the new rows (unavailable meanwhile, then the
  new base); another change of the formula keeps them.
- They exist while a household import is configured and are removed from the
  entity registry when it is removed (their statistics stay). They are not part
  of the published list yet.

### Standby power

If at least one **BMS input** is configured, Effy also creates
`sensor.effy_standby_power` (**Standby power**, W, state class measurement,
recorded like every Effy sensor): the power the battery system itself draws to
keep running. The standby stays inside the loss above; this sensor only reads it
separately, so every other `effy_*` series is unchanged. Without a BMS input the
sensor does not exist.

How it is read (ADR-018): a BMS counter that reports in coarse steps (for
example 10 Wh) jumps once per step. When two consecutive jumps of the same BMS
input are exactly one step each, and nothing else — no PV input, no output, no
other BMS input — showed any flow from just before the first jump until just
after the second, the time between them is a *drain interval*: the standby
energy of one step divided by that time is one standby power value. An interval
is confirmed 125 minutes after its second jump, so that a counter that reports a
load late has redistributed it first. Each confirmed interval moves the state by
5 %: `new = 0.95 · old + 0.05 · value`. A BMS fed from the grid is found the
same way; no option names the drain source. A BMS input that reports power (W)
works too: an isolated reading above 0 is a jump, two consecutive readings above
0 are sustained power and break the chain.

The sensor is **unavailable** (not unknown, and never an invented default) until
the first interval has counted. It is rounded to 0.1 W and has these attributes:
`last_counted_value`, `last_drain_interval_end`, `drain_source`,
`counted_intervals`, `first_processed_slot` and `last_processed_slot`.

After a restart the estimate and its counters come back from Home Assistant's
restored state; Effy then replays the last 24 hours of BMS jumps and slot
statistics inside its first slot job (it never blocks Home Assistant's startup),
which gives the same result as uninterrupted operation. A downtime longer than 3
days loses the intervals that would have been confirmed in the gap.

`first_processed_slot` is the first slot the estimate was evaluated from since
it began, and it is kept across restarts; with `last_processed_slot` it tells
what the estimate can contain. The **Re-calculate History** button resets the
standby estimate and replays it over the whole history window (the shorter of
`max_history_days` and the recorder's retention), like the efficiency estimates,
so after a press `first_processed_slot` is the start of that window. A rebuild
replaces an estimate learned earlier by the one the window gives; if no interval
counts in the window the sensor is unavailable until one does. It does not
rewrite the sensor's past: that is the recorder's record of its live state, and
an earlier Effy may have recorded a burst as the standby (233 W where 1.8 W was
held, for 2.4 days). The charge and discharge efficiency and the loss fit
therefore take no recorded standby that lies more than 50 % from the estimate
Effy holds: such a slot counts nothing in them, as a slot without a standby
value (ADR-018 Amendment 2026-12-21). If your BMS reports in a unit that jumps
rarely (hours between jumps), the estimate is slow to appear.

---

## For other integrations

`sensor.effy_recalculated_from` is the one Effy sensor with a fixed entity ID.
Besides its state (the earliest slot touched by the latest recalculation) it
publishes Effy's configuration as attributes, so another integration can find
Effy's sensors and the history length by reading a single entity instead of
asking the person to pick them (ADR-021, ADR-029). The sensors are published as
**groups**: one group per distinct combination of attributes, with the entity
IDs of the sensors that have exactly these attributes. A reader picks the group
that describes what it needs and takes the entity IDs from it:

```yaml
schema_version: 2
max_history_days: 28
sensors:
  - series: derived
    quantity: power
    scope: source
    span: slot
    role: household
    direction: input
    function: household_import
    aggregations: [mean, state]
    sensors: [sensor.effy_house_import_power]
  - series: effective
    quantity: power
    scope: source
    span: slot
    role: pv
    direction: input
    function: pv
    aggregations: [mean, state]
    sensors: [sensor.effy_pv_north, sensor.effy_pv_south]
  - series: effective
    quantity: power
    scope: combined
    span: slot
    role: pv
    direction: input
    function: pv
    aggregations: [mean, state]
    sensors: [sensor.effy_effective_pv_sum_now]
  - series: effective
    quantity: energy
    scope: combined
    span: today
    role: pv
    direction: input
    function: pv
    aggregations: [state, sum, change]
    sensors: [sensor.effy_pv_deltasum_integral_today]
  - series: consumption
    quantity: power
    scope: system
    span: slot
    role: household
    direction: output
    function: consumption
    aggregations: [mean, state]
    sensors: [sensor.effy_household_consumption_now]
  - series: charge
    quantity: efficiency
    scope: system
    span: slot
    role: bms
    direction: output
    function: efficiency
    aggregations: [mean, min, max]
    sensors: [sensor.effy_charge_efficiency]
sources:
  sensor.house_import: [sensor.effy_house_import_power]
  sensor.pv_north: [sensor.effy_pv_north]
  sensor.pv_south: [sensor.effy_pv_south]
```

(An excerpt: a real list has a group for every kind of Effy sensor that exists.)
Every group has every key, always. Groups are sorted by the values of their
attributes in the order below, and the entity IDs in a group and in a `sources`
list are sorted too.

| Key | Meaning |
| -- | -- |
| `schema_version` | Raised only when an existing key or its meaning changes; new keys and new values do not raise it. Version 2 is the grouped contract described here; version 1, a flat list with one entry per sensor, was never read by anybody |
| `max_history_days` | The configured number of history days |
| `series` | Which stage or estimate of the data the sensor stands for: `effective` (the value after the loss is distributed, and the energy booked from it), `derived` (power derived from an energy counter), `smoothed` (a power sensor with short gaps bridged), `standby`, `charge`, `discharge`, `battery`, `roundtrip`, `capacity` (the estimates of the battery system), `pv` (the PV share), `consumption` (the household's consumption), `noise_deducted` (a PV input's readings with its noise level gate applied and its noise level offset deducted, ADR-030) or `loss` (the loss fit of the battery system, ADR-030). The value never repeats the quantity |
| `quantity` | What the sensor measures: `power` (W), `energy` (kWh), `efficiency`, `capacity` (kWh the battery holds, an estimate), `share` or `count` (a number of elements) |
| `scope` | How much of the system it covers: `source` (one configured sensor, listed under it in `sources`), `combined` (the addition over several sources of one kind, for example all PV inputs) or `system` (the system as a whole). `combined` and `system` sensors are in no `sources` list |
| `span` | The time one value covers: `slot` (one slot), `today` (since local midnight) or `total` (since the running total began) |
| `role` | `pv`, `bms`, `eps`, `other` or `household`; every output of the battery system is `bms`. `eps` is the EPS/UPS sensor, neither a PV string nor a BMS counter; `other` is an additional sensor; `household` is a household meter and everything computed from it |
| `direction` | `input` or `output`. `both` is a *signed* series: the smoothed series of the EPS/UPS sensor (positive while energy leaves the system through the port, negative while it enters) and the smoothed series of a household import meter that has no household export sensor (positive from the grid, negative to it). `unknown` is a series of an additional sensor: Effy does not know which way its energy flows |
| `function` | Which counter or kind of sensor it is: `grid_import`, `discharge`, `charge`, `grid_export` (the counters of the battery system; pick a counter by this), `pv` (a PV input and the sums and energies made from PV), `eps`, `household_import`, `household_export`, `consumption`, `standby`, `efficiency`, `capacity`, `share`, `loss_fit`, or `unknown` for an additional sensor |
| `aggregations` | The aggregations the sensor's **short-term** statistics offer, i.e. the `types` to pass to `statistics_during_period`: `mean` and `state` for the series Effy writes, `mean`, `min` and `max` for the standby, efficiency, capacity and loss fit sensors, `state`, `sum` and `change` for every energy sensor |
| `sensors` | The sorted entity IDs of the sensors of the group |

`sources` maps each configured source sensor to the Effy sensors that depend on
it, so a reader that holds a source sensor finds its Effy sensors without
searching the groups. A source with no Effy sensor has no key.

- **The EPS/UPS sensor** (ADR-026) has two sensors, both with role and function
  `eps`: its `effective` series (`direction` `input`) is the effective value of
  the input half, never negative and 0 while the port exports; its `smoothed`
  series (`direction` `both`) is the signed value with short gaps bridged. A
  reader that does not know the values `eps` and `both` ignores them.
- **An additional sensor** (ADR-028) has one sensor: `series` `derived` (an
  energy counter) or `smoothed` (a power sensor), `role` `other`, `direction`
  `unknown`, `function` `unknown`. A reader that picks by role, direction or
  function never selects it; one that does not know these values ignores it.
- **The household** (ADR-029): the import and export meter sensors have role
  `household` and function `household_import` and `household_export`, the
  consumption power and the two consumption energies (since midnight and in
  total) series `consumption`, function `consumption`, scope `system`.
- **The PV energy** (ADR-027) is quantity `energy` with series `effective`: one
  sensor per PV input (scope `source`, span `today`) and two for all PV together
  (scope `combined`, spans `today` and `total`).
- **The noise-deducted series** (ADR-030) of a PV input is series
  `noise_deducted` (quantity `power`, scope `source`, role `pv`, direction
  `input`, function `pv`), one sensor per PV input, listed under it in
  `sources`. A reader that does not know the value `noise_deducted` ignores it.
- **The fixed entity IDs** of the sensors there is one of are symbols of
  `effy_exports.py` (the PV sum, the PV share, the PV energy, the standby power,
  the efficiencies, the loss fit and the household consumption); a reader may
  name them directly instead of picking a group.
- **Which sensors are listed:** every Effy sensor that exists, except
  `sensor.effy_recalculated_from` itself. A sensor that is created late (its
  source had no state at startup) is listed from the next recalculation on.
- **One signal:** the sensor is updated as the *last* step of every
  recalculation (the 5-minute job and the manual history rewrite), after the
  statistics and the sensors' states are final, and it fires a `state_changed`
  event every time, even for an equal timestamp. Subscribing to this one entity
  is enough; the attributes are refreshed in the same write.
- **After a restart** every Effy sensor comes back with its last state. This
  sensor also keeps its attributes and marks them with `restored_as_of` (when
  the data was last written) and `restored_at` (when it was restored) until the
  next recalculation, normally within five minutes. The very first start has no
  `sensors` or `sources` attribute: read its absence as "not ready yet". After
  the update to version 2 the restored attributes are still the old ones until
  that first recalculation; compare `schema_version` with your copy.
- **Size:** the attributes are recorded; Home Assistant stores no attribute set
  above 16 KiB. A fully configured system (all four counters of the battery
  system, the EPS sensor, a household import and export, and entity IDs of 40 to
  50 characters) reaches that at roughly 30 configured sources; shorter entity
  IDs fit more. Every source is listed twice, in its group and in `sources`.

### The published entries

Every kind of Effy sensor and the attributes its group carries (ADR-029). A row
is published for each sensor of that kind that exists: the table lists the
groups a fully configured system has, and a configuration with fewer sensors has
fewer groups. Where a cell has several values (`effective / derived / smoothed`)
each is a group of its own. Which of them a sensor has depends on its kind: an
energy counter has the `derived` series (the power derived from it), a power
sensor the `smoothed` one, and an input also the `effective` one, the value
after the loss is distributed. An output has no `effective` series.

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
| Calculated battery capacity | capacity | capacity | system | slot | bms | output | capacity |
| Loss fit | loss | count | system | slot | bms | output | loss_fit |
| Effective PV Sum now | effective | power | combined | slot | pv | input | pv |
| PV energy today, per PV input | effective | energy | source | today | pv | input | pv |
| PV energy today, all PV | effective | energy | combined | today | pv | input | pv |
| PV energy total, all PV | effective | energy | combined | total | pv | input | pv |
| PV share now | pv | share | system | slot | pv | input | share |
| Household import meter | derived / smoothed | power | source | slot | household | input (`both` if signed) | household_import |
| Household export meter | derived / smoothed | power | source | slot | household | output | household_export |
| Household consumption now | consumption | power | system | slot | household | output | consumption |
| Household consumption today | consumption | energy | system | today | household | output | consumption |
| Household consumption total | consumption | energy | system | total | household | output | consumption |

The three PV energy rows and the PV sum are the sensors of "PV sum now and PV
energy" above; their entity IDs are fixed symbols of `effy_exports.py`.

### Charge and discharge efficiency

With the grid import and the charge counter configured Effy creates
`sensor.effy_charge_efficiency` (**Charge efficiency**); with the discharge and
the grid export counter `sensor.effy_discharge_efficiency` (**Discharge
efficiency**). Both are in **%** on a 0 to 100 scale, rounded to 0.1, with state
class measurement and no device class; Home Assistant's recorder keeps their
`mean`, `min` and `max`, Effy writes no statistics for them. A pair that is not
configured means no sensor.

What they measure (ADR-023): how much of the energy that enters the battery
system on one side comes out on the other, counted only in *pure* slots. A
5-minute slot is a pure charge when exactly the grid import and the charge
counter show flow (no PV input, no other counter), a pure discharge when exactly
the discharge and the grid export counter do. A slot counts when it and the
slots on both sides of it are pure of the same kind, so the first and the last
slot of a run never count; it must also be at least **125 minutes old** (late
counter jumps have been redistributed by then), have a recorded
`sensor.effy_standby_power` value, and its input must be larger than its standby
energy. Charge efficiency is the charge counter ÷ (grid import − standby),
discharge efficiency the grid export counter ÷ (discharge − standby). The
estimate fades: every kWh of gross input multiplies what was counted before by
0.95, so recent slots weigh more. It is not capped: a value above 100 % is shown
as it is, and usually means the standby is over- or underestimated.

Both sensors are **unavailable** (not unknown) until their first measurement and
until the standby power sensor has its first value. Their attributes are `basis`
(`measured`, see below), `last_counted_value` (the last counted slot on its own,
in %), `last_counted_end`, `counted_kwh` (gross input counted since the estimate
began), `counted_runs` (pure runs that counted at least one slot),
`first_processed_slot` (the first slot the estimate was evaluated from since it
began, kept across restarts) and `last_processed_slot`.

**With the switch "Deduct the PV noise" on** (ADR-030 Amendment 2026-12-21) the
two sensors show the efficiency of the energy path *without PV* as the loss fit
measures it, not the pure-run ratio: the charge efficiency is the loss factor of
the grid import times that of the charge counter, the discharge efficiency that
of the discharge counter times that of the grid export, both from stage 1 of the
loss fit (the slots without PV; see "Loss fit"). The constant losses and the
standby are not part of it: they are shown on the loss fit sensor. The loss fit
is bounded, so these values never exceed 100 %. The attribute `basis` says which
one you see: `loss_fit`, with `measured_value` (the pure-run estimate, for
comparison), `loss_factors` (the two factors by entity ID) and `loss_fit_slots`
(the fewest slots one of them rests on), or `measured` while stage 1 has no fit
for a counter of the path (the pure-run value stays then). The sensor is
available as soon as either has a value. With the switch off nothing changes.

Because a counter that does not tick is redistributed backwards over up to two
hours when it next ticks, the idle counters of a short charge or discharge show
a small flow in every slot of it. A counter whose energy in a slot is below 5 %
of the slot's largest counter therefore does not count as flowing, and a slot
whose input is not larger than the counter's **resolution** (its smallest jump,
learned from the counter's own steps, for example 0.01 kWh) does not count
either: that is one tick or less spread over a gap, not a measurement. After a
restart both sensors come back from Home Assistant's restored state, and Effy
catches up the slots it missed, at most the last 3 days, inside its first slot
job.

A history recalculation (the button) resets both estimates and replays them over
the window `min(max history days, recorder keep_days)` from the statistics the
recorder holds, so a changed configuration shows its own values at once; slots
without a standby value in that window simply do not count.

### Battery and roundtrip efficiency

With charge and discharge counters and a SoC sensor configured, Effy creates
`sensor.effy_battery_efficiency`; it is unavailable until a band inside the
BMS's SoC range has a measurement and does not wait for standby. Its value is
the combination of the per-band efficiencies below, restricted to the bands that
lie wholly inside the range of the optional minimum and maximum SoC sensors (all
bands without them). Its attributes include `first_processed_slot`,
`last_processed_slot` and the efficiency per 5-point band of the state of
charge: `efficiency_per_band` (in %, `null` until a band has a measurement),
`counted_kwh_per_band` and `episodes_per_band`, keyed `"0-5"` to `"95-100"` (100
is in the last band). A band is measured over **episodes**, from the raw states
of the SoC sensor and of the charge and discharge counters: while the SoC is
inside the band and its episode is open, the band counts every kWh that the
counters show going in and out. A band from 50 points on ends its episode, and
recalculates its value, when the SoC falls below its low bar; a lower band when
the SoC rises to its upper bar. An episode begins when the SoC comes back to the
band's side after having been beyond the bar, so the first, partial one is never
measured. A closed episode is one measurement, Σ discharge ÷ Σ charge, faded at
5 % per kWh; it needs no capacity (it starts and ends at the same bar), and
`counted_kwh_per_band` is the kWh in of the counted episodes. An episode whose
energy cannot be told (a counter that is unavailable for longer than 5 minutes,
went down or has no data) or that a gap or a missing SoC interrupts is not
counted. A state of the SoC sensor or of a counter that is not a number and
lasts at most 5 minutes is ignored: the value before it holds. When charge,
battery and discharge efficiencies all exist, Effy also creates
`sensor.effy_roundtrip_efficiency`, the product of those three published values
(with the switch on, the charge and discharge values of the loss fit, as above;
the attributes `charge_basis` and `discharge_basis` say which basis each has,
`measured` or `loss_fit`; the battery efficiency is always measured); it is
unavailable whenever any component is unavailable, and its
`first_processed_slot` is the later of the first slots of the run and battery
estimates, from where all three factors are covered. Both sensors are percent
measurements recorded by Home Assistant with `mean`, `min` and `max`, and both
restore their machine state after a restart.

The roundtrip estimate runs slightly high because battery-fed standby is counted
as output by battery efficiency while discharge efficiency removes standby only
inside pure discharge runs.

A history recalculation (the button, and the one that follows a change of the
formula) also resets the battery efficiency and the calculated battery capacity,
which are one machine, and replays them over the same window,
`min(max history days, recorder keep_days)`. Bands that the replay measured
nothing in, or found no capacity for, keep their earlier estimate. The roundtrip
efficiency follows both rebuilt estimates. If the replay fails the previous
estimate stays and the recalculation still succeeds.

### Calculated battery capacity

With the same inputs as the battery efficiency (charge and discharge counters
and a SoC sensor), Effy creates `sensor.effy_battery_capacity_calculated`: the
energy that 100 SoC points hold, in kWh, as Effy's own measurements imply. It is
**not** read from the battery and it changes neither the battery efficiency nor
any other sensor; the value is a measurement, recorded by Home Assistant with
`mean`, `min` and `max`, and published like the battery efficiency (series,
quantity and function `capacity`, see "For other integrations").

**Why crossings.** The efficiency above is measured over episodes, which start
and end at the same bar and therefore say nothing about capacity. The capacity
is measured over **crossings**: the SoC going once through a whole 5-point band,
bar to bar, in one direction (a *rise* or a *fall*), with the energy the
counters count meanwhile. A rise opens when the SoC steps into the band from
below its low bar (at most 1 point above it) and closes when a step reaches the
upper bar (at most 1 point above it); it is cancelled if the SoC falls below the
low bar first. A fall is the mirror image; 100 is the last band's upper bar, and
band 0 has no crossing. A step that lands further away than that (the sensor
sometimes goes 41 → 2 → 5 → 42 within a second), a gap and a counter that is
unavailable or goes down cancel or discard it, as for the episodes.

**Pure crossings only.** A rise counts only if the discharge counter rose by at
most a single resolution step during it, a fall only if the charge counter did
(the resolution is the one learned for the efficiency; until it is known it
counts as 0, so on a fresh install any reading of the other counter invalidates,
and a history recalculation keeps the value from before it where the replay
learns none); otherwise the energy of both directions is mixed and tells
nothing. On the real battery this matters: without the rule the high bands
report a loss of 25 % per kWh and a capacity far too high.

**The fit.** Every band keeps, faded at 5 % per kWh moved, the sums of
`Σ charge − Σ discharge = C · ΔSoC/100 + k · (Σ charge + Σ discharge)`: `C` is
the band's **rated capacity** (kWh per 100 points) and `k` the loss per kWh
moved, the two unknowns of a small linear system. A band has a capacity once it
has at least 2 rises and 2 falls. The sensor's value is the mean of the rated
capacities of the bands that lie wholly inside the BMS's minimum and maximum SoC
(all bands without those sensors), **weighted by each band's kWh moved**; it is
unavailable until such a band has a capacity, and it follows a change of a limit
at once. Its attributes: `capacity_per_band` and `loss_per_kwh_per_band` (`null`
until a band has them), `crossings_per_band` (rises and falls),
`counted_kwh_per_band`, `loss_per_kwh` (%), the bounds `capacity_from_discharge`
(at least what the falls gave out per 100 points) and `capacity_from_charge` (at
most what the rises took in), `counted_crossings`, `counted_kwh`,
`first_processed_slot` and `last_processed_slot`. Expect the first days to be
noisy: a crossing is 4 to 6 points of a sensor that moves in whole points; the
kWh weights and the history recalculation (up to the same window as above) carry
it.

**A stack change.** When battery modules are added or removed the capacity
changes at once. With the optional **installed capacity sensor**, every change
of its value (compared at the start of each 5-minute slot, so a short flicker or
an `unavailable` is ignored) cancels the crossings that are open and rewrites
the sums as the new battery would have measured them: the capacity is multiplied
by new ÷ old and the loss per kWh stays. The history holds the sensor's states,
so a recalculation passes through a change at the right moment. Without that
sensor nothing is adjusted and only the fading follows the change. The
efficiency is never touched.

The state (the open crossings, the sums, the last installed value) is stored
with the battery state and restored after a restart. A history recalculation
replays it with the battery efficiency; a band that the replay found no capacity
for keeps its earlier sums, rewritten to the installed capacity the replay ends
with.

### Loss fit

With a BMS input configured, Effy creates the diagnostic sensor
`sensor.effy_loss_fit` ("Loss fit"), so that the numbers of ADR-030 can be
judged on the live system. Effy measures a loss factor `a` (at most 1) and a
constant loss `c` (at least 0) for the grid import and the discharge, and a loss
factor `a` for the charge and the export, from the balance of every slot with
the standby power as the system's own consumption, and a loss factor `a` and a
noise offset for every PV string. A slot with flow at the EPS port, a heating
burst or an implausible standby is left out. The fit is only measured: it is
applied to no value. It is bounded to what is physically possible.

*Two stages* (ADR-030 Amendment 2026-12-21). A slot in which every PV string is
0 after the noise cut-off (the noise-deducted value, with the switch on or off)
is a **stage 1** slot; a slot in which at least one is above 0 is a **stage 2**
slot. **Stage 1** fits the grid import, discharge, charge and export on the
stage 1 slots alone, and those values are **pinned**. **Stage 2** fits the PV
strings on the stage 2 slots with the pinned values taken as known. A PV string
has **no constant loss**: its noise offset is optimised instead (see below).
Without PV only the product of the two factors of a path (grid import and
charge, discharge and export) is told, not their split; the charge and discharge
efficiency use that product. A counter that was never active in a stage 1 slot
has nothing to pin and is fitted in stage 2 with the strings; with no stage 1
slot at all stage 2 is the joint fit of everything. After the update that
introduced the stages Effy replays the history window once (the stored joint fit
cannot be split by stage).

The state is the number of elements (inputs and outputs) with a fit; the sensor
is unavailable until the first fit. The attributes are `fitted_on` (the date the
intervals were drawn for), `stage_1_slots` and `stage_2_slots` (the slots of
each stage in the days the intervals are drawn from, at most the history days
plus one), `stage_2_pinned` (the counters stage 2 held at their stage 1 values),
`inputs` and `outputs`, each keyed by the entity ID of the source sensor:

- per input: `a`, `c` (not for a PV string), `slots` (the slots of its stage it
  rests on), `stage` (1: fitted without PV and pinned; 2: a PV string, or a
  counter stage 1 had nothing for), `a_interval` and `c_interval` (a 95 %
  interval, a bootstrap over whole days of the input's stage; the intervals of
  stage 2 are **conditional on the pinned stage 1 values**; the random seed is
  derived from `fitted_on`, so the same date gives the same intervals) and
  `a_at_bound` and `c_at_bound` (whether the value sits at its bound);
- per output: `a`, `slots`, `stage`, `a_interval` and `a_at_bound`;
- per PV string also `noise_level_gate`, `noise_level_offset` and
  `noise_histogram`: the histogram of the per-slot maxima of its awake silent
  slots, in 1 W bins from 0 to 60 W (index 0 is 0 W, index `k` is the bin up to
  `k` W) and one last bin for everything above, from which the gate is taken. A
  string with noise levels but no fit has only these three;
- per PV string with noise levels, as soon as stage 2 has a fit,
  `noise_offset_fitted`, `noise_offset_fitted_interval` and
  `noise_offset_fitted_at_bound` (at 0 or at its gate): the offset that fits the
  stage 2 slots best, searched between 0 and the gate with the loss factor, in
  the unit of the sensor. **It is a recommendation next to the learned
  `noise_level_offset`: Effy never applies it.** The levels stay frozen while
  the switch is on and change only on Re-calculate History. Strings that are
  active together are told apart only weakly, so their fitted offsets can pull
  against each other and have wide intervals: read them together.

The attributes also hold `noise_offset_search`, the daily scoring of the offset
percentile described in the next section (reported only, never applied).

The fit, the noise levels and the histogram are refreshed together, on the
schedule of the noise levels: with the switch "Deduct the PV noise" off, once a
day until the recorder holds the history days; once the switch is on, only on
Re-calculate History. The first values appear after a start. The sensor is
recorded like the other Effy sensors (state class measurement, `mean`, `min` and
`max`) and published as series `loss`, quantity `count`, function `loss_fit`,
role `bms`, direction `output` (see "For other integrations").

### Which offset percentile fits your site?

The noise level offset percentile `d` (option, default 20) decides how much of a
PV string's noise Effy deducts. Once a day (at the first job of the local day,
after Re-calculate History and after you change the search, the scoring slots or
`d`) Effy tests which `d` would have fitted your site best and puts the answer
on `sensor.effy_loss_fit` as the attribute `noise_offset_search`. **It only
reports: the best candidate is never applied, the `d` you set stays what Effy
uses.** Change the option yourself if you agree. While the levels are not frozen
the new `d` applies from the next daily discovery; once the history window is
full or the noise switch is on, press **Re-calculate History** to apply it.

*The score.* For a candidate `d`, each day is judged with only what the days
before it show: the noise levels (gate and offset at percentile `d`) and the
bounded loss fit of the days before are applied to that day, and the score is
the sum of the squared residual (W²) over the day's scored slots, so a `d` that
is too low pays for the noise it lets through and one that is too high pays for
the real PV it takes away. Lower is better. Which slots are fitted and scored is
the option **Offset percentile scoring slots**:

- **PV slots only** (default): slots with a PV reading and no grid import or
  discharge, noise-only slots included. Only PV feeds the outputs there, so a
  level error cannot hide behind the large grid and battery flows, and the
  candidates are separated clearly (on the test data the best and the worst
  differ by about a fifth).
- **All slots**: every slot with a PV reading or a grid or battery input, the
  grid import and the discharge being inputs of the fit too. Same ranking, but
  the grid and battery slots dominate the residual, so the candidates differ
  only by a percent or two (on the test data).

The first day that is scored has seven days before it, so there is no score
before the eighth day of history; a day without a scorable slot counts for
nothing. Only the 60 most recent days are scored (the noise levels and the fit
of each of them still use every day before it), which keeps the daily search
fast on a long history; `days` says how many days a score rests on. A kW PV
sensor is handled in its own unit, like the live deduction, and taken to W only
for the fit. An energy-family PV input has no noise levels and is not part of
the scoring.

*The candidates.* Effy does not try every percentile. It scores `d` = 0, 50 and
100 first and then whole percentiles, by the algorithm of the option **Offset
percentile search**:

- **Wider gap** (default): look at the best candidate so far and the gap to its
  nearest scored neighbour on each side, and score the middle of the wider gap
  (the upper one on a tie, rounded down). It ends when both gaps are one
  percentile wide, so the best candidate has a neighbour on each side. It takes
  a dozen or so candidates and does not miss a best point that lies left of the
  second best probe.
- **Two best**: score the middle between the two best candidates so far. It ends
  when that middle is already scored. It takes fewer candidates but can end
  beside the best point (a poor `d` of 0 pushes it right).

Your current `d` is scored as well, if the search has not scored it, so you can
see where your setting stands.

*The attribute.* `noise_offset_search` holds:

| Key | Meaning |
| -- | -- |
| `candidates` | `[[percentile, score], ...]` for every candidate scored, in the order of the percentile: x and y of a diagram. Empty until there are enough days |
| `best` | the percentile with the lowest score (the lower one on a tie), `null` without scores |
| `in_use` | your setting `d` |
| `algorithm` | `wider_gap` or `two_best` |
| `score_slots` | `pv_slots` or `all_slots`, the scoring slots used |
| `scored_on` | the local date of the scoring |
| `days`, `slots` | how many days and slots each score rests on |

For example, with the ApexCharts card:

```yaml
type: custom:apexcharts-card
chart_type: line
series:
  - entity: sensor.effy_loss_fit
    name: Score by offset percentile (W², lower is better)
    type: line
    data_generator: |
      return entity.attributes.noise_offset_search.candidates.map((c) => [c[0], c[1]]);
```

The curve is often flat around its minimum: percentiles whose scores differ by a
fraction of a percent are equally good. A best candidate far from 20 is worth a
look; one next to it is not worth a change.

### The contract as a file you can copy

`custom_components/effy/effy_exports.py` holds every fixed entity ID, attribute
key and value above as importable symbols, plus a `TypedDict` for each of the
two shapes. It uses only the standard library and imports nothing from Effy, so
another project can copy it verbatim into its own package and still not depend
on Effy: no import of Effy, no version pin. Effy imports the very same file, so
the copy is what Effy publishes with. Every symbol starts with `EFFY_` (the
types with `Effy`), so a copy cannot collide with your own names. It needs
Python 3.11 or newer.

Read `sensors` tolerantly: ignore keys you do not know. Compare the published
`schema_version` with `EFFY_PUBLISHED_SCHEMA_VERSION` in your copy; a larger
published value means your copy is stale and should be copied again.

## How the algorithm works

### 1 – Total loss

```
total_loss = max(0, Σ inputs + eps_in − Σ outputs − eps_out)
```

The cap at zero prevents measurement noise from producing negative losses.

`eps_in` and `eps_out` are the two halves of the optional **EPS/UPS sensor**
(ADR-026), which is one signed power sensor. In every slot Effy splits its value
`v`:

```
eps_out = max(v, 0)     → counts with the outputs
eps_in  = max(−v, 0)    → counts with the inputs and takes a loss share
```

At most one of them is not zero. Without an EPS/UPS sensor both are 0 and the
formula is the plain `max(0, Σ inputs − Σ outputs)`.

Two limits of the signed sensor:

- **Smoothing.** A gap of up to two slots in the sensor's values is bridged by
  linear interpolation on the signed series, before the split, so both halves
  see the same filled value. A gap that spans a change of sign passes through
  zero. A longer gap stays a gap.
- **Net per slot.** Effy reads the sensor's 5-minute mean, which is net. If the
  flow reverses inside one slot only the net shows, and the conversion loss of
  the larger gross flows stays inside the loss.

### 2 – Waterfall distribution

Only **non-zero** inputs participate. They are sorted **ascending by value** and
processed one by one:

```
equal_share = remaining_loss / count_of_remaining_active_sensors

if sensor_value ≥ equal_share:
    sensor gets  equal_share           → continue
else:
    sensor gets  sensor_value (→ 0)   → redistribute remainder
```

### 3 – Effective value

```
effective_value = sensor_value − loss_share    (≥ 0)
```

The invariant `Σ effective_inputs = Σ outputs` always holds, with `eps_in`
counted among the inputs and `eps_out` among the outputs.

**With the noise switch on** (ADR-030 decision 8), the value of each PV input
that enters the formula above is its **noise-deducted value**: a smoothed value
at or below the input's noise level gate counts as exactly 0, one above it as
`value − noise level offset`. The rule is applied inside the calculation, to the
smoothed value of every slot, with the levels Effy keeps for the entry; an input
that has no levels yet is used as it is. The total loss, the waterfall, the
effective values, the PV sum, the PV share and the PV delta integrals all follow
(the effective series still add up to the outputs, so the PV share falls and the
total loss with it). The derived-power and smoothed series, and the grid import,
discharge and EPS values, stay as they are. With the switch off nothing changes.

---

## Worked example

**Scenario** – one 5-minute interval, mixed units (W for PV, Wh for BMS):

| Sensor | Role | Raw value | Unit |
| -- | -- | -- | -- |
| PV South | input | 153 | W |
| PV East | input | 60 | W |
| PV North | input | 7 | W |
| PV Garage | input | 0 | W |
| BMS bat import | input | 5 | Wh |
| BMS grid import | input | 0 | Wh |
| BMS bat export | output | 95 | Wh |
| BMS grid export | output | 100 | Wh |

> For sensors in Wh or kWh, Effy converts the 5-minute energy delta to
> W-equivalent average power (÷ slot duration in hours) before applying the
> waterfall. W and kW sensors are used as-is. All values in the table below are
> the W-equivalent figures seen by `distribute_loss`.

### Step 1 – Total loss

```
Σ inputs  = 153 + 60 + 7 + 0 + 5 + 0 = 225
Σ outputs = 95 + 100                  = 195
total_loss = max(0, 225 − 195)        =  30
```

### Step 2 – Active inputs, sorted ascending

| # | Sensor | Value |
| -- | -- | -- |
| 1 | BMS bat import | 5 |
| 2 | PV North | 7 |
| 3 | PV East | 60 |
| 4 | PV South | 153 |

*(PV Garage = 0 and BMS grid import = 0 → excluded)*

### Step 3 – Waterfall

| Step | Sensor | Value | Equal share | Can pay? | Assigned | Remaining |
| -- | -- | -- | -- | -- | -- | -- |
| 1 | BMS bat import | 5 | 30 ÷ 4 = **7.50** | ✗ (5 < 7.50) | **5.00** *(full)* | 25.00 |
| 2 | PV North | 7 | 25 ÷ 3 = **8.33** | ✗ (7 < 8.33) | **7.00** *(full)* | 18.00 |
| 3 | PV East | 60 | 18 ÷ 2 = **9.00** | ✓ | **9.00** | 9.00 |
| 4 | PV South | 153 | 9 ÷ 1 = **9.00** | ✓ | **9.00** | 0.00 |

Both BMS bat import and PV North are too small to absorb their equal share;
their entire value is assigned as loss and the remainder cascades to the larger
sensors.

### Step 4 – Effective values

| Sensor | Raw | Loss share | **Effective** |
| -- | -- | -- | -- |
| `sensor.effy_pv_south` | 153 W | 9.00 W | **144.00 W** |
| `sensor.effy_pv_east` | 60 W | 9.00 W | **51.00 W** |
| `sensor.effy_pv_north` | 7 W | 7.00 W | **0.00 W** |
| `sensor.effy_pv_garage` | 0 W | 0.00 W | **0.00 W** |
| `sensor.effy_bms_bat_import` | 5 Wh | 5.00 Wh | **0.00 Wh** |
| `sensor.effy_bms_grid_import` | 0 Wh | 0.00 Wh | **0.00 Wh** |

**Verification:** `144 + 51 + 0 + 0 + 0 + 0 = 195 = Σ outputs ✓`

### With an EPS/UPS sensor

The same slot, if an EPS/UPS sensor reads the port as well:

- **+20 W** (energy leaves through the port): `eps_out = 20`, so
  `total_loss = max(0, 225 − 195 − 20) = 10`, and the effective values add up to
  `215 = 195 + 20`.
- **−15 W** (another inverter feeds the port): `eps_in = 15` is a fifth active
  input, so `total_loss = max(0, 225 + 15 − 195) = 45`. The EPS input takes 11 W
  of its 15 W (effective value 4 W), and the effective values add up to
  `195 = Σ outputs`.

---

## History recalculation

Press the **Re-calculate History** button (under the Effy device in the
Integrations panel, category *Diagnostic*) to reprocess up to `max_history_days`
of 5-minute statistics.

The same loss-distribution algorithm is applied to each 5-minute slot. Existing
statistics for the `effy_*` sensors are **overwritten**, which is useful after
first installation or after changing the sensor list.

### The button and the PV noise (ADR-030)

Re-calculate History is the one moment the PV noise levels change once the
**Deduct the PV noise** switch is on, and the one moment the stored slots follow
the switch. It first **relearns the noise levels** of every PV input from the
window the recorder holds, with the switch on or off, and keeps them for the
entry. The run then reads the PV inputs by the switch:

- **Switch off:** the run is the run it always was. The new levels are kept (and
  shown on the diagnostic sensor), but no stored effective row changes.
- **Switch on:** the stored slots are rewritten **noise-deducted**, with the new
  levels. Each PV delta is taken from the old stored values, so the difference
  is booked **once**, as a negative step in the PV delta integrals; rows that
  come out the same are not written again, and *recalculated from* is the
  earliest slot that changed. A second press with the same levels changes
  nothing.

Without a press the stored history stays as it is: with the switch on, only the
slots Effy computes from then on (the last minutes at each slot job) are written
noise-deducted. Saving the switch starts no recalculation, and neither does the
automatic recalculation after a change of the sensor list relearn the levels.

### How long did a recalculation take?

Every history recalculation writes one line to the Home Assistant log (logger
`custom_components.effy.history`, level INFO). If it does not show up, raise the
level:

```yaml
logger:
  logs:
    custom_components.effy.history: info
```

The line has this shape (numbers made up):

```text
Effy recalculation timing (history): total 301.20 s = fetch 40.10 s + compute 250.40 s + write 9.90 s + parse probe 0.60 s + other 0.20 s; recorder queries 23, raw states 1204331, slots 8064, rows written 24192; parse probe (one extra pass over all raw states, not part of compute): values 0.35 s, timestamps 0.25 s
```

| Part | What it measures |
| -- | -- |
| `fetch` | waiting for the recorder to read raw states, units and statistics |
| `compute` | Effy's own calculation on the event loop (trapezoid, interpolation, the slot loop, and the scans between the recorder reads) |
| `write` | importing the statistics into the recorder |
| `parse probe` | the extra pass below, kept out of `compute` |
| `other` | everything else in the call |
| `recorder queries` | recorder jobs issued (units, one raw read per energy sensor, offline-anchor lookbacks, power statistics) |
| `raw states` | raw state entries held for the calculation |
| `slots`, `rows written` | 5-minute slots calculated, short-term rows written |

The **parse probe** measures what parsing the raw states costs, separately: one
extra pass over all raw states, converting the state strings to numbers
(`values`) and the timestamps to epoch seconds (`timestamps`). Effy parses every
state at least once in the trapezoid and, when called from the button or the
slot timer, once more while reading the history, so the real parsing time is the
probe's `values` times the number of those passes. The probe adds roughly its
own time to the recalculation and is a diagnostic, not a feature.

The history recalculation's record continues with a **detail block** on the
lines below that line (numbers made up):

```text
  detail v2: HA 2026.3.4, Python 3.13.2 aarch64, 4 CPUs, recorder sqlite, keep_days 60, history days 60, energy sources 4, power sources 4
  cpu / wall (cpu is process-wide, it includes anything else Home Assistant did meanwhile): fetch 3.10 / 40.20 s, compute 12.00 / 12.10 s, write 20.50 / 170.20 s
  longest stretch without awaiting (event loop held): 12.05 s
  fetch jobs (wall = run in the executor + wait for the executor):
    raw states sensor.battery_discharge: calls 1, wall 12.30 s = run 12.10 s + wait 0.20 s, rows 543210
  compute stages (carved out of compute):
    trapezoid sensor.battery_discharge: 5.50 s, 543210 states -> 16865 slots
  slot loop: 4.10 s for 16865 slots = readings 1.20 s + waterfall 2.00 s + conversion 0.70 s + rest 0.20 s
  write calls (build = preparing and scheduling the imports on the event loop, recorder = awaiting the recorder):
    effective: 101190 short-term + 8430 hourly rows, build 0.80 s, recorder 60.20 s
```

| Part | How to read it |
| -- | -- |
| `detail v2` line | proves which build wrote the record, and on what machine |
| `cpu / wall` | CPU far below wall means waiting (storage, queues); near wall means computing |
| `longest stretch` | the longest time the recalculation held the event loop without giving it back |
| `run` and `wait` of a job | seconds inside the recorder's executor, and queued for it |
| `trapezoid`, `slot loop` | where `compute` goes; `rest` includes the instrumentation's own cost |
| `build` and `recorder` | preparing the imports, and awaiting the recorder until it has stored them |

The detail costs well under 1 % of a recalculation (measured on 480,000 states).

The detail also has a `stored rows check` section: per series, how many stored
rows were read, how many were equal, and which column differed in the others
(with the first pair of values). If a repeated recalculation still writes
everything, this section says why. Home Assistant does not return a stored
`state` for these series, so a row counts as unchanged when its `mean` is the
new value and `min`, `max` and `last_reset` are empty. A history run does not
read the hourly rows: an hour is written again only when one of its 5-minute
rows is written (hours older than the recorder's `keep_days` have no 5-minute
rows and are always written). The hour rewrite of the slot job still compares
the stored hourly row.

Since TASK-0030 the recalculation reads the stored statistics first and writes
only the rows that are new or different (ADR-024). The first line then ends with
`rows unchanged N` (rows found already up to date) and, for the history
recalculation, `hourly rows left for the slot job N` (hourly rows it computed
but did not write because the recorder has not rolled the hour up yet, normally
the open hour; the slot job writes them), the reads show up as
`stored rows <sensor>` lines under the fetch jobs, and a repeated recalculation
with unchanged settings writes nothing and leaves
`sensor.effy_recalculated_from` as it is. That sensor shows the earliest slot
that was actually changed. After a change of settings every value is new and the
run costs what it always did, about 1 ms per row.

If no `Effy recalculation timing` line shows up after a history recalculation,
the copy Home Assistant is running does not contain this feature. The logger
name in the log tells which copy that is (`custom_components.<folder>.history`);
install the current `helper_sensors` branch and press the button again.

The 5-minute recalculation writes the first line only, at level DEBUG, without
the probe and the detail. When reporting a slow recalculation, send the whole
record (all its lines).

### What Effy keeps in memory

Effy keeps what it reads from the recorder (the raw states of the energy
sensors, the 5-minute statistics of the other sources) in memory, so that the
5-minute job asks the recorder only for what is new instead of the whole window
each time. The **Re-calculate History** button empties this memory first and
reads everything again, so it is the way to make Effy look at the recorder
afresh, for example after you edited or purged recorder history. Nothing is
written to disk and a restart empties it.

It costs about 160 bytes per state: a counter that ticks every minute is 6.5 MB
for 28 days. More than 200,000 states of one sensor are not kept: that sensor is
read directly from then on, and the log says so once
(`more than 200000 states in the cache; it is read directly from now on`).
Effy's own stored rows and the units are never reused; they are read every time.
The first line of the history timing record ends with
`reads from the cache N, from the recorder M`.

### Debug export

When Effy's numbers look wrong, the cause is usually in what the recorder
returned for the window. The **debug export** writes that, together with Effy's
configuration, into one file at every press of **Re-calculate History**, so the
recalculation can be run again on another machine, with no Home Assistant.

- **Switch on:** Effy's options, *Write a debug export with every history
  recalculation*. It is off by default; the entry reloads when you change it.
  Only the button's (and the service's) history recalculation is exported, not
  the 5-minute job.
- **Where:**
  `<config>/effy_debug/effy-export-<UTC time of the run>-<entry>.json`. The file
  is plain JSON, readable in any editor: the small parts (options, inputs,
  result) have line breaks and indentation, the two bulk parts (Effy's read
  cache and the rows written) are compact, on one line each, which keeps the
  file a third of its indented size. The newest 5 per entry are kept. The
  recalculation's log line (logger `custom_components.effy.history`) ends with
  the path, the size and the time it took:
  `debug export 812 KiB in 0.40 s -> /config/effy_debug/...`. If a part would
  pass 50 MiB it is left out and the line says which.
- **What is in it:** the options of the entry (entity ids and numbers), the
  readings of your configured sources over the history window with their times,
  the units, Effy's own statistics ids and the rows the run wrote. No secrets or
  credentials. **Read it before you share it**: it names your entities and shows
  your consumption. To hide the names, replace them with other names
  consistently in the whole file; the replay does not care what they are.
- **Replay:** `tests/replay.py` in the repository. `debug_export.loads(bytes)`
  reads the file (and refuses another format version or a damaged file), then
  `replay(document, monkeypatch)` runs the real recalculation over it, in a
  test, and `assert_same(...)` compares the rows with those the file says were
  written. A read the file does not contain fails instead of being answered from
  elsewhere, so a changed read pattern shows up.

### State-class handling during history recalculation

| Source state class | Field read | Wh→W conversion | Written as |
| -- | -- | -- | -- |
| `TOTAL_INCREASING` | `change` (HA-computed delta, Wh/kWh) | ÷ (5 min / 60) → W | `mean=val_W` |
| `TOTAL` (Wh/kWh unit) | `change` | ÷ (5 min / 60) → W | `mean=val_W` |
| `TOTAL` (W/kW unit) | `mean` | none | `mean=val_W` |
| `MEASUREMENT` | `mean` | none | `mean=val_W` |

All statistics Effy writes carry `mean` and `state` – never `min`, `max` or
`sum` – using `{"has_mean": True, "has_sum": False}` metadata. In a 5-minute row
`state` equals `mean`; in an hourly row `state` is the last 5-minute value. The
`mean` value is always in W (or kW), representing the average power over the
5-minute interval. For `TOTAL_INCREASING` and `TOTAL`-as-energy sources this is
the energy delta divided by the slot duration; for `MEASUREMENT` and
`TOTAL`-as-power sources it is the HA-computed 5-minute mean directly.

### ⚠️ Genuine 5-minute statistics via an internal recorder API

Home Assistant's recorder stores 5-minute data in a separate
`statistics_short_term` table, which the **public** statistics import API
(`async_add_external_statistics`) cannot write to — it only supports hourly
long-term statistics, and rejects any timestamp that isn't aligned to the top of
the hour. There is no documented, versioned API to retroactively write 5-minute
statistics for a past period; HA's own 5-minute compiler only ever runs against
"now".

To still provide genuine 5-minute data (rather than silently degrading to
hourly), Effy's `history.py` calls `Recorder.async_import_statistics(...)`
directly with `table=StatisticsShortTerm` — a method that exists on the recorder
instance but is not part of HA's documented integration API surface. It writes
to **both** tables on every recalculation:

- `statistics_short_term` (5-minute) – only for slots within the recorder's
  *actually configured* `purge_keep_days` (Effy reads the live value from the
  recorder instance at runtime — this is a single, global recorder setting that
  is **not** configurable per entity, but users commonly change it from HA's
  10-day default via `configuration.yaml: recorder: purge_keep_days: N`, so Effy
  always matches whatever is actually configured); older 5-minute slots are
  skipped since HA's own purge would delete them again regardless.
- `statistics` (hourly, long-term) – for the entire `max_history_days` window,
  so data survives beyond the short-term retention window (e.g. for the Energy
  dashboard).

**Practical consequence for users:** if you inspect `effy_*` sensor history
further back than your configured `purge_keep_days` (10 days unless you changed
it), you will see hourly granularity instead of 5-minute granularity — this is
expected and is HA's own short-term retention at work, not a bug in Effy.

**Practical consequence for maintainers:** this relies on private recorder
internals (the `table` parameter of `Recorder.async_import_statistics`, and the
`StatisticsShortTerm` / `Statistics` SQLAlchemy models) that are not guaranteed
to be stable across Home Assistant core releases. If history recalculation
starts failing after an HA core update, check
`custom_components/effy/history.py`'s module docstring first — it explains the
full reasoning and the exact internal calls involved — and consult ADR-003 and
ADR-004 for the design history behind this choice. This approach was validated
against a real, in-memory recorder instance
(`pytest-homeassistant-custom-component`) during development, covering both the
initial write and the overwrite-on-rerun case, but no automated regression test
currently runs against this in CI.

This already happened once in practice, not just hypothetically: HA core
≈2025.10+ replaced the `has_mean`/`has_sum` flags on `StatisticMetaData` with
`mean_type` (`StatisticMeanType` enum) and a new required `unit_class` field,
which broke history recalculation with `KeyError: 'unit_class'` on any core new
enough to require it. `history.py` now builds its metadata through
`_build_statistic_metadata()`, which detects at import time whether
`StatisticMeanType` exists and includes the new fields only when it does,
falling back to the legacy flags otherwise. See ADR-003's `unit_class` /
`mean_type` section for the full story — including the caveat that this
particular fix could not be re-verified against a real instance of the newer
core that originally hit the bug, only against the older core this integration's
test suite runs against.

---

## Architecture Decision Records

| ADR | Title |
| -- | -- |
| [000](adr/000-coding-standards.md) | Code quality standards, programming style & core concepts |
| [001](adr/001-waterfall-loss-distribution.md) | Waterfall model for absolute loss distribution |
| [002](adr/002-unit-normalisation.md) | Unit normalisation: W and Wh treated identically within an interval |
| [003](adr/003-statistics-api-usage.md) | Statistics API usage for history recalculation |
| [004](adr/004-overwrite-history.md) | Overwrite (not append) for history statistics |
| [005](adr/005-negative-loss-capping.md) | Capping negative loss at zero |
| [006](adr/006-live-update-strategy.md) | Live sensor update strategy (shared coordinator with debouncing) |
| [007](adr/007-total-increasing-live-delta.md) | Live accumulation and Wh→W conversion for energy sensors |
| [008](adr/008-mixed-unit-comparability.md) | Comparability of W and Wh in mixed-unit configurations |
| [009](adr/009-low-resolution-kwh-smoothing.md) | Smoothing low-resolution kWh sensor noise |
| [010](adr/010-idle-energy-staleness-and-slot-timer.md) | Idle-entity staleness in the live path & a slot-aligned recalculation timer |
| [011](adr/011-slot-timer-history-recalc.md) | Slot-timer-driven single-slot history recalculation |
| [012](adr/012-trapezoidal-energy-redistribution.md) | Trapezoidal energy redistribution, derived-power sensor, and recalculated-from tracking |
| [013](adr/013-late-binding-smoothing-push-and-zero-fill.md) | Late-bound derived sensors, gap smoothing, dashboard-refresh push, and idle-sensor zero-fill |
| [014](adr/014-larger-trapezoid-cap-and-staged-offline-lookback.md) | Larger trapezoidal cap, and a staged (not unbounded) offline-anchor lookback |
| [015](adr/015-skip-and-cache-offline-anchor-lookback.md) | Skip the offline-anchor lookback when nothing changed, and cache its answer |
| [016](adr/016-push-last-slot-value-as-live-state.md) | Push the last recalculated slot's value as a live state |
| [017](adr/017-recorder-exclusion-for-effy-entities.md) | Recorder exclusion for `sensor.effy_*` (superseded by ADR-020) |
| [018](adr/018-standby-power-sensor.md) | Standby power estimate from drain intervals |
| [019](adr/019-input-sensors-split-by-role.md) | Input sensors split by role (PV / BMS) |
| [020](adr/020-effy-entities-recorded-without-exclusion.md) | Effy entities are recorded; the exclusion requirement of ADR-017 is retired |
| [021](adr/021-config-attributes-on-recalculated-from.md) | Effy's configuration published as attributes of the recalculated-from sensor |
| [022](adr/022-measure-then-array-native-history-compute.md) | Measure the history recalculation, then an array-native compute path (draft) |
| [023](adr/023-battery-system-efficiency-sensors.md) | Efficiency sensors for the battery system |
| [024](adr/024-history-recalculation-write-phase.md) | The write phase of the history recalculation |
| [025](adr/025-recorder-read-cache.md) | A cache for what Effy reads from the recorder |
| [026](adr/026-eps-port-sensor.md) | The EPS/UPS port as a signed power sensor |
| [027](adr/027-effective-pv-sum-sensors.md) | The Effective PV Sum and the PV delta integrals |
| [028](adr/028-additional-sensors.md) | Additional sensors with derived power and smoothed series |
| [029](adr/029-household-consumption-and-contract-types.md) | Household consumption and the typed published contract |
| [030](adr/030-pv-noise-gate-and-learned-deduction.md) | PV noise: a noise level per string and a noise-deducted series |
