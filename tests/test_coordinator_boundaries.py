"""The coordinator's collaborators keep to their own state (TASK-0073)."""

from __future__ import annotations

import ast

from tests.harness.loader import source_files


def _attribute_chains() -> list[tuple[str, int, str, str]]:
    """Every ``self.<a>.<b>`` in the package: file, line, ``a``, ``b``."""
    return [
        (path.name, node.lineno, node.value.attr, node.attr)
        for path in source_files("coordinator")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Attribute)
        and isinstance(node.value.value, ast.Name)
        and node.value.value.id == "self"
    ]


def test_no_class_reaches_into_the_private_state_of_a_collaborator() -> None:
    collaborators = {"publication", "trigger", "integrals", "export", "estimates", "loss", "noise"}
    offenders = [
        f"{file}:{line} self.{owner}.{member}"
        for file, line, owner, member in _attribute_chains()
        if owner.lstrip("_") in collaborators and member.startswith("_")
    ]
    assert offenders == []


def test_no_collaborator_imports_the_coordinator() -> None:
    offenders = [
        path.name
        for path in source_files("coordinator")
        if path.name != "__init__.py"
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.ImportFrom)
        and any(alias.name == "EffyCoordinator" for alias in node.names)
    ]
    assert offenders == []
