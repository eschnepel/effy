"""Pytest setup for the whole suite."""

import pytest

pytest.register_assert_rewrite("tests.harness")  # helpers assert too: keep the rich messages
