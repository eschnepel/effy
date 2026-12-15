# Issue tracker: `tasks/` folder

Work for this repo is tracked as markdown files in `tasks/`, not in GitHub
Issues.

## Conventions

- One task per file: `tasks/TASK-NNNN-<slug>.md`, numbered upward from the
  highest existing number. A follow-up fix to a task is
  `TASK-NNNN-<slug>-patch-N.md`; a split task gets letter suffixes
  (`TASK-0045a-...`).
- Every task file starts with `# Task: <title>`, then these bullets, in this
  order:
  - `- **Status:**` the state and its label (see `triage-labels.md`), with dates
    and who closed it
  - `- **Capability:**` the `CAP-n` it belongs to (capabilities are listed in
    `tasks/adr-capability.md`)
  - `- **Related ADRs:**` the ADRs in `adr/`
  - `- **Dependencies:**` the task slugs it is blocked by, or `none`; these are
    the **blocking edges**
  - `- **Gate:**` what the human approved and when, or what is still pending
- The body has `## Goal`, `## Acceptance Criteria` (Given/Then), and where
  useful `## Evidence`, `## Decisions of the human` and `## Review`.
- Every task also has one row in the table of `tasks/INDEX.md`:
  `| Slug | Title | Status | Dependencies | Worker |`. Keep the row and the task
  file's Status in step.
- Changes to scope, gates or status are logged as a row in the Refinement Log of
  `tasks/INDEX.md`.
- A new external dependency is recorded in `tasks/DEPENDENCIES.md`.
- Comments and conversation history append to the bottom of the task file.

## When a skill says "publish to the issue tracker"

Create a new `tasks/TASK-NNNN-<slug>.md` in the format above, add its row to
`tasks/INDEX.md`, and add a Refinement Log row. Do not create GitHub issues. A
spec becomes an ADR in `adr/` plus its tasks; there is no separate spec file.

## When a skill says "fetch the relevant ticket"

Read `tasks/TASK-NNNN-<slug>.md`. The user will normally pass the slug or the
number. Read the ADRs named under `Related ADRs`.

## Wayfinding operations

Used by `/wayfinder`.

- **Map**: a section in `tasks/INDEX.md` (or a `tasks/<effort>-map.md` file
  linked from it) with the Notes, Decisions-so-far and Fog.
- **Child ticket**: a task file as above, with the question in the body and a
  `Type:` bullet (`research`/`prototype`/`grilling`/`task`).
- **Blocking**: the `Dependencies` bullet. A task is unblocked when every task
  it lists is `done` (or `skipped`/`superseded`).
- **Frontier**: scan the INDEX table for `todo` tasks that are unblocked and
  whose Gate is approved; lowest number wins.
- **Claim**: put `in progress` in the Status line and save before any work.
- **Resolve**: record the answer in the task file, set Status to `done`, and log
  a Refinement Log row.
