# tests/test_ha_test_stack_contract.py
"""Keep the Home Assistant test stack on one pin that Dependabot can raise.

``poetry.lock`` is the only place that pins the newest Home Assistant release.
``pytest-homeassistant``, Home Assistant's own test harness, carries the
version of the release it requires exactly, so the lock must hold a matching
pair, and Dependabot raises both in one PR of the pip group ``ha-test-stack``.
Before this layout a second pin file followed the lock by hand, and every
Dependabot PR for Home Assistant stayed red until someone updated it.

``custom_components/googlefindmy/requirements-dev.txt`` serves pip-based
installs and the lock-free ``test_legacy_python`` job (Python 3.13, declared
floor). It pins none of the stack and selects the plugin by Python version:
``pytest-homeassistant`` from 3.14 on, the retired
``pytest-homeassistant-custom-component`` below. The floor job adds its pins
from a constraints file under ``$RUNNER_TEMP`` and changes no repository file.

No check here names a fixed release: a Dependabot PR that raises the pair must
pass without a follow-up commit. Blind spots: the checks read the files, they
do not resolve them; whether a release pair exists on PyPI shows only when
Poetry or pip installs it.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml
from packaging.requirements import Requirement

from tests.test_precommit_config_contract import (
    CATCH_ALL_GROUP,
    CI_PATH,
    DEPENDABOT_PATH,
    LOCK_PATH,
    NARROWING_GROUP_KEYS,
    _pip_entry,
    first_pip_group,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"
REQUIREMENTS_DEV_PATH = (
    REPO_ROOT / "custom_components" / "googlefindmy" / "requirements-dev.txt"
)
CURRENT_PLUGIN = "pytest-homeassistant"
LEGACY_PLUGIN = "pytest-homeassistant-custom-component"
PAIR = ("homeassistant", CURRENT_PLUGIN)
GROUP = "ha-test-stack"
# Exact pins on these would fight the lock or the floor job's constraints.
UNPINNED = ("homeassistant", CURRENT_PLUGIN, LEGACY_PLUGIN, "pytest-asyncio")
FLOOR_JOB = "test_legacy_python"


def _lock_versions(text: str) -> dict[str, str]:
    lock = tomllib.loads(text)
    return {str(entry["name"]): str(entry["version"]) for entry in lock["package"]}


def ha_lock_defects(versions: dict[str, str]) -> list[str]:
    """Return why a lock does not hold one matching Home Assistant test pair."""

    defects: list[str] = []
    ha = versions.get("homeassistant")
    plugin = versions.get(CURRENT_PLUGIN)
    if ha is None or plugin is None:
        defects.append(f"lock lacks {[n for n in PAIR if n not in versions]}")
    elif ha != plugin:
        defects.append(
            f"homeassistant {ha} and {CURRENT_PLUGIN} {plugin} differ; "
            "raise both together"
        )
    if LEGACY_PLUGIN in versions:
        defects.append(f"lock still holds {LEGACY_PLUGIN} {versions[LEGACY_PLUGIN]}")
    return defects


@pytest.mark.parametrize(
    ("versions", "expected"),
    [
        ({"homeassistant": "2030.1.0", CURRENT_PLUGIN: "2030.1.0"}, []),
        ({"homeassistant": "2030.2.1", CURRENT_PLUGIN: "2030.2.1"}, []),
        (
            {"homeassistant": "2030.2.0", CURRENT_PLUGIN: "2030.1.0"},
            [
                f"homeassistant 2030.2.0 and {CURRENT_PLUGIN} 2030.1.0 differ; "
                "raise both together"
            ],
        ),
        (
            {"homeassistant": "2030.1.0", LEGACY_PLUGIN: "0.13.999"},
            [
                f"lock lacks ['{CURRENT_PLUGIN}']",
                f"lock still holds {LEGACY_PLUGIN} 0.13.999",
            ],
        ),
    ],
    ids=["pair", "raised-pair", "one-raised", "legacy-only"],
)
def test_ha_lock_defects_finds_each_defect(
    versions: dict[str, str], expected: list[str]
) -> None:
    assert ha_lock_defects(versions) == expected


def test_lock_holds_a_matching_pair() -> None:
    defects = ha_lock_defects(_lock_versions(LOCK_PATH.read_text(encoding="utf-8")))

    assert defects == [], (
        f"{defects}. poetry.lock must hold homeassistant and {CURRENT_PLUGIN} "
        f"with the same version and no {LEGACY_PLUGIN}."
    )


def _requirement_lines() -> list[str]:
    lines: list[str] = []
    for raw in REQUIREMENTS_DEV_PATH.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            lines.append(line)
    return lines


def _requirements() -> list[Requirement]:
    return [
        Requirement(line) for line in _requirement_lines() if not line.startswith("-")
    ]


@pytest.mark.parametrize(
    ("python_version", "plugin"),
    [("3.13", LEGACY_PLUGIN), ("3.14", CURRENT_PLUGIN), ("3.15", CURRENT_PLUGIN)],
)
def test_requirements_select_one_plugin_per_python(
    python_version: str, plugin: str
) -> None:
    """Both plugins together stop the run (tests/helpers/ha_plugin.py)."""

    selected = sorted(
        req.name
        for req in _requirements()
        if req.name in (CURRENT_PLUGIN, LEGACY_PLUGIN)
        and (
            req.marker is None
            or req.marker.evaluate({"python_version": python_version})
        )
    )

    assert selected == [plugin]


def test_requirements_pin_nothing_of_the_stack() -> None:
    options = [line for line in _requirement_lines() if line.startswith("-c")]
    pinned = [
        str(req)
        for req in _requirements()
        if req.name in UNPINNED
        and any(spec.operator in ("==", "===", "~=") for spec in req.specifier)
    ]

    assert (options, pinned) == ([], []), (
        f"{REQUIREMENTS_DEV_PATH.relative_to(REPO_ROOT)} carries {options + pinned}; "
        "poetry.lock pins the newest release and the floor job pins its own axis."
    )


def _pyproject_specs(name: str) -> list[str]:
    data: dict[str, Any] = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))
    groups = data["tool"]["poetry"]["group"]
    found = [
        str(group["dependencies"][name])
        for group in groups.values()
        if name in group.get("dependencies", {})
    ]
    return found


@pytest.mark.parametrize("package", PAIR)
def test_pyproject_sets_no_upper_bound(package: str) -> None:
    """An upper bound would stop Dependabot at that release."""

    specs = _pyproject_specs(package)

    assert specs, f"{package} is missing from the Poetry groups"
    for spec in specs:
        assert not re.search(r"<|\^|~|==", spec), (
            f"{package} = {spec!r} in pyproject.toml caps the release; use '>='"
        )
    assert not _pyproject_specs(LEGACY_PLUGIN), (
        f"{LEGACY_PLUGIN} belongs to the floor job only, not to the Poetry groups"
    )


def floor_job_repository_writes(workflow: dict[str, Any]) -> list[str]:
    """Return the steps of the floor job that edit files in place."""

    job = (workflow.get("jobs") or {}).get(FLOOR_JOB) or {}
    return [
        str(step.get("name"))
        for step in job.get("steps") or []
        if re.search(r"\bsed\s+(-\w*\s+)*-i", str(step.get("run", "")))
    ]


def test_floor_job_writes_no_repository_file() -> None:
    """The floor's pins go to $RUNNER_TEMP; the tests read the committed files."""

    workflow = yaml.safe_load(CI_PATH.read_text(encoding="utf-8"))

    assert floor_job_repository_writes(workflow) == []


def test_floor_job_repository_writes_sees_sed_in_place() -> None:
    workflow = {
        "jobs": {
            FLOOR_JOB: {
                "steps": [
                    {"name": "a", "run": "sed -i -E '/x/d' f"},
                    {"name": "b", "run": "sed -E -i 's/a/b/' f"},
                    {"name": "c", "run": "sed -n 1p f"},
                ]
            }
        }
    }

    assert floor_job_repository_writes(workflow) == ["a", "b"]


def _dependabot() -> dict[str, Any]:
    loaded = yaml.safe_load(DEPENDABOT_PATH.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def ha_pair_group_defects(config: dict[str, Any]) -> list[str]:
    """Return why the Dependabot setup could split the pair or mix it with others.

    Both packages must land in ``GROUP``, which names only them and sets none
    of ``NARROWING_GROUP_KEYS``: Dependabot counts the yearly step of the
    calendar version (``2026.x`` to ``2027.1``) as a major update, and a group
    limited to some update types would let that update fall through.
    """

    groups = {name: first_pip_group(config, name) for name in PAIR}
    if groups != dict.fromkeys(PAIR, GROUP):
        return [f"pair in groups {groups}"]
    spec = (_pip_entry(config).get("groups") or {})[GROUP]
    defects: list[str] = []
    foreign = [str(p) for p in spec.get("patterns", []) if str(p) not in PAIR]
    if foreign:
        defects.append(f"group {GROUP!r} also matches {foreign}")
    narrowing = [key for key in NARROWING_GROUP_KEYS if key in spec]
    if narrowing:
        defects.append(f"group {GROUP!r} sets {narrowing}; leave these keys off")
    return defects


def _pip_config(groups: dict[str, Any]) -> dict[str, Any]:
    return {"updates": [{"package-ecosystem": "pip", "groups": groups}]}


_PAIR_GROUP: dict[str, Any] = {"patterns": list(PAIR)}
_CATCH_ALL: dict[str, Any] = {"patterns": ["*"], "update-types": ["minor", "patch"]}


@pytest.mark.parametrize(
    ("groups", "expected"),
    [
        ({GROUP: _PAIR_GROUP, CATCH_ALL_GROUP: _CATCH_ALL}, []),
        (
            {CATCH_ALL_GROUP: _CATCH_ALL, GROUP: _PAIR_GROUP},
            [f"pair in groups {dict.fromkeys(PAIR, CATCH_ALL_GROUP)}"],
        ),
        (
            {
                GROUP: {"patterns": ["homeassistant", LEGACY_PLUGIN]},
                CATCH_ALL_GROUP: _CATCH_ALL,
            },
            [
                "pair in groups "
                f"{ {'homeassistant': GROUP, CURRENT_PLUGIN: CATCH_ALL_GROUP} }"
            ],
        ),
        (
            {GROUP: {"patterns": [*PAIR, "aiohttp"]}, CATCH_ALL_GROUP: _CATCH_ALL},
            [f"group {GROUP!r} also matches ['aiohttp']"],
        ),
        (
            {
                GROUP: {**_PAIR_GROUP, "update-types": ["minor"]},
                CATCH_ALL_GROUP: _CATCH_ALL,
            },
            [f"group {GROUP!r} sets ['update-types']; leave these keys off"],
        ),
    ],
    ids=["clean", "below-catch-all", "legacy-name", "foreign-pattern", "narrowed"],
)
def test_ha_pair_group_defects_finds_each_defect(
    groups: dict[str, Any], expected: list[str]
) -> None:
    """Each way of splitting or mixing the pair is reported on its own."""

    assert ha_pair_group_defects(_pip_config(groups)) == expected


def test_dependabot_moves_the_ha_pair_together() -> None:
    """Both packages land in one group of their own, above the catch-all group."""

    defects = ha_pair_group_defects(_dependabot())

    assert defects == [], (
        f"{defects}. Put {list(PAIR)} into the pip group {GROUP!r} above "
        f"{CATCH_ALL_GROUP!r} in .github/dependabot.yml, with no other pattern "
        f"and without {list(NARROWING_GROUP_KEYS)}."
    )
