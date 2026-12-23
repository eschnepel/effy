# Task: Discharge efficiency above 100 %: a recorded standby the machine could not hold

- **Status:** done (2026-12-21, Lead Agent; the rule of ADR-018 Amendment
  2026-12-21 approved by the maintainer on 2026-12-23)
- **Capability:** CAP-16
- **Related ADRs:** \[ADR-018 (Amendment 2026-12-08, Amendment 2026-12-21),
  ADR-023 (decisions 5 and 7), ADR-030 (decision 5, Amendment 2026-12-21)\]
- **Dependencies:** [TASK-0065-two-stage-loss-fit-and-efficiencies]
- **Gate:** requested by the maintainer on 2026-12-21 (find where a discharge
  efficiency came from); the rule in ADR-018 Amendment 2026-12-21 passed Gate 2
  on 2026-12-23.

## Goal

The discharge efficiency is never above 100 % because of a leftover of an
earlier Effy: the efficiency machine and the loss fit take no standby that the
standby machine could not hold.

## Acceptance Criteria

- Given a recorded standby more than 50 % (`DRAIN_PLAUSIBLE_BAND`) away from the
  standby estimate Effy holds, then the slot has no standby statistic for the
  efficiency machine (it does not count) and for the loss fit (it is left out);
  within the band, or without an estimate, nothing changes.
- Given the efficiency update, the efficiency rebuild and the loss fit, then
  each is handed the estimate of the standby machine (the one the standby
  rebuild keeps), and an estimate above 100 % is still published as it is
  (ADR-023 decision 7).
- Given the 28-day export of 2026-12-21, then the discharge efficiency is no
  longer above 100 % and no longer at the loss fit's bound, and what the export
  recorded is pinned next to it.

## Evidence

Two exports of the same system, a Solakon ONE with four PV strings (the fixture
`history_20261221`, 28 days, and a live export of 2026-12-21 11:12 UTC with 60
days, 2026-10-22 to 2026-12-21, which is **not** a fixture and not in the
repository). Both hold the four counters (grid import, discharge, charge, grid
export) at 5 minutes, the raw counter states (10 Wh steps), the four PV strings
(`mean` and `max`), the standby statistic, the EPS socket power and the state of
charge. The 60-day export reproduces the figures of the fixture exactly when
replayed with `max_history_days` 28.

**Reproduced** (the code before this task, standby believed):

| Window | Switch | Charge measured | Discharge measured | Discharge by the loss fit |
| -- | -- | -- | -- | -- |
| 28 days | off | 96.63 % | 101.79 % |  |
| 28 days | on | 96.51 % | 100.74 % | 100.0 % (both factors at 1.0; measured 100.74 %) |
| 60 days | off | 96.01 % | 100.48 % |  |
| 60 days | on | 95.94 % | 100.13 % | 100.0 % (measured 100.13 %) |

**The cause.** The standby statistic holds 233 W for 679 slots and 25 to 184 W
for 36 more, 2026-12-06 19:25 to 2026-12-09 06:55 UTC (the burst of ADR-018
Amendment 2026-12-08, counted by the Effy of those days and fixed on
2026-12-09), against a held 1.8 W. The discharge counter moved 4.1 kWh in those
57 hours; 233 W would be 13 kWh. The efficiency machine nets the standby off the
input and the loss fit uses it as the virtual output; at 19.4 Wh a slot that is
most of the discharge of a low-power slot. 53 of the 2,497 counted discharge
slots (60 days, switch on) carry it and take 1.03 kWh of the 1.38 kWh standby
netted off in all of them.

| Pure discharge slots, 60 days, switch on | Σ export / Σ input |
| -- | -- |
| all 4,989 slots of the pure runs, plain | 97.70 % |
| interior slots only (without each run's first and last) | 97.60 % |
| first slot of each run (105) / last slot of each run (105) | 102.2 % / 103.1 % |
| the 2,497 slots the machine counts, plain | 96.91 % |
| the same, net of the recorded standby, undecayed | 99.16 % |
| the same, net of the recorded standby, decayed (the estimate) | 100.13 % |
| the 53 slots with the burst's standby left out, net, undecayed | 97.56 % |
| the same, decayed (this task's estimate) | 96.61 % |
| the same, the burst's standby replaced by 1.8 W (not done) | 96.52 % |

Switch off, counted slots: 97.14 % plain, 99.56 % net undecayed, 100.48 %
decayed; judged 97.22 % plain, 97.78 % net, 97.58 % decayed.

**Ruled out.**

- *Run edges.* Excluding the first and last slot of each run moves the plain
  ratio from 97.70 % to 97.60 %; the edge slots themselves are above 100 %
  (102.2 and 103.1 %) but they are 210 of 4,989 slots and the machine already
  leaves them out.
- *Decay weighting.* It moves the estimate by about one point toward the recent
  days (+1.0 point with the burst's standby, −0.95 point without it); it does
  not create the excess.
- *Selection by the thresholds.* The input must exceed the standby and the
  counter step (10 Wh, 120 W as a mean): 2,497 of 4,989 slots count, and the
  plain ratio of the counted slots (96.91 %) is that of all of them (97.70 %)
  within 0.8 points.
- *Lag between the counters.* Discharge and export correlate best with no shift
  (r = 0.989; 0.865 at one slot): export÷discharge is 97.70 % at lag 0, 97.41 %
  at +1 slot, 96.95 % at −1.
- *PV in the export.* Regressing the export of the pure slots on the discharge
  and the raw PV reading (which there is noise, a mean of 21 W) gives 0.962 ×
  discharge + 0.078 × PV(kWh), and 0.9655 × discharge without PV: about 0.7 kWh
  of the 70.8 kWh exported, one point at most. Pure slots with a raw PV reading
  above 20 W: 98.7 %; below 5 W: 97.4 %; so PV leaks into the pure slots a
  little (with the switch off, which admits none, the plain ratio is 97.25 %,
  with it on 97.70 %) but it is not what lifts the estimate above 100 %.
- *The battery feeding the house.* The EPS socket is not active in these slots
  (the activity test requires it), and a pure slot has the discharge and the
  export counters and nothing else; the plain ratio below 100 % is the
  conversion loss and the standby, which is what the discharge efficiency is
  meant to show.
- *Unit or time alignment.* Both counters are derived by the same trapezoidal
  distribution and the best lag is 0. Over the whole 60 days the counters moved
  82.1 kWh (discharge) and 83.4 kWh (export): the export is not the discharge's
  alone (PV feeds it outside the pure runs), so the totals say nothing about the
  path, which only the pure slots isolate.

**After this task** (standby judged against the held 1.8 W):

| Window | Switch | Charge measured | Discharge measured | Charge by the loss fit | Discharge by the loss fit |
| -- | -- | -- | -- | -- | -- |
| 28 days | off | 93.02 % | 96.99 % |  |  |
| 28 days | on | 92.96 % | 95.85 % | 92.09 % | 95.65 % (factor 0.9565, not at the bound) |
| 60 days | off | 93.00 % | 97.58 % |  |  |
| 60 days | on | 92.97 % | 96.61 % | 92.09 % | 95.74 % |

The charge efficiency was inflated by the same burst by 3.5 points (96.5 to 93.0
%); it had never exceeded 100 %, so nobody saw it.

## Decisions of the human

- Approved by the maintainer (2026-12-23): the rule of ADR-018 Amendment
  2026-12-21 (a recorded standby outside the 50 % band of the held estimate is
  unknown for the efficiency and the loss fit). Alternatives the Lead Agent
  weighed and did not take: capping the standby at the slot's loss (input less
  output; it changes the healthy slots by 0.3 point and hides the error that
  ADR-023 decision 7 wants shown), dropping slots whose export exceeds their
  discharge (a selection by the ratio), and flagging a `loss_fit` reading that
  sits at its bound (it would flag the symptom).
- 2026-12-23: the past of `sensor.effy_standby_power` needs no repair, since
  only its current value is used.
- 2026-12-23: the standby of a slot is read in one place; the offset scoring
  takes its slots from the same function as the loss fit, judged against the
  same estimate. On the 28-day fixture the 715 slots of the burst leave the
  scoring too: its residual falls from 1.4e6 to 7.3e4 and the best percentile
  moves from p9 to p32 (p20 in use, 0.26 % worse).
- 2026-12-23: the list of burst slots is cached with the standby sensor's state
  (ADR-018 Amendment 2026-12-23).

## Open questions

- With the standby judged, the stage 1 factors of the output ports (charge,
  export) still sit at their bound 1.0: only the product of an input's and an
  output's factor is identified (ADR-030 Amendment 2026-12-21), so this is not a
  finding.
