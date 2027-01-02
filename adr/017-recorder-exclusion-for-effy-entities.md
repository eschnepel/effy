# ADR-017 – Require Recorder Exclusion for `sensor.effy_*` Entities

**Date:** 2026-07-17 **Status:** Superseded by ADR-020 **Last updated:**
2027-01-01

Nothing in this ADR is in force. It records the problem and the decision taken
at the time; ADR-020 holds what applies now.

---

## Context

A real-world traceback was reported:

```
sqlite3.IntegrityError: UNIQUE constraint failed:
statistics_short_term.metadata_id, statistics_short_term.start_ts
```

raised from HA core's own recorder — `compile_missing_statistics` →
`_compile_statistics` → `StatisticsMetaManager.update_or_add` →
`_update_metadata`, failing on an autoflush of a pending `StatisticsShortTerm`
insert. There is no effy frame anywhere in the stack: this is Home Assistant's
*own* periodic statistics compiler failing on its own insert.

### Root cause

Effy writes `effy_*` statistics with `source: "recorder"` under the entity's own
id (ADR-003), so the recorder's own statistics compiler also treated these
entities, which have a `state_class` and a state history, as its own. Two
independent writers inserted rows for the same `(metadata_id, start_ts)`.

---

## Decision at the time

Users had to exclude `sensor.effy_*` from the recorder in `configuration.yaml`
(an integration cannot register such a filter itself). Effy documented it,
checked the recorder's `entity_filter` at setup and raised a repair issue if the
exclusion was missing. The cost was the manual edit and the loss of the raw
state history of these entities.

Rejected: dropping `_attr_state_class` from the live entities, which would have
stopped the compiler, because some frontend cards and the Energy dashboard need
the attribute to accept the entity as a source.

---

## Superseded by ADR-020

Once the slot job was synchronized with the recorder, the exclusion was no
longer needed (the human, 2026-10-13, confirmed 2026-10-16). The requirement,
the setup check and the repair issue are removed.
