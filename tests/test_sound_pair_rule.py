# tests/test_sound_pair_rule.py
"""The sound pair rule over the actions a device reports (``sound_pair``).

T = {1, 5} is the phone pair (ring, stop ring), K = {31, 32} the tracker pair
(play, stop). A device offers sound only with a complete pair; the phone pair
wins when both are complete.

``plan_sound_button_misses`` counts the lists in which a device reports no
sound action; the tests fetch it through the module, so a missing function
fails at the assertion and not at the import of this file.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from custom_components.googlefindmy import sound_pair
from custom_components.googlefindmy.sound_pair import pair_state, sound_route


@pytest.mark.parametrize(
    ("actions", "expected"),
    [
        pytest.param((1, 5), "complete", id="phone_pair"),
        pytest.param((31, 32), "complete", id="tracker_pair"),
        pytest.param((1, 5, 31, 32), "complete", id="both_pairs"),
        pytest.param((1,), "partial", id="only_action_1"),
        pytest.param((32,), "partial", id="only_action_32"),
        pytest.param((1, 32), "partial", id="mixed_halves"),
        pytest.param((1, 5, 32), "complete", id="phone_pair_with_32"),
        pytest.param((30,), "none", id="no_sound_action"),
        pytest.param((), "unknown", id="empty"),
    ],
)
def test_pair_state(actions: tuple[int, ...], expected: str) -> None:
    assert pair_state(actions) == expected


@pytest.mark.parametrize(
    ("actions", "expected"),
    [
        pytest.param((1, 5), "phone", id="phone_pair"),
        pytest.param((31, 32), "tracker", id="tracker_pair"),
        pytest.param((1, 5, 31, 32), "phone", id="both_pairs"),
        pytest.param((1,), None, id="only_action_1"),
        pytest.param((1, 5, 32), "phone", id="phone_pair_with_32"),
    ],
)
def test_sound_route(actions: tuple[int, ...], expected: str | None) -> None:
    assert sound_route(actions) == expected


def _plan() -> Callable[..., Any]:
    plan = getattr(sound_pair, "plan_sound_button_misses", None)
    assert plan is not None, "sound_pair.plan_sound_button_misses is missing"
    return plan


def test_misses_count_up_and_remove_at_the_threshold() -> None:
    plan = _plan()
    first = plan({}, {"buds": (30,)}, list_counts=True, required=2)
    assert first.misses == {"buds": 1}
    assert first.remove == ()

    second = plan(first.misses, {"buds": (30,)}, list_counts=True, required=2)
    assert second.misses == {"buds": 2}
    assert second.remove == ("buds",)

    third = plan(second.misses, {"buds": (30,)}, list_counts=True, required=2)
    assert third.misses == {"buds": 2}
    assert third.remove == ()


def test_misses_reset_when_a_sound_action_returns() -> None:
    plan = _plan()
    first = plan({}, {"buds": (30,)}, list_counts=True, required=2)
    assert first.misses == {"buds": 1}

    reset = plan(first.misses, {"buds": (30, 31)}, list_counts=True, required=2)
    assert reset.misses == {}
    assert reset.remove == ()


@pytest.mark.parametrize(
    "reason", [pytest.param("skip_reason"), pytest.param("dropped_candidates")]
)
def test_misses_unchanged_without_a_counting_list(reason: str) -> None:
    # Both reasons reach the rule the same way: the list does not count.
    del reason
    plan = _plan()
    result = plan({"buds": 1}, {"buds": (30,)}, list_counts=False, required=2)
    assert result.misses == {"buds": 1}
    assert result.remove == ()


def test_misses_unchanged_for_empty_actions() -> None:
    plan = _plan()
    for empty in ((), None):
        result = plan({"buds": 1}, {"buds": empty}, list_counts=True, required=2)
        assert result.misses == {"buds": 1}
        assert result.remove == ()
