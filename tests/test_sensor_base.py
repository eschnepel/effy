"""Every Effy sensor takes what they all share from ``EffyEntity`` (TASK-0072)."""

from __future__ import annotations

import ast

from tests.harness.loader import source_files


def _classes() -> dict[str, ast.ClassDef]:
    return {
        node.name: node
        for path in source_files("sensor")
        for node in ast.parse(path.read_text(encoding="utf-8")).body
        if isinstance(node, ast.ClassDef)
    }


def _bases(name: str) -> set[str]:
    node = _classes().get(name)
    if node is None:
        return set()
    direct = {base.id for base in node.bases if isinstance(base, ast.Name)}
    return direct.union(*[_bases(base) for base in direct])


def test_every_sensor_class_is_an_effy_entity() -> None:
    sensors = [n for n in _classes() if n.startswith("Effy") and n.endswith("Sensor")]
    assert len(sensors) > 10
    assert not [n for n in sensors if "EffyEntity" not in _bases(n)]


def test_only_the_base_defines_the_shared_members() -> None:
    shared = {"device_info", "entity_id", "async_added_to_hass", "async_will_remove_from_hass"}
    offenders = [
        f"{name}.{item.name}"
        for name, node in _classes().items()
        if name != "EffyEntity"
        for item in node.body
        if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef) and item.name in shared
    ]
    assert offenders == []
