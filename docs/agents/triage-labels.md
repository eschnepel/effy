# Triage Labels

The skills speak in terms of five canonical triage roles. This file maps those roles to the states used in `tasks/`. A label is text in the task's `- **Status:**` line and its `tasks/INDEX.md` row (no separate tags). `done` is the closed state.

| Label in mattpocock/skills | Label in our tracker                                                       | Meaning                                                      |
| -------------------------- | -------------------------------------------------------------------------- | ------------------------------------------------------------ |
| `needs-triage`             | `todo — pending Gate 1`                                                    | A CAP proposal or draft task the human has not yet reviewed  |
| `needs-info`               | `todo — blocked by gate <name>` (or an open question for the human)        | Waiting on the human's answer or on a gate such as `G-perf`  |
| `ready-for-agent`          | `todo — Gate 2 approved`                                                   | Released by the human; an agent can implement it             |
| `ready-for-human`          | `todo — human step`                                                        | Needs the human: a run on the Pi, a decision, or a closing   |
| `wontfix`                  | `skipped` (not released) or `superseded` (replaced by other tasks)         | Will not be actioned                                         |

When a skill mentions a role (e.g. "apply the AFK-ready triage label"), write the corresponding text in the Status line and keep the INDEX row in step. Do not create GitHub labels.
