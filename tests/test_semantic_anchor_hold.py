# tests/test_semantic_anchor_hold.py
"""A trusted anchor that covers the reported place is held, not replaced."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from custom_components.googlefindmy.Auth.fcm_receiver_ha import FcmReceiverHA
from custom_components.googlefindmy.const import OPT_SEMANTIC_LOCATIONS
from custom_components.googlefindmy.coordinator import GoogleFindMyCoordinator
from tests.helpers.config_entries_stub import make_config_entry
from tests.test_cache_fusion_duplicate_paths import (
    _DEVICE,
    _coordinator,
    _locate,
    _poll,
    _report,
)
from tests.test_device_tracker_zone_snap import at, setup_zones

pytestmark = pytest.mark.usefixtures("automatic_polling_on")
M = 1 / 111_195.0  # one metre in degrees of latitude
BASE = 49.8663


def place(m: float, acc: float = 20.0) -> dict[str, float]:
    """A mapped place ``m`` metres north of the base point."""
    return {"latitude": BASE + m * M, "longitude": 10.839, "accuracy": acc}


PATHS = ["push", "poll", "locate"]


def setup(
    monkeypatch: pytest.MonkeyPatch, places: dict[str, dict[str, float]]
) -> tuple[Any, float]:
    """Return a coordinator with ``places`` in its options, and the time."""
    now = time.time()
    c, _ = _coordinator(monkeypatch, _report(now))
    c.config_entry = make_config_entry(
        entry_id="entry-id",
        options={OPT_SEMANTIC_LOCATIONS: places},
        data={},
        title="T",
    )
    return c, now


def named(name: str, seen: float) -> dict[str, Any]:
    """A report that carries a place name and no position."""
    return {
        "semantic_name": name,
        "status": "SEMANTIC",
        "last_seen": seen,
        "latitude": None,
        "longitude": None,
        "accuracy": None,
    }


async def feed(coordinator: Any, path: str, report: dict[str, Any]) -> dict[str, Any]:
    """Deliver ``report`` over one entry path and return the cached row."""
    if path == "push":
        coordinator.update_device_cache(_DEVICE, dict(report))
    else:
        coordinator.api.report = dict(report)
        await (_poll if path == "poll" else _locate)(coordinator)
    return dict(coordinator._device_location_data[_DEVICE])


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PATHS)
async def test_overlapping_places_hold_the_position(monkeypatch, path):
    c, now = setup(monkeypatch, {"Home": place(0), "Room": place(4.3)})
    rows = [
        await feed(c, path, named(n, now - 600 + 60 * i))
        for i, n in enumerate(["Home", "Room"] * 3)
    ]
    assert {r["latitude"] for r in rows} == {BASE}
    assert [r["semantic_name"] for r in rows] == ["Home", "Room"] * 3
    assert [round(b["last_seen"] - a["last_seen"]) for a, b in zip(rows, rows[1:])] == [
        60
    ] * 5
    assert (
        rows[-1]["status"] == "Stationary (at Anchor)"
        and rows[-1]["location_type"] == "trusted"
    )
    assert rows[-1]["accuracy"] == 20.0


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize(
    ("d", "a", "b", "held"),
    [
        (10, 20, 5, False),
        (10, 5, 20, True),
        (19.5, 20, 20, True),
        (20.5, 20, 20, False),
        (30, 50, 20, False),
        (30, 20, 50, True),
        (51, 50, 20, False),
        (200, 100, 100, False),
    ],
)
async def test_place_around_the_held_one_does_not_replace_it(
    monkeypatch, path, d, a, b, held
):
    c, now = setup(monkeypatch, {"A": place(0, a), "B": place(d, b)})
    await feed(c, path, named("A", now - 600))
    r = await feed(c, path, named("B", now - 300))
    assert r["latitude"] == pytest.approx(BASE if held else BASE + d * M, abs=1e-9)
    assert r["accuracy"] == (a if held else b)


@pytest.mark.asyncio
@pytest.mark.usefixtures("use_real_homeassistant_modules")
@pytest.mark.parametrize(
    ("zones", "places", "names", "moves", "end"),
    [
        # A room inside the home stays, with and without a zone of its own.
        ({"home": 32}, {"Home": (0, 20), "Room": (10, 5)}, "HR" * 6, 1, "Room"),
        ({"home": 32}, {"Home": (0, 20), "Room": (10, 5)}, "RH" * 6, 0, "Room"),
        (
            {"home": 32, "room": 5},
            {"Home": (0, 20), "Room": (10, 5)},
            "HR" * 6,
            1,
            "Room",
        ),
        ({"home": 32}, {"Home": (0, 20), "Room": (4.3, 20)}, "HR" * 6, 0, "Home"),
        # A garage outside the home zone gives way to the newer "Home".
        ({"home": 32}, {"Home": (0, 100), "Garage": (90, 20)}, "GHHH", 1, "Home"),
        ({"home": 32}, {"Home": (0, 100), "Garage": (90, 20)}, "HHG", 1, "Garage"),
        ({"home": 100}, {"Home": (0, 100), "Garage": (90, 20)}, "GHHH", 0, "Garage"),
        # "Home" does not touch the room's own zone, the room is in both.
        (
            {"home": 32, "room": 5},
            {"Home": (0, 9), "Room": (8, 3)},
            "RH" * 3,
            0,
            "Room",
        ),
        # The reported place is in no zone, the held one is.
        ({"home": 32}, {"Yard": (90, 50), "Shed": (45, 14)}, "SYYY", 1, "Yard"),
        # Outside every zone the reported circle alone decides.
        ({"home": 32}, {"Office": (900, 50), "Room": (910, 5)}, "RO" * 3, 0, "Room"),
    ],
)
async def test_smallest_place_stays_unless_the_zones_disagree(
    hass, monkeypatch, zones, places, names, moves, end
):
    east = {"home": 0, "room": 15}
    await setup_zones(hass, {k: (east[k], 0, float(r)) for k, r in zones.items()})

    def east_of_home(x: float, r: float) -> dict[str, float]:
        lat, lon = at(x, 0)
        return {"latitude": lat, "longitude": lon, "accuracy": float(r)}

    places = {k: east_of_home(*v) for k, v in places.items()}
    c, now = setup(monkeypatch, places)
    c.hass = hass
    full = {k[0]: k for k in places}
    rows = [
        await feed(c, "push", named(full[n], now - 3000 + 60 * i))
        for i, n in enumerate(names)
    ]
    points = [(r["latitude"], r["longitude"]) for r in rows]
    assert sum(a != b for a, b in zip(points, points[1:])) == moves
    assert points[-1] == (places[end]["latitude"], places[end]["longitude"])
    assert rows[-1]["semantic_name"] == full[names[-1]]


@pytest.mark.asyncio
@pytest.mark.usefixtures("use_real_homeassistant_modules")
@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize(
    ("zones", "house", "barn", "end"),
    [
        # Both places touch both zones, but each lies in its own.
        ({"house": (0, 15), "barn": (40, 15)}, 0, 40, "Barn"),
        ({"house": (0, 10), "barn": (49, 10)}, 0, 49, "Barn"),
        # The zone of the reported place holds the centre of the held one.
        ({"house": (0, 15), "barn": (12, 15)}, 0, 12, "House"),
        ({"house": (0, 15), "barn": (40, 60)}, 0, 40, "House"),
        # Both places only touch one and the same zone.
        ({"house": (0, 15)}, 30, 45, "House"),
    ],
)
async def test_places_with_a_zone_each_follow_the_report(
    hass, monkeypatch, path, zones, house, barn, end
):
    await setup_zones(hass, {k: (x, 0, float(r)) for k, (x, r) in zones.items()})
    places = {
        name: {**dict(zip(("latitude", "longitude"), at(x, 0))), "accuracy": 50.0}
        for name, x in (("House", house), ("Barn", barn))
    }
    c, now = setup(monkeypatch, places)
    c.hass = hass
    for i, name in enumerate(["House", "Barn", "Barn"]):
        row = await feed(c, path, named(name, now - 600 + 60 * i))
    assert (row["latitude"], row["longitude"]) == (
        places[end]["latitude"],
        places[end]["longitude"],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("changed", [place(30, 50), place(0, 150)])
async def test_changed_place_applies_with_the_next_report(monkeypatch, path, changed):
    """The options are read on every report; the reload may not have run."""
    c, now = setup(monkeypatch, {"Home": place(0, 50)})
    await feed(c, path, named("Home", now - 600))
    c.config_entry.options = {OPT_SEMANTIC_LOCATIONS: {"Home": changed}}
    r = await feed(c, path, named("Home", now - 300))
    assert (r["latitude"], r["accuracy"]) == (changed["latitude"], changed["accuracy"])


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [None, "", 5, ["x"]])
async def test_unusable_name_is_no_place(monkeypatch, name):
    c, _ = setup(monkeypatch, {"Home": place(0)})
    assert c.mapped_place(name) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PATHS)
async def test_reports_without_a_time_are_no_repeat(monkeypatch, path):
    c, _now = setup(monkeypatch, {"Home": place(0)})
    await feed(c, path, {**named("Home", 0), "last_seen": None})
    fix = {**_report(0), "latitude": BASE, "accuracy": 5.0, "last_seen": None}
    row = await feed(c, path, fix)
    assert row["latitude"] == BASE
    assert row["status"] == "Stationary (at Anchor)"


@pytest.mark.asyncio
async def test_hold_does_not_chain(monkeypatch):
    c, now = setup(monkeypatch, {"A": place(0), "B": place(15), "C": place(30)})
    for i in range(6):
        r = await feed(c, "push", named("AB"[i % 2], now - 600 + 60 * i))
    assert r["latitude"] == BASE
    r = await feed(c, "push", named("C", now - 200))
    assert r["latitude"] == pytest.approx(BASE + 30 * M, abs=1e-9)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entry", [None, SimpleNamespace(options={OPT_SEMANTIC_LOCATIONS: ["x"]}, data={})]
)
async def test_mapped_place_without_places(monkeypatch, entry):
    c, _ = setup(monkeypatch, {})
    c.config_entry = entry
    assert c.mapped_place("Home") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "order",
    [
        ("push", "poll", "push"),
        ("poll", "push", "poll"),
        ("push", "push"),
        ("poll", "poll"),
        ("locate", "locate"),
    ],
)
async def test_repeat_keeps_the_status(monkeypatch, order):
    c, now = setup(monkeypatch, {"Home": place(0)})
    rep = named("Home", now - 300)
    rows = [await feed(c, p, rep) for p in order]
    assert len({r["status"] for r in rows}) == 1 and {r["accuracy"] for r in rows} == {
        20.0
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PATHS)
async def test_place_is_mapped_once_per_report(monkeypatch, path):
    c, now = setup(monkeypatch, {"Home": place(0)})
    spy = MagicMock(side_effect=c._apply_semantic_mapping)
    monkeypatch.setattr(c, "_apply_semantic_mapping", spy)
    await feed(c, path, named("Home", now - 300))
    assert spy.call_count == 1


@pytest.mark.asyncio
async def test_measured_fix_still_snaps_and_leaves(monkeypatch):
    c, now = setup(monkeypatch, {"Home": place(0)})
    await feed(c, "push", named("Home", now - 600))
    r = await feed(
        c,
        "push",
        _report(now, latitude=BASE + 10 * M, accuracy=30.0, last_seen=now - 500),
    )
    assert r["latitude"] == BASE
    r = await feed(
        c,
        "push",
        _report(now, latitude=BASE + 900 * M, accuracy=30.0, last_seen=now - 100),
    )
    assert r["latitude"] == pytest.approx(BASE + 900 * M, abs=1e-9)


@pytest.mark.asyncio
@pytest.mark.parametrize("accuracy", [30.0, 5.0])
async def test_anchor_replaces_an_overlapping_measured_fix(monkeypatch, accuracy):
    """Only a held place stays, no measurement, not even one equal to a place."""
    c, now = setup(monkeypatch, {"Home": place(0), "Room": place(10, 5.0)})
    await feed(
        c,
        "push",
        {**_report(now, last_seen=now - 600), **place(10, accuracy)},
    )
    r = await feed(c, "push", named("Home", now - 500))
    assert r["latitude"] == BASE and r["location_type"] == "trusted"


@pytest.mark.parametrize("name", ["Home", "Nest Hub"])
def test_push_filter_leaves_a_mapped_place_alone(name):
    """The filter would drop the name, or move the report to the home zone."""
    speaker_filter = MagicMock()
    speaker_filter.should_filter_detection.return_value = (True, None)
    c = GoogleFindMyCoordinator.__new__(GoogleFindMyCoordinator)
    c.config_entry = make_config_entry(
        entry_id="e",
        options={OPT_SEMANTIC_LOCATIONS: {name: place(0)}},
        data={},
        title="T",
        runtime_data=SimpleNamespace(google_home_filter=speaker_filter),
    )
    c.count_accuracy_class = lambda *a: False
    c.claim_report_for_tally = lambda *a: False
    out = FcmReceiverHA._prepare_coordinator_payload(
        object.__new__(FcmReceiverHA), c, ("e", _DEVICE), named(name, 1.0)
    )
    assert out is not None and out["semantic_name"] == name
