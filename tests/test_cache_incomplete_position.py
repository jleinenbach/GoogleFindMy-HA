# tests/test_cache_incomplete_position.py
"""A position is a pair of finite coordinates, or it is no position.

A payload with only one coordinate, or with ``NaN``, infinity or a value out of
range as one of them, used to be merged field by field: the row then mixed the
new latitude with the old longitude, a place nobody measured, or published
``NaN``. And an update without any position replaced the radius of the kept
position by the 200 m fallback, so a precise fix looked estimated.

Every case goes through ``update_device_cache``, the way the push path does.
The poll cycle and the manual locate check the pair before (``_normalize_coords``).
"""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory

from tests.test_cache_update_branches import T0, _coordinator, _place, _row

_LAT, _LON = _place(300, 300)

_BROKEN: dict[str, dict[str, Any]] = {
    "only-latitude": {"latitude": _LAT},
    "only-longitude": {"longitude": _LON},
    "latitude-none": {"latitude": None, "longitude": _LON},
    "latitude-nan": {"latitude": math.nan, "longitude": _LON},
    "longitude-nan-text": {"latitude": _LAT, "longitude": "nan"},
    "both-nan": {"latitude": math.nan, "longitude": math.nan},
    "longitude-inf": {"latitude": _LAT, "longitude": math.inf},
    "latitude-text": {"latitude": "north", "longitude": _LON},
    "latitude-out-of-range": {"latitude": 95.0, "longitude": _LON},
    "longitude-out-of-range": {"latitude": _LAT, "longitude": -180.5},
}


@pytest.fixture
def coord(freezer: FrozenDateTimeFactory) -> Any:
    freezer.move_to(datetime.fromtimestamp(T0 + 3000, tz=UTC))
    return _coordinator(None)


def _state(coord: Any) -> dict[str, Any]:
    return dict(coord._device_location_data["dev"])


def _geometry(row: dict[str, Any]) -> dict[str, Any]:
    keys = ("latitude", "longitude", "accuracy", "accuracy_estimated", "altitude")
    return {key: row.get(key) for key in keys}


@pytest.mark.parametrize("broken", list(_BROKEN.values()), ids=list(_BROKEN))
def test_incomplete_position_leaves_the_cached_geometry(
    coord: Any, broken: dict[str, Any]
) -> None:
    """FUSION-INV-19: half a position moves nothing, the rest of the report counts."""
    coord.update_device_cache("dev", _row((0, 0), 20.0, T0, altitude=12.0))
    before = _state(coord)
    coord.update_device_cache(
        "dev",
        {
            **broken,
            "accuracy": 35.0,
            "altitude": 99.0,
            "battery_level": 41,
            "last_seen": T0 + 60,
        },
    )
    after = _state(coord)
    assert _geometry(after) == _geometry(before)
    assert after["battery_level"] == 41
    assert after["last_seen"] == T0 + 60
    assert after["position_seen"] == T0  # the geometry keeps its own stamp
    assert coord.stat_counts["invalid_coords"] == 1


@pytest.mark.parametrize("broken", list(_BROKEN.values()), ids=list(_BROKEN))
def test_incomplete_position_is_not_published_on_a_cold_start(
    coord: Any, broken: dict[str, Any]
) -> None:
    """Without a cached row there is nothing to fall back to: no position at all."""
    coord.update_device_cache("dev", {**broken, "accuracy": 35.0, "last_seen": T0 + 60})
    row = _state(coord)
    assert row.get("latitude") is None
    assert row.get("longitude") is None
    coord.update_device_cache("dev", _row((0, 0), 20.0, T0 + 120))
    assert (_state(coord)["latitude"], _state(coord)["longitude"]) == _place(0, 0)


def test_coarse_report_after_an_incomplete_position_meets_the_gate(coord: Any) -> None:
    """FUSION-INV-19: the precise fix still judges the next report."""
    coord.update_device_cache("dev", _row((0, 0), 20.0, T0, is_own_report=True))
    coord.update_device_cache(
        "dev", {"latitude": _LAT, "accuracy": 400.0, "last_seen": T0 + 60}
    )
    coord.update_device_cache("dev", _row((0, 900), 400.0, T0 + 120))
    assert coord.stat_counts["accuracy_gate_rejects"] == 1
    assert (_state(coord)["latitude"], _state(coord)["longitude"]) == _place(0, 0)


@pytest.mark.parametrize("radius", [20.0, None], ids=["measured", "estimated"])
def test_update_without_a_position_keeps_the_radius_and_its_provenance(
    coord: Any, radius: float | None
) -> None:
    """FUSION-INV-19: the fallback radius of a place-only update describes nothing.

    The kept position keeps its own radius and the flag that says whether it was
    measured; the 200 m fallback used to replace both.
    """
    coord.update_device_cache("dev", _row((0, 0), radius, T0))
    before = _state(coord)
    assert before["accuracy_estimated"] is (radius is None)
    coord.update_device_cache("dev", {"semantic_name": "Hall", "last_seen": T0 + 60})
    after = _state(coord)
    assert after["last_seen"] == T0 + 60
    assert _geometry(after) == _geometry(before)


def test_complete_position_is_untouched(coord: Any) -> None:
    """Text coordinates and the edges of the range stay a valid position."""
    coord.update_device_cache(
        "dev",
        {"latitude": "90", "longitude": "-180", "accuracy": 5.0, "last_seen": T0},
    )
    assert (_state(coord)["latitude"], _state(coord)["longitude"]) == (90.0, -180.0)
    assert coord.stat_counts["invalid_coords"] == 0
