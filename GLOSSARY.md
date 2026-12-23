# Effy

A Home Assistant integration that takes the energy a PV and battery system loses
(the part its outputs do not account for), distributes that loss evenly across
the inputs that were active, and exposes the corrected values as sensors and
5-minute statistics.

## Language

### System and entities

**Input**: A source sensor for energy or power entering the system: a PV string,
the battery's discharge counter, the grid-import counter, or the EPS input.
_Avoid_: Producer

**PV input**: An input that is a PV string. It can never be a drain source: PV
active alone is loss and drain mixed.

**BMS input**: An input that is a BMS reading: the battery's discharge or the
grid import. Only a BMS input can be a drain source.

**Output**: A source sensor for energy or power leaving the system: the
battery's charge counter, the grid-export counter, or the EPS output. Every
output except the EPS output is a BMS reading. _Avoid_: Sink, consumer

**EPS port**: The inverter's emergency power supply (UPS) port. Energy leaves
the system through it to the backup loads and, when another inverter feeds it,
enters the system through it. _Avoid_: Backup port

**EPS sensor**: The one signed power sensor of the EPS port: positive when
energy leaves, negative when it enters. Neither a PV input nor a BMS reading,
and never a drain source. _Avoid_: EPS counter

**EPS output**: The positive part of the EPS sensor's value in a slot, an
output. **EPS input**: its negative part as a positive number, an input that
takes a loss share like any other. At most one of them is not zero in a slot.

**Household meter**: The meter at the house's grid connection, on the grid side
of the battery system's AC port. Its two readings are the **household import**
(energy the house takes from the grid) and the **household export** (energy it
gives to the grid). Neither is an input or an output, and neither is the battery
system's grid import or grid export counter. A power-family household import
sensor that is the only household sensor is signed: its negative part is the
household export. _Avoid_: Grid meter, house grid import

**Household consumption**: The energy the house uses, balanced at the battery
system's AC port: household import minus household export, plus the system's
grid export counter and the EPS output, minus the system's grid import counter,
never below zero. _Avoid_: Load, house load

**Source sensor**: The user's original entity that an input or output is read
from. _Avoid_: Source (unqualified), raw sensor

**Effy sensor**: Any `sensor.effy_*` entity Effy creates. _Avoid_: Derived
sensor

**Exports file**: The standalone file `effy_exports.py` that holds the symbols
of what Effy publishes: entity IDs, attribute keys and their values. Other
projects copy it; Effy imports it. _Avoid_: Contract module, shared constants

### Sensor families

**Energy-family sensor**: A source sensor that reports cumulative energy: a
counter in Wh or kWh. _Avoid_: Counter sensor

**Power-family sensor**: A source sensor that reports momentary power in W or
kW.

**Power equivalent**: An energy delta divided by the time it covers (a slot, or
the span between two jumps), as an average power. A power-family reading already
is one, so readings of both families can be compared and summed. _Avoid_:
W-equivalent

### Loss

**Loss**: For a slot, the inputs' total minus the outputs' total, never below
zero: everything the outputs do not account for, namely conversion, wiring,
measurement noise and standby power. Effy cannot tell these apart. _Avoid_:
Conversion loss

**Loss share**: The part of a slot's loss assigned to one input.

**Active sensor**: An input or output whose value in a slot is not zero.

**Active input**: An active sensor that is an input.

**Silent slot**: A slot in which no output has flow and the EPS sensor is
silent, judged on the derived series, plus a condition on the source that the
logic looks at. The source differs by use. For the standby logic the source is
the BMS inputs (discharge, grid import): exactly one of them has flow and no PV
input is active, and a span of such slots is a drain interval. For the noise
logic the source is the PV inputs: their raw readings are what is examined, and
at most one BMS input has flow. A slot in which nothing moves is silent with no
input. _Avoid_: Quiet slot

**Waterfall distribution**: The rule that gives every active input an equal loss
share and passes any share an input cannot carry on to the others.

**Effective value**: An input's value minus its loss share, never below zero.
_Avoid_: Net, corrected value

**Standby power**: The power the battery system itself draws to keep running, in
every mode and even when the battery is at its lowest allowed charge. Part of
the loss. _Avoid_: Standby drain, idle (for the battery system)

**Loss factor**: In the loss fit, the share `a` of an input's or output's energy
that passes its stage (`aᵢ ≤ 1` for an input, `a_o ≤ 1` for an output); `1 − a`
is the proportional loss of that stage. A diagnostic, never applied to a value.

**Constant loss**: In the loss fit, the power `cᵢ ≥ 0` (or `c_o ≥ 0`) a
**non-PV** input or output (grid import, discharge, charge, export) loses in
every slot in which it is active, whatever it carries. A PV input has none: its
noise offset takes its place (ADR-030 Amendment 2026-12-21). A diagnostic, never
applied to a value.

**PV contribution**: A slot has a PV contribution when at least one PV input is
above 0 W in it after the noise cut-off, that is, its noise-deducted value is
above 0 (an input without noise levels: its reading). The same rule with the
switch off.

**Stage 1 / stage 2** (of the loss fit): Stage 1 fits the loss factors and
constant losses of the non-PV ports on the slots without a PV contribution;
stage 2 fits the PV inputs on the slots with one, with the stage 1 values
**pinned** (held fixed as known constants). A port that stage 1 has no fit for
is not pinned and is fitted in stage 2.

**Fitted noise offset**: The noise offset of a PV input that stage 2 of the loss
fit finds fits its slots best, between 0 and the input's noise level gate. A
recommendation published next to the learned noise level offset, never applied.

**Virtual output**: The standby power of a slot, taken as an output of the loss
fit's balance without a factor, so that the constant losses measure only what
the standby does not explain.

### Battery system counters

**Charge counter**: The BMS output that counts energy going into the battery,
measured on the battery side. _Avoid_: Battery in, battery export

**Discharge counter**: The BMS input that counts energy coming out of the
battery, measured on the battery side. _Avoid_: Battery out, battery import

**Grid import counter**: The BMS input that counts energy the battery system
takes from the grid. _Avoid_: Grid in

**Grid export counter**: The BMS output that counts energy the battery system
gives to the grid. _Avoid_: Grid out, to grid

### Efficiency

**Standby energy**: Standby power over a span of time. A recorded standby power
more than 50 % away from the estimate Effy holds is not the standby of its slot:
the slot has no standby energy for the efficiencies and the loss fit (ADR-018
Amendment 2026-12-21).

**Pure charge slot**: A slot in which the grid import counter and the charge
counter are active and no other sensor is, PV inputs included.

**Pure discharge slot**: A slot in which the discharge counter and the grid
export counter are active and no other sensor is, PV inputs included.

**Pure run**: Consecutive pure charge slots, or consecutive pure discharge
slots, without the first and the last of them, which may be incomplete. Only
slots of a pure run are counted.

**Charge efficiency**: The charge counter's energy divided by the grid import
counter's energy less standby energy, measured in pure runs of charge slots.
With the PV noise switch on it is instead the grid import counter's loss factor
times the charge counter's loss factor from stage 1 of the loss fit (the energy
path without PV; constant losses and standby not part of it), and the pure-run
value only where stage 1 has no fit for them. _Avoid_: Grid-to-battery
efficiency

**State of charge**: The battery's charge level in percent, as the BMS reports
it. _Avoid_: SoC level

**Battery capacity**: The energy the BMS's 100 % state of charge stands for. The
battery efficiency does not use it (it needs no capacity); it is the quantity
that the calculated battery capacity (ADR-023 decision 15, TASK-0051) estimates
from the measurements. _Avoid_: Declared capacity (Effy has no capacity entity)

**Stored energy**: State of charge times battery capacity. Only differences of
it are meaningful.

**Band**: One of the 20 five-point ranges of the state of charge (`0-5` to
`95-100`) in which the battery efficiency is measured. A band from 50 points on
is a high band, a lower one a low band.

**Episode**: The energy that the charge and discharge counters count while the
state of charge is inside a band, from when it comes back to the band's side of
the band's bar until it passes the bar the other way. A closed episode is one
measurement of the band. _Avoid_: Cycle (a cycle is a job run, ADR-014)

**Crossing** (ADR-023 decision 15): The state of charge going once through a
whole band, from one bar to the other in one direction (a **rise** or a
**fall**), with the energy the counters count meanwhile. A closed crossing shows
how much energy a band's points hold.

**Rated capacity (of a band)**: The battery capacity (kWh per 100 points) that
the crossings of one band imply, fitted together with the loss per kWh moved.
The calculated battery capacity is the mean of the rated capacities of the bands
inside the BMS's range, weighted by each band's kWh moved.

**Stack**: One battery module of the battery system (the human's battery: 2.11
kWh each). Adding or removing stacks changes the capacity at once; the
calculated battery capacity is adjusted by the new over the old value of the
BMS's installed-capacity sensor (ADR-023 decision 15).

**Pure crossing**: A crossing that counts: a rise in which the discharge counter
rose by at most one resolution step, a fall in which the charge counter rose by
at most one. A resolution that is not known yet counts as 0.

**Battery efficiency**: The discharge counter's energy divided by the charge
counter's energy, measured in the episodes of the bands of the state of charge;
the global value combines the bands inside the BMS's minimum and maximum state
of charge. Standby power plays no part in it.

**Discharge efficiency**: The grid export counter's energy divided by the
discharge counter's energy less standby energy, measured in pure runs of
discharge slots. With the PV noise switch on it is instead the discharge
counter's loss factor times the grid export counter's loss factor from stage 1
of the loss fit, as for the charge efficiency. _Avoid_: Battery-to-grid
efficiency

**Roundtrip efficiency**: The product of charge, battery and discharge
efficiency (with the switch on, the charge and discharge values of the loss
fit). _Avoid_: BMS efficiency

### Series Effy writes

**Effective series**: The effective values of an input, one Effy sensor per
input (`effy_*`).

**Derived power series**: The power equivalent of an energy-family sensor before
the loss is distributed (`effy_*_power`).

**Smoothed series**: A power-family input with short gaps bridged by
interpolation (`effy_*_smoothed`). _Avoid_: Smoothing (for redistribution)

**Noise level gate**: Per PV input, the most frequent value (the modal 1 W bin,
1 W whatever the unit of the sensor) of the maxima of its raw readings per
silent slot in which the input is awake, heating bursts excluded. A reading at
or below it counts as 0.

**Noise level offset**: Per PV input, a percentile (a setting, default 20) of
the means of its raw readings per slot, over the same slots as the noise level
gate. It is deducted from a reading above the noise level gate.

**Noise-deducted series**: A PV input's raw readings with the noise level gate
applied first and the noise level offset deducted after
(`effy_*_noise_deducted`), aggregated per slot. _Avoid_: Noise-reduced series

**Noise-deducted value**: What one reading of a PV input counts as once its
noise levels are applied: 0 at or below the noise level gate, otherwise the
reading minus the noise level offset, never below 0. An input without noise
levels yet has its source reading as noise-deducted value.

**Source reading**: What the user's sensor reports, before any noise level is
applied. _Avoid_: Raw value (for this, in a sentence about the noise-deducted
value)

**Redistribution**: Spreading one jump's energy over the time it took to
accumulate, so a low-resolution counter yields a smooth power instead of spikes.

**Running total**: The value a `total` sensor's statistic accumulates over all
its cycles; Home Assistant's `sum` column. _Avoid_: sum (for this), cumulative
sum

**Change**: The difference of a running total between two points in time (Home
Assistant's statistic type `change`): the amount booked in a period. The change
of an hour is the change of its slots added up.

**PV combined series**: The effective values of all PV inputs added up per slot,
in W. Effy writes it like any effective series (the sensor "Effective PV Sum
now", published with `series` `effective`, `scope` `combined`, `span` `slot`).
The EPS sensor and the BMS inputs are not in it. _Avoid_: PV total

**PV share**: For a slot, 100 times the effective PV values plus the effective
EPS input, divided by all effective inputs; the part of the outputs that PV and
the EPS input fed. 0 when no input is active. An hour's share is
energy-weighted. The sensor "PV share now", in %.

**Delta**: For one series and one run, the energy by which the run changed the
stored rows of that series: the added-up `(new − stored) × 5/60 h` over the rows
the run wrote, the new value alone where there was no row. In Wh if the series
is in W, kWh if in kW; positive or negative; booked at the time of the write,
not at the time of the slot. Two series have one: the effective series of each
PV input (the _PV delta_) and the household consumption power series (ADR-027,
ADR-029). _Avoid_: undistributed series, correction series

**PV delta**: The delta of one PV input's effective series (the PV case of a
_delta_); in Wh or kWh by the input's effective unit.

**Delta integral**: A `total` sensor that accumulates deltas; Home Assistant
compiles its statistics. Its _today_ kind has a `last_reset` at local midnight
that Effy resets at wall-clock midnight, its _total_ kind has none. The delta of
any period is its change. One mechanism, two users: the _PV delta integrals_ and
the household consumption energy sensors.

**PV delta integral**: A delta integral of the PV case: one _today_ per PV input
(Wh or kWh by the input's unit) and one combined for all PV inputs in each kind,
_today_ and _total_ (kWh). The entity IDs of the two combined ones read
`deltasum`, the per-input ones `delta` (ADR-027 Amendment 2026-11-10). _Avoid_:
PV delta sum

**Household consumption energy sensors**: The delta integrals of the household
consumption power series, `sensor.effy_household_consumption_today` and
`..._total` (kWh), with no inputs under them: each takes the delta of that one
series (ADR-029 decision 5). They exist while a household import is configured.

**Delta derivation**: The one-time computation of the history of the delta
integrals from the stored rows of their series (the effective rows of the PV
inputs, the consumption power rows), after a full history recalculation
(ADR-027, ADR-029). It writes running-total rows, the only ones Effy writes.
When an input of the consumption changed, the household ones are cleared and
derived again, as the combined PV ones when the PV inputs changed. _Avoid_:
clone, migration, derived power series

**Delta base**: The last derived row of a delta integral: its `state`,
`last_reset` and running total, from which the live bookings continue.

**Formula signature**: The set of configured sensors that influence the
effective values and the derived series (PV inputs, grid import, discharge,
charge, grid export, EPS, the additional sensors, the household import and
export), kept in the entry's data; a difference at setup triggers a full history
recalculation (ADR-027).

**Statistic**: A 5-minute value Effy writes into the recorder for an Effy
sensor. _Avoid_: History value

**Aggregation**: The way a statistic summarises the readings of its slot, as the
recorder names it: `mean`, `min`, `max`, `sum` or `state`. Which aggregations a
sensor's short-term statistics offer differs per sensor. _Avoid_: Statistic type

**Live state**: An Effy sensor's current Home Assistant state, which is
best-effort and not a statistic. _Avoid_: Value (unqualified)

### Published contract

**Quantity**: What the data of a published Effy sensor measures: `power`,
`energy`, `efficiency` or `share`. _Avoid_: Type, kind

**Scope**: How much of the system a published sensor covers: `source` (one
configured sensor), `combined` (the addition over several sources of one kind,
for instance all PV inputs) or `system` (the system as a whole).

**Span**: The time one value of a published sensor covers: `slot` (one slot),
`today` (since local midnight) or `total` (since the running total began).
_Avoid_: Period (a slot is not a period)

### Counter movement

**Jump**: A step between two consecutive valid readings of an energy-family
sensor, with a positive difference. _Avoid_: Tick, transition, step, event

**Jump interval**: The time between two consecutive jumps of one energy-family
sensor.

**Peak**: A single reading whose power equivalent is above 0: a jump of an
energy-family sensor, or a reading above 0 of a power-family sensor with no
reading above 0 directly before or after it. Two consecutive readings above 0
are no peak. _Avoid_: Spike

**Peak height**: A peak's first derivation: for an energy-family sensor the
energy of the jump (one resolution step at standby, a multiple at load), for a
power-family sensor the reading. Neighbouring peaks have the same height when
they differ by less than the resolution.

**Resolution**: The smallest step a sensor reports, learned from its readings
with no starting value: for an energy-family sensor the smallest positive peak
height seen (10 Wh for a 0.01 kWh counter), for a power-family sensor the
smallest step between two distinct non-zero readings seen. Neighbouring peaks
have the same height when they differ by less than it.

**Drain interval**: The span between two consecutive peaks of the same BMS input
that have the same height, during which every slot is silent (see Silent slot)
and no PV or EPS sensor is active; its power equivalent is one value of the
standby power. A high standby is a shorter drain interval, not a different kind.
_Avoid_: Quiet interval, idle run

**Idle sensor**: An energy-family sensor that shows no jump over a stretch of
time. _Avoid_: Idle (for the battery system)

**Zero-fill**: An explicit 0 for a slot in an idle sensor's stretch, instead of
leaving the slot without a statistic.

**Distribution window**: The span over which one jump's energy is redistributed.
_Avoid_: Window (unqualified)

### Offline

**Offline**: The state of a source sensor that reports `unavailable`, `unknown`
or a non-numeric state. _Avoid_: Outage

**Offline gap**: The stretch between a source sensor's last valid reading before
going offline and its first valid reading after.

**Recovery**: The first valid reading of a source sensor after an offline gap.

**Anchor**: The last valid reading before a span of history being processed,
which gives the first jump inside it its start; after an offline gap, the
reading from before the gap. _Avoid_: Baseline

### Slots and recalculation

**Slot**: A five-minute interval of the recorder's statistics grid, identified
by its start time. _Avoid_: Period, bucket

**Current slot**: The slot the present moment falls in. It has not finished yet.
_Avoid_: Open slot

**Last completed slot**: The most recently finished slot. It is never the
current slot. _Avoid_: Closed slot, last complete slot

**Slot timer**: The trigger that starts a recent recalculation after each slot
ends: the recorder's own 5-minute statistics event starts a slot job, which
waits until the last completed slot is readable and then runs the recent
recalculation. A wall-clock timer remains only as a watchdog. _Avoid_: Timer
path

**Open slot**: The slot that contains the current time. Effy writes no statistic
for it, because the recorder inserts that row itself when the slot ends; the
live state carries the last completed slot's value meanwhile. _Avoid_:
Provisional slot, current slot

**Recent recalculation**: The recalculation the slot timer starts, which
rewrites only the slots near now. _Avoid_: Slot recalc

**History recalculation**: The recalculation over the configured number of
history days, started by the button or the service; the only writer of hourly
(long-term) statistics. _Avoid_: Full recalc

**Storage**: The interface to everything Effy reads from the recorder (raw
states, 5-minute statistics, units, Effy's own stored rows). The recorder-backed
storage and the cache both implement it, so the history code cannot tell which
one it is reading from. _Avoid_: Reader, source

**Cache**: A storage that remembers what it has read from the storage underneath
it and asks that one only for what it is missing. It forgets what Effy writes,
never reuses Effy's own stored rows, and is emptied by the history button. Not
the last-valid-reading cache of ADR-015. _Avoid_: Buffer

**Clean cache**: A cache that was emptied before a recalculation, so that what
it holds afterwards is exactly what that recalculation read. _Avoid_: Fresh
cache

**Debug export**: A file written after the button's history recalculation, when
the option is on, holding Effy's configuration, the instant the run took for
"now", everything it read (the clean cache's snapshot) and the rows it wrote.
Enough to run the same recalculation again offline. _Avoid_: Dump, log

**Replay**: Running the real history recalculation again from a debug export
alone, over a cache rebuilt from the file and a storage that fails on any read
the file does not contain, and comparing the rows written with those in the
file. _Avoid_: Re-run

**First processed slot**: The first slot a standby, efficiency or battery
machine took since its state began (a first start or a reset such as the history
button's rebuild); kept across restarts and shown as `first_processed_slot`.
With `last_processed_slot` it tells what the estimate can contain. _Avoid_:
Start slot

**Recalculation phase**: One of the three parts of a recalculation: *fetch*
(reading raw states and statistics from the recorder), *compute* (the slot
values, on the event loop unless ADR-022 moves it), *write* (importing the
statistics). The time of each is logged. _Avoid_: Stage, step

**Parse probe**: One extra pass over all raw states during a history
recalculation, timed on its own, so the cost of parsing (state strings to
numbers, timestamps to epoch seconds) is visible apart from the compute phase. A
diagnostic, not part of the calculation. _Avoid_: Parsing phase

**Recalculation detail**: The lines after the first line of a history
recalculation's timing record: the environment, CPU against wall seconds, the
longest stretch without an `await`, every recorder job with its run and its
wait, the compute stages and the three statistics writes. It splits the phases
into sub-processes; it adds nothing to them. _Avoid_: Profile

**Unchanged row**: A stored statistic that already is exactly what Effy would
write for that slot or hour: the same `mean` and `state`, and no `min`, `max`,
`sum` or `last_reset`. A recalculation does not write an unchanged row, and
`sensor.effy_recalculated_from` is the earliest slot of a row that was written.
_Avoid_: Identical row, skipped row

**Closing step**: The last action of a recalculation, the slot job or the
history recalculation: the update of the recalculated-from sensor. It tells a
listener that the recalculation's statistics and states are final.

**History days**: The configured number of days, ending now, that the history
recalculation covers. _Avoid_: History window (Chargy's own term for the days
its measurements span)

**Trigger window**: The span since the previous recent recalculation in which an
arriving jump or recovery makes the rewrite range reach further back. _Avoid_:
Window (unqualified)

**Rewrite range**: The slots a recent recalculation actually rewrites.
