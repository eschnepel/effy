## Agent skills

### Worktrees

Create git worktrees for subagents inside the workspace, in the `.worktrees/`
subfolder of the repo root (`.worktrees/TASK-NNNN`), never next to the repo or
anywhere else outside it. File-creation tool calls to paths outside the
workspace can hang waiting for an invisible permission prompt. `.worktrees/` is
git-ignored.

### Linting and formatting

Run ruff, ruff-format, mdformat and mypy only through pre-commit:
`uv.exe run pre-commit run --all-files`. Run it before every commit and before
every merge of another branch (such as the integration branch) into your own
branch, so the formatting changes stay small and conflicts stay small. Fix
everything it reports and commit the result. Line-ending-only changes that
mdformat makes should be committed as they are.

### Issue tracker

Issues are markdown files in the `tasks/` folder (`TASK-NNNN-<slug>.md`, indexed
in `tasks/INDEX.md`). See `docs/agents/issue-tracker.md`.

### Triage labels

Triage roles map to the Status values and gates of the task files
(`todo — pending Gate 1`, `todo — Gate 2 approved`, `skipped`, ...). See
`docs/agents/triage-labels.md`.

### Domain docs

Single-context: `GLOSSARY.md` at the root and ADRs in `adr/`. See
`docs/agents/domain.md`.
