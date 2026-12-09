# tests/test_sound_pair_rule.py
"""The sound pair rule over the actions a device reports (``sound_pair``).

T = {1, 5} is the phone pair (ring, stop ring), K = {31, 32} the tracker pair
(play, stop). A device offers sound only with a complete pair; the phone pair
wins when both are complete. Case names follow the case matrix L-6 of the plan
(P1 to P12).
"""

from __future__ import annotations

import pytest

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
