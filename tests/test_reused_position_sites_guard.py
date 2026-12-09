# tests/test_reused_position_sites_guard.py
"""Every site that copies a cached position into a report marks the copy.

FUSION-INV-21 rests on one helper: ``carry_reused_accuracy`` sets
``POSITION_REUSED_KEY`` on a report into which an entry path copied the cached
row's position, and the fusion keeps the reference fix for it. A new copying
site that writes the coordinates without the helper would bring the defect of
Codex review thread 4862435558 back unnoticed, because the fusion only sees a
report with a complete position.

This guard reads the coordinator modules: inside a function, a name bound to a
row of ``_device_location_data`` (``self._device_location_data.get(...)`` or
``[...]``) is a cached row, and writing its ``latitude`` or ``longitude`` into
another mapping (subscript assignment or ``setdefault``) is a copying site. The
statement block of such a site must call ``carry_reused_accuracy``; the block,
not the function, because the poll cycle is one function with several sites.
A row reached any other way (a parameter, an attribute chain) is outside what
the guard sees.
"""

from __future__ import annotations

import ast
from pathlib import Path

_COORDINATOR = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "googlefindmy"
    / "coordinator"
)
_COORDS = {"latitude", "longitude"}


def _is_cached_row_read(node: ast.AST) -> bool:
    """``self._device_location_data.get(...)`` or ``self._device_location_data[...]``."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        base = node.func.value
        return (
            node.func.attr == "get"
            and isinstance(base, ast.Attribute)
            and (base.attr == "_device_location_data")
        )
    if isinstance(node, ast.Subscript):
        base = node.value
        return isinstance(base, ast.Attribute) and base.attr == "_device_location_data"
    return False


def _names(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _const_key(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _is_copy(stmt: ast.stmt, cached: set[str]) -> bool:
    """A statement that writes a cached row's coordinate into another mapping."""
    if isinstance(stmt, ast.Assign):
        return any(
            isinstance(target, ast.Subscript)
            and _const_key(target.slice) in _COORDS
            and bool(_names(stmt.value) & cached)
            for target in stmt.targets
        )
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        call = stmt.value
        return (
            isinstance(call.func, ast.Attribute)
            and call.func.attr == "setdefault"
            and len(call.args) == 2
            and _const_key(call.args[0]) in _COORDS
            and bool(_names(call.args[1]) & cached)
        )
    return False


def _is_helper_call(stmt: ast.stmt) -> bool:
    if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)):
        return False
    callee = stmt.value.func
    name = callee.id if isinstance(callee, ast.Name) else getattr(callee, "attr", "")
    return name == "carry_reused_accuracy"


def _blocks(func: ast.AST) -> list[list[ast.stmt]]:
    """Every statement list inside ``func`` (bodies, else branches, handlers)."""
    blocks: list[list[ast.stmt]] = []
    for node in ast.walk(func):
        for field in ("body", "orelse", "finalbody"):
            value = getattr(node, field, None)
            if isinstance(value, list) and value and isinstance(value[0], ast.stmt):
                blocks.append(value)
    return blocks


def _copying_sites(func: ast.AST) -> list[tuple[int, bool]]:
    """(line, marked) for every copy; marked when the same block calls the helper."""
    cached: set[str] = set()
    for node in ast.walk(func):
        if isinstance(node, ast.Assign) and _is_cached_row_read(node.value):
            cached |= {t.id for t in node.targets if isinstance(t, ast.Name)}
    sites: list[tuple[int, bool]] = []
    for block in _blocks(func):
        marked = any(_is_helper_call(stmt) for stmt in block)
        sites += [(stmt.lineno, marked) for stmt in block if _is_copy(stmt, cached)]
    return sorted(sites)


def _scan() -> tuple[list[str], list[str]]:
    sites: list[str] = []
    unmarked: list[str] = []
    for path in sorted(_COORDINATOR.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for func in ast.walk(tree):
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            where = f"{path.relative_to(_COORDINATOR)}::{func.name}"
            for line, marked in _copying_sites(func):
                sites.append(f"{where}:{line}")
                if not marked:
                    unmarked.append(f"{where}:{line}")
    return sites, unmarked


def test_every_copying_site_marks_the_reused_position() -> None:
    """FUSION-INV-21: a function that copies a cached position calls the helper."""
    _sites, unmarked = _scan()
    assert unmarked == []


def test_the_guard_sees_the_known_copying_sites() -> None:
    """Positive control: the poll cycle and the manual locate copy positions.

    If this fails because a site moved, follow it; if it fails because the guard
    no longer sees any site, the guard has gone blind.
    """
    sites, _unmarked = _scan()
    assert sum(site.startswith("polling.py::") for site in sites) == 4, sites
    assert sum(site.startswith("locate.py::") for site in sites) == 4, sites


def test_the_guard_flags_a_copy_without_the_helper() -> None:
    """Red probe built at run time: one block marks its copy, the other does not.

    The second block sits in the same function as a helper call, which is the
    case a per-function check would miss.
    """
    source = (
        "def f(self, dev_id, location, other):\n"
        "    prev = self._device_location_data.get(dev_id, {})\n"
        "    if location:\n"
        "        location['latitude'] = prev.get('latitude')\n"
        "        carry_reused_accuracy(location, prev)\n"
        "    else:\n"
        "        other.setdefault('longitude', prev.get('longitude'))\n"
    )
    func = ast.parse(source).body[0]
    assert _copying_sites(func) == [(4, True), (7, False)]
