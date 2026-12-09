# custom_components/googlefindmy/sound_pair.py
"""Pair rule for the Play/Stop sound actions of one device.

Google lists the actions a device accepts in ``supportedActions`` of its device
list entry. A sound needs a start and a stop action of the same kind: the
phone pair (action 1 rings, action 5 stops the ring) or the tracker pair
(action 31 plays, action 32 stops). A device offers sound only when one pair is
complete; half a pair would start a sound nobody can stop from Home Assistant,
or offer a stop without a start.

``pair_state`` classifies the reported actions, ``sound_route`` names the pair
a request uses. When both pairs are complete, the phone pair wins: a phone that
also lists the tracker actions rings through the phone action.

Pure: no Home Assistant import, no I/O, no logging.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Literal

PairState = Literal["complete", "partial", "none", "unknown"]
SoundRoute = Literal["phone", "tracker"]

PHONE_PAIR: frozenset[int] = frozenset({1, 5})
TRACKER_PAIR: frozenset[int] = frozenset({31, 32})
SOUND_ACTIONS: frozenset[int] = PHONE_PAIR | TRACKER_PAIR


def _phone_pair_complete(actions: frozenset[int]) -> bool:
    return PHONE_PAIR <= actions


def _tracker_pair_complete(actions: frozenset[int]) -> bool:
    return TRACKER_PAIR <= actions


def pair_state(actions: Collection[int] | None) -> PairState:
    """Return the state of the sound pairs in ``actions``.

    ``"unknown"`` for no reported action at all (the list said nothing),
    ``"complete"`` when the phone or the tracker pair is complete,
    ``"partial"`` when some sound action is listed but no pair is complete,
    and ``"none"`` when the device lists actions but no sound action.
    """
    if not actions:
        return "unknown"
    present = frozenset(actions)
    if _phone_pair_complete(present) or _tracker_pair_complete(present):
        return "complete"
    return "partial" if SOUND_ACTIONS.intersection(present) else "none"


def sound_route(actions: Collection[int] | None) -> SoundRoute | None:
    """Return the pair a sound request uses, or ``None`` without a complete pair.

    The phone pair comes first when both pairs are complete.
    """
    present = frozenset(actions or ())
    if _phone_pair_complete(present):
        return "phone"
    if _tracker_pair_complete(present):
        return "tracker"
    return None


__all__ = [
    "PHONE_PAIR",
    "SOUND_ACTIONS",
    "TRACKER_PAIR",
    "PairState",
    "SoundRoute",
    "pair_state",
    "sound_route",
]
