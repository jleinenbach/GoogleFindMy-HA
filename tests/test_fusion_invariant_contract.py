# tests/test_fusion_invariant_contract.py
"""Every fusion invariant in the contract has a test, and every test's invariant is listed.

The invariants of the aged overlap fusion carry an identifier ``FUSION-INV-n``
in ``custom_components/googlefindmy/AGENTS.md``. A test names the invariant it
protects in its docstring. This file compares both sets, so a later change can
neither drop the last test of an invariant nor cite one the contract no longer
lists, and it binds the release invariant to the constant it rests on.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "custom_components" / "googlefindmy" / "AGENTS.md"
_ID = re.compile(r"FUSION-INV-\d+")


def _test_ids() -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for path in sorted((ROOT / "tests").glob("test_*.py")):
        if path.name == Path(__file__).name:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef)
            ) and node.name.startswith("test_"):
                for ident in _ID.findall(ast.get_docstring(node) or ""):
                    found.setdefault(ident, []).append(f"{path.name}::{node.name}")
    return found


def _contract_ids() -> set[str]:
    return set(_ID.findall(CONTRACT.read_text(encoding="utf-8")))


def test_every_contract_invariant_is_named_by_a_test() -> None:
    missing = _contract_ids() - set(_test_ids())
    assert not missing, f"invariants without a test: {sorted(missing)}"


def test_every_named_invariant_is_in_the_contract() -> None:
    contract = _contract_ids()
    orphans = {i: t for i, t in _test_ids().items() if i not in contract}
    assert not orphans, f"tests name invariants the contract does not list: {orphans}"


def test_contract_lists_invariants() -> None:
    assert _ID.search(CONTRACT.read_text(encoding="utf-8")), (
        "contract lists no FUSION-INV"
    )


def test_release_invariant_names_its_constant() -> None:
    """The contract line of the reference release names the module constant it rests on."""
    lines = [
        line
        for line in CONTRACT.read_text(encoding="utf-8").splitlines()
        if "FUSION-INV-17" in line
    ]
    assert lines and all("FUSION_REFERENCE_RELEASE_K" in line for line in lines), lines
