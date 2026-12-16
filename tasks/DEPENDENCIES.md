# Project Dependencies

> Maintained by the Lead Agent. Workers append entries; never edit existing ones
> without Lead approval. One entry per library — no duplicates.

This change set adds **no new external dependencies** except numpy (TASK-0060,
below) (TASK-0039 to TASK-0044, the EPS/UPS port, are standard library only as
well; the signed split is pure Python in `calculation.py`) (nor do TASK-0017 to
TASK-0027: the efficiency machines are pure Python on the standard library).
Entries below record what already exists so workers don't add redundant
installs.

## homeassistant (runtime-provided)

- **Install:** already provided by the Home Assistant runtime (`hacs.json`: min
  2024.1.0) — do not install separately; never imported by `calculation.py`
- **Import:**
  `from homeassistant.components.recorder import get_instance as get_recorder`
  (as in `history.py`)
- **Added by task:** pre-existing
- **Purpose:** recorder / statistics APIs used by `history.py`; stubbed (not
  installed) in tests via `sys.modules` — see `tests/test_coordinator_slot.py`

## numpy (>=1.26.0)

- **Install:** `uv sync` (project dependency, pinned in `uv.lock`); in Home
  Assistant it is installed from `manifest.json` `requirements`
  (`numpy>=1.26.0`) and ships with core
- **Import:** `import numpy as np` (in `calculation.py`)
- **Added by task:** TASK-0060
- **Purpose:** the bounded least squares of the loss fit (ADR-030 decision 5):
  dense normal equations, the free-variable solves and the day bootstrap. The
  human chose numpy over a standard-library solver on 2026-12-14 and confirmed
  the version on 2026-12-16 (compatible with the minimum Home Assistant version
  of `hacs.json`). No scipy.

---

## pytest 9.1.1

- **Install:** `uv sync` (dev group, pinned in `uv.lock`)
- **Import:** `import pytest`
- **Added by task:** pre-existing
- **Purpose:** test runner (`pytest.ini`: `asyncio_mode = auto`,
  `testpaths = tests`)

## pytest-asyncio 1.4.0

- **Install:** `uv sync` (dev group)
- **Import:** none needed — `asyncio_mode = auto`, write plain
  `async def test_...`
- **Added by task:** pre-existing
- **Purpose:** async tests (e.g. `async_recalculate_recent`)

## mypy 2.1.0

- **Install:** `uv sync` (dev group)
- **Import:** n/a (CLI):
  `mypy custom_components/effy tests --config-file mypy.ini`
- **Added by task:** pre-existing
- **Purpose:** `--strict` typing gate (ADR-000 §1)

## ruff 0.15.20

- **Install:** `uv sync` (dev group)
- **Import:** n/a (CLI): `ruff format custom_components/ tests/` and
  `ruff check custom_components/ tests/`
- **Added by task:** pre-existing
- **Purpose:** formatting + linting gate (ADR-000 §1), line length 100

## pytest-cov 7.1.0 (with coverage.py 7.14.3)

- **Install:** `uv sync` (dev group, pinned in `uv.lock`; already declared
  before TASK-0028, the task configures and records it)
- **Import:** n/a (pytest plugin, CLI): `pytest --cov --cov-report=term-missing`
  (branch coverage is configured in `pyproject.toml` under
  `[tool.coverage.run]`)
- **Added by task:** TASK-0028 (declared earlier, first used here)
- **Purpose:** branch coverage of `custom_components/effy`. **Development
  only:** it is not in `manifest.json` and nothing under `custom_components/`
  imports it.
