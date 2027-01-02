# Task: Merge amendments: statistics, slot timer and derived power

- **Status:** done (2027-01-02, closed by the maintainer after review)
- **Capability:** none (cross-cutting maintenance; human request 2026-12-23)
- **Related ADRs:** ADR-002, 003, 006, 007, 010, 011, 012, 013, 014, 015, 016
- **Dependencies:** TASK-0074-adr-amendment-merge-rule
- **Gate:** released by the maintainer's "Continue".

## Goal

These ADRs amend one another and describe one pipeline, so one writer merges
them together by the rule of TASK-0074.

## Scope

| ADR | What to merge |
| -- | -- |
| 002 | 1 amendment (about a third of the file) |
| 003 | 4 amendments (about a third of the file) |
| 006 | 1 amendment; says which parts describe the disabled live path |
| 007 | "Amended" header and the superseded "Initial approach" section |
| 010 | 1 amendment and "Corrections to earlier ADRs" |
| 011 | 4 amendments |
| 012 | 3 amendments |
| 013 | 2 amendments |
| 014 | 2 amendments (about half of the file) |
| 015 | 1 amendment |
| 016 | 3 amendments |

## Acceptance Criteria

- Given each ADR of the table, then it meets the acceptance criteria of
  TASK-0074.
- Given a constant or behaviour changed more than once (for example
  `TRAPEZOID_MAX_MINUTES` or `RECENT_RECALC_WINDOW`), then each ADR states the
  value in force or points to the one ADR that owns it, checked against the
  code.
- Given ADR-009 (superseded by ADR-012), then it stays as it is, with its
  status.
- Given an ADR whose path is disabled (006, 007, parts of 010), then its status
  says so.

## Evidence

Unconfirmed markers exist in ADR-011, 012, 013, 014, 015 and 016.

## Delivered Artifacts

- `adr/002, 003, 006, 007, 010–016` → each one current text, no amendment
  sections. ADR-009 is unchanged.
- External dependencies added: none

## Comments

Values changed more than once are owned by one ADR, checked against the code:
distribution cap 120 min, recent range 20 min, rewrite bound 1 day and the
lookback stages in ADR-014; the slot job's probe and watchdog in ADR-011.

Decisions marked unconfirmed stay marked: ADR-011 (trigger signature, hour
rewrite details), ADR-014 (items of the rewrite range), ADR-015 (the second
cache), ADR-016 (unsettled slots). Task and audit numbers that only dated a
decision are gone; git has them.

Left as found (the merge changes no decision):

- ADR-006's consequences still speak of a "clear upgrade path to Option C",
  which the same ADR says is implemented.

Review of commit `e4f10c9` (2027-01-01): the merge is largely sound. Fixed
since: the watchdog's firing time was lost (ADR-011); ADR-014 named only the
full recalculation for hourly values and denied that the larger cap rewrites
more rows; ADR-016 tied the live push to writing; ADR-003's table read `mean`
for every `TOTAL`.

Review of the fixes (2027-01-02): they hold against the code. Closed by the
maintainer.
