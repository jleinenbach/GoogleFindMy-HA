# tests/test_cache_reference_reused_position.py
"""A position the entry path copies from the cached row is no measurement.

A poll or manual-locate answer that only names a place (``semantic_name``)
gets the cached row's coordinates and radius copied in before the fusion runs:
either as the semantic-only fallback (``should_preserve_previous_coordinates``
on the poll path, its ``setdefault`` twin on the locate path) or by the Google
Home filter when it keeps the previous precise fix inside the home zone. The
report then looks like a fresh measurement at the old place, and the reference
fix behind the row was renewed with the answer's stamp, so a precise fix could
stay "fresh" for as long as such answers kept arriving (Codex review on #1531,
thread 4862435558).

FUSION-INV-21: these tests drive the real entry points (poll cycle and manual
locate, the fusion not stubbed), one per copying site, and pin that the
reference fix keeps its own position, radius and stamp.
"""

from __future__ import annotations

import time
from typing import Any

import pytest

from custom_components.googlefindmy.coordinator import GoogleFindMyCoordinator
from tests.test_cache_fusion_duplicate_paths import (
    _DEVICE,
    _coordinator,
    _locate,
    _poll,
)

# These tests examine what an automatic location request does, so every
# tracker in them is turned on; without a stored choice none would be polled.
pytestmark = pytest.mark.usefixtures("automatic_polling_on")

_LAT = 49.866
_LON = 10.839
# About 5 m and 600 m north of the precise fix, in degrees of latitude.
_NORTH_5_M = 5.0 / 111_195.0
_NORTH_600_M = 600.0 / 111_195.0


class _HomeFilter:
    """A Google Home filter that proposes the home zone around the precise fix."""

    def should_filter_detection(
        self, _dev_id: str, _semantic_name: str
    ) -> tuple[bool, dict[str, Any]]:
        return False, {"latitude": _LAT, "longitude": _LON, "radius": 200.0}


def _fix(seen: float, accuracy: float, north: float = 0.0) -> dict[str, Any]:
    return {
        "latitude": _LAT + north,
        "longitude": _LON,
        "accuracy": accuracy,
        "last_seen": seen,
        "status": "coordinate",
    }


def _reference(coordinator: GoogleFindMyCoordinator) -> dict[str, Any] | None:
    store = getattr(coordinator, "_device_reference_fix", None) or {}
    ref = store.get(_DEVICE)
    return None if ref is None else dict(ref)


def _rejects(counts: dict[str, int], name: str) -> int:
    return int(counts.get(name, 0))


_ENTRIES = {"poll": _poll, "locate": _locate}


@pytest.mark.asyncio
@pytest.mark.parametrize("site", ["semantic-only", "google-home"])
@pytest.mark.parametrize("entry", ["poll", "locate"])
async def test_copied_position_keeps_the_reference_fix(
    monkeypatch: pytest.MonkeyPatch, entry: str, site: str
) -> None:
    """FUSION-INV-21: the answer takes the row's position, the reference stays.

    The copy is committed (the row carries the answer's stamp), but the
    reference fix keeps the precise 10 m measurement with its own stamp.
    """

    now = float(int(time.time()))  # the cache keeps whole seconds
    t0 = now - 4100.0
    coordinator, _counts = _coordinator(monkeypatch, {})
    if site == "google-home":
        coordinator._get_google_home_filter = _HomeFilter  # type: ignore[method-assign]
    coordinator.update_device_cache(_DEVICE, _fix(t0, 10.0))
    before = _reference(coordinator)
    assert before is not None and before["last_seen"] == t0

    coordinator.api.report = {  # type: ignore[attr-defined]
        "semantic_name": "Kitchen speaker",
        "last_seen": t0 + 3800.0,
        "status": "semantic",
    }
    await _ENTRIES[entry](coordinator)

    row = coordinator._device_location_data[_DEVICE]
    assert row["last_seen"] == t0 + 3800.0  # the answer was committed
    assert row["latitude"] == pytest.approx(_LAT, abs=1e-9)  # with the old place
    after = _reference(coordinator)
    assert after is not None
    assert after["last_seen"] == t0
    assert after["accuracy"] == pytest.approx(10.0)
    assert after["latitude"] == pytest.approx(_LAT, abs=1e-9)


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True], ids=["running", "after-restart"])
@pytest.mark.parametrize(
    "site",
    ["semantic-only", "google-home", "push-place-only", "push-place-with-radius"],
)
async def test_codex_sequence_accepts_the_coarse_report_once_the_fix_is_stale(
    monkeypatch: pytest.MonkeyPatch, site: str, restart: bool
) -> None:
    """The Codex sequence of thread 4862435558, and the copied row as stand-in.

    10 m fix at t0, a place-only answer at t0 + 3800, a 76 m fix 5 m away at
    t0 + 3900, a 280 m report 600 m away at t0 + 4100. All steps run at "now"
    (t0 + 4100), so the precise fix has expired (default ``stale_threshold``
    3900 s) when the 76 m fix arrives, and the previous row would stand in for
    it (``_advance_reference_fix``): that row is the copy, 10 m under the answer's stamp,
    and the accuracy gate #216 refused the 280 m report against it. The 76 m
    fix becomes the reference instead and accepts it (280 < 4 * 76).

    ``push-place-only`` and ``push-place-with-radius`` are the same copy made
    by the merge (FUSION-INV-19). Without a radius the merged row is flagged
    estimated and never stands in; with a 10 m radius of its own it does, under
    the answer's stamp. ``after-restart`` starts the answer without a reference
    fix in RAM.
    """

    now = float(int(time.time()))  # the cache keeps whole seconds
    t0 = now - 4100.0
    coordinator, counts = _coordinator(monkeypatch, {})
    if site == "google-home":
        coordinator._get_google_home_filter = _HomeFilter  # type: ignore[method-assign]
    coordinator.update_device_cache(_DEVICE, _fix(t0, 10.0))
    if restart:
        coordinator._device_reference_fix.clear()
    answer = {
        "semantic_name": "Kitchen speaker",
        "last_seen": t0 + 3800.0,
        "status": "semantic",
    }
    if site == "push-place-with-radius":
        coordinator.update_device_cache(_DEVICE, {**answer, "accuracy": 10.0})
    elif site == "push-place-only":
        coordinator.update_device_cache(_DEVICE, answer)
    else:
        coordinator.api.report = answer  # type: ignore[attr-defined]
        await _poll(coordinator)
    assert coordinator._device_location_data[_DEVICE]["last_seen"] == t0 + 3800.0
    coordinator.update_device_cache(_DEVICE, _fix(t0 + 3900.0, 76.0, _NORTH_5_M))
    ref = _reference(coordinator)
    assert ref is not None and ref["last_seen"] == t0 + 3900.0
    assert ref["accuracy"] == pytest.approx(76.0)
    coordinator.update_device_cache(_DEVICE, _fix(t0 + 4100.0, 280.0, _NORTH_600_M))

    assert _rejects(counts, "accuracy_gate_rejects") == 0
    assert coordinator._device_location_data[_DEVICE]["last_seen"] == t0 + 4100.0
