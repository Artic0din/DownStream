from __future__ import annotations

import ast
from pathlib import Path

import pytest


AUTHENTICATION_PRIORITY = {
    "AMZN": ("pairing", "cookies"),
    "ATVP": ("cookies",),
    "AUBC": ("pairing",),
    "BINGE": ("pairing",),
    "DSNP": ("pairing", "credentials"),
    "HAYU": ("pairing", "cookies"),
    "HMAX": ("pairing", "cookies"),
    "NF": ("cookies", "credentials"),
    "NINE": ("pairing",),
    "PMTP": ("pairing", "cookies"),
    "SBS": ("pairing",),
    "SEVEN": ("pairing", "cookies"),
    "STAN": ("pairing", "cookies"),
    "TEN": ("pairing",),
}


@pytest.mark.parametrize(("tag", "methods"), AUTHENTICATION_PRIORITY.items())
def test_authentication_methods_match_real_priority(tag: str, methods: tuple[str, ...]) -> None:
    module = ast.parse((Path(tag) / "__init__.py").read_text(encoding="utf-8"))
    service = next(node for node in module.body if isinstance(node, ast.ClassDef) and node.name == tag)
    assignment = next(
        node
        for node in service.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "AUTH_METHODS" for target in node.targets)
    )
    assert ast.literal_eval(assignment.value) == methods
