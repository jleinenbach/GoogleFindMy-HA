# tests/test_ha_ble_location.py
"""Trackers heard by Home Assistant's own Bluetooth are shown at home (HA_BLE)."""

from __future__ import annotations

import sys
import time
from datetime import UTC, datetime, timedelta
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.zone import in_zone
from homeassistant.core import HomeAssistant

from custom_components.googlefindmy import ha_ble, location_recorder
from custom_components.googlefindmy.const import DATA_HA_BLE_SIGHTINGS, DOMAIN
from custom_components.googlefindmy.coordinator.helpers.cache import merge_cache_row
from custom_components.googlefindmy.coordinator.helpers.geo import (
    recorded_accuracy_pair,
    recorded_position,
)
from custom_components.googlefindmy.coordinator.helpers.subentry import (
    parse_last_seen_timestamp,
)
from custom_components.googlefindmy.coordinator.main import _as_ha_attributes
from custom_components.googlefindmy.eid_resolver import EIDMatch
from custom_components.googlefindmy.location_row_markers import (
    POSITION_REUSED_KEY,
    REPORTED_FIX_KEY,
)
from custom_components.googlefindmy.map_view import _fallback_recorded_accuracy_pair
from tests.test_cache_outlier_hold import _coordinator
from tests.test_device_tracker_zone_snap import (
    DEVICE,
    _entity,
    _publish,
    _row,
    at,
    setup_zones,
    shown,
)

HOME = {"home": (0.0, 0.0, 32.0), "room": (2.0, 0.0, 5.0)}


@pytest.fixture
def radio(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Fake bluetooth API: the last advertisement of every address."""
    state = SimpleNamespace(last={})
    module = ModuleType("homeassistant.components.bluetooth")

    def last(hass: Any, address: str, connectable: bool) -> Any:
        assert connectable is False
        return state.last.get(address)

    module.async_last_service_info = last  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, module.__name__, module)

    def hear(address: str, age: float = 0.0, source: str = "S1") -> Any:
        info = SimpleNamespace(
            address=address, time=time.monotonic() - age, source=source
        )
        state.last[address] = info
        return info

    state.hear = hear
    return state


def point(row: dict[str, Any]) -> tuple[float, float]:
    return row["latitude"], row["longitude"]


def match(**extra: Any) -> EIDMatch:
    return EIDMatch("reg", "entry", DEVICE, 0, False, **extra)


async def setup(hass: HomeAssistant, **kw: Any) -> tuple[Any, ha_ble.HaBleSightings]:
    await setup_zones(hass, HOME)
    sightings = ha_ble.HaBleSightings(hass)
    hass.data.setdefault(DOMAIN, {})[DATA_HA_BLE_SIGHTINGS] = sightings
    return _entity(hass, **kw), sightings


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.usefixtures("use_real_homeassistant_modules"),
]


async def test_heard_tracker_is_home(hass: HomeAssistant, radio: Any) -> None:
    entity, sightings = await setup(hass)
    sightings.async_note([match()], radio.hear("A1:B2"))
    row = _row(900, 0, 10.0, time.time() - 7200)
    state = await _publish(entity, hass, row)
    assert shown(state) == at(0, 0)
    assert state.state == "home"
    assert state.attributes["status"] == "HA_BLE"
    assert entity._attr_in_zones == ["zone.home"]
    assert entity._attr_source_type == "bluetooth_le"
    assert entity._attr_location_accuracy == 32.0
    # Reading the state back yields Google's measurement with Google's time.
    assert recorded_position(state.attributes) == at(900, 0)
    assert "A1:B2" not in str(state.attributes)
    # No running time stamp: it would write a row every 15 minutes.
    assert "ha_ble_last_seen" not in state.attributes


async def test_no_google_row_is_available_and_not_read_back(
    hass: HomeAssistant, radio: Any
) -> None:
    entity, sightings = await setup(hass)
    entity.coordinator.row = None
    assert entity.available is False
    sightings.async_note([match()], radio.hear("A1:B2"))
    entity._handle_coordinator_update()
    state = hass.states.get(entity.entity_id)
    assert shown(state) == at(0, 0)
    # What Core adds from ``_attr_*`` when it writes the state.
    recorded = {**state.attributes, "gps_accuracy": entity._attr_location_accuracy}

    again = _entity(hass)
    again.coordinator.row = None
    again.async_get_last_state = AsyncMock(
        return_value=SimpleNamespace(attributes=recorded)
    )
    hass.data[DOMAIN].clear()
    await again.async_added_to_hass()
    assert again.coordinator.row is None
    assert again.available is False


@pytest.mark.parametrize(
    "read", [recorded_accuracy_pair, _fallback_recorded_accuracy_pair]
)
async def test_published_radius_is_no_measured_accuracy(read: Any) -> None:
    assert read({"measured_latitude": None, "gps_accuracy": 32})[0] is None
    assert read({"measured_latitude": 1.0, "accuracy_m": 9.0})[0] == 9.0
    assert read({"gps_accuracy": 32})[0] == 32


async def test_recorder_keeps_the_google_accuracy(
    hass: HomeAssistant, radio: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    entity, sightings = await setup(hass)
    sightings.async_note([match()], radio.hear("A1:B2"))
    state = await _publish(entity, hass, _row(900, 0, 500.0, time.time()))
    recorded = SimpleNamespace(
        state="home",
        attributes={**state.attributes, "gps_accuracy": 32.0},
        last_changed=datetime(2030, 1, 1, tzinfo=UTC),
    )
    instance = AsyncMock()
    instance.async_add_executor_job.return_value = {entity.entity_id: [recorded]}
    monkeypatch.setattr(location_recorder, "get_instance", lambda hass: instance)
    (listed,) = await location_recorder.LocationRecorder(
        MagicMock()
    ).get_location_history(entity.entity_id)
    assert (listed["latitude"], listed["longitude"]) == at(900, 0)
    assert listed["accuracy"] == 500.0


async def test_without_a_home_zone_google_stays(
    hass: HomeAssistant, radio: Any
) -> None:
    entity, sightings = await setup(hass)
    hass.states.async_remove("zone.home")
    sightings.async_note([match()], radio.hear("A1:B2"))
    state = await _publish(entity, hass, _row(900, 0, 10.0, time.time()))
    assert shown(state) == at(900, 0)


async def test_static_eid_is_ignored(hass: HomeAssistant, radio: Any) -> None:
    entity, sightings = await setup(hass)
    sightings.async_note([match(static_eid=True)], radio.hear("A1:B2"))
    state = await _publish(entity, hass, _row(900, 0, 10.0, time.time()))
    assert shown(state) == at(900, 0)
    assert sightings.async_current(DEVICE) is None


async def test_new_address_and_late_replay(hass: HomeAssistant, radio: Any) -> None:
    _entity_, sightings = await setup(hass)
    sightings.async_note([match()], radio.hear("A1:B2", age=300))
    sightings.async_note([match()], radio.hear("B", age=100))
    # History replay in dict order: the older address arrives last.
    sightings.async_note([match()], radio.last.pop("A1:B2"))
    radio.hear("B", age=10)
    current = sightings.async_current(DEVICE)
    assert current is not None and time.time() - current.wall < 11


async def test_sparse_signal_is_held_then_ends(
    freezer: FrozenDateTimeFactory, hass: HomeAssistant, radio: Any
) -> None:
    """HA forgets an address after its learned interval, here at once."""
    entity, sightings = await setup(hass)
    sightings.async_note([match()], radio.hear("A1:B2"))
    row = _row(900, 0, 10.0, time.time())
    radio.last.clear()
    freezer.tick(900)
    state = await _publish(entity, hass, row)
    assert state.attributes["location_status"] == "current"
    freezer.tick(1)
    state = await _publish(entity, hass, row)
    assert state.attributes["location_status"] == "last_known"
    heard = parse_last_seen_timestamp(state.attributes["ha_ble_last_seen"])
    assert heard == pytest.approx(row["last_seen"], abs=1)


async def test_silence_does_not_bring_an_earlier_detection_back(
    freezer: FrozenDateTimeFactory, hass: HomeAssistant, radio: Any
) -> None:
    """Google saw the tracker 900 m away, then it was heard at home, then silence."""
    entity, sightings = await setup(hass)
    row = _row(900, 0, 10.0, time.time())
    freezer.tick(1800)
    sightings.async_note([match()], radio.hear("A1:B2"))
    radio.last.clear()
    limit = entity._get_stale_threshold()
    written = set()
    for step in (901, 900, limit - 1801):
        freezer.tick(step)
        state = await _publish(entity, hass, row)
        assert (state.state, shown(state)) == ("home", at(0, 0))
        written.add(state.last_updated)
    assert len(written) == 1
    # Now the sighting is stale as well, and so is the older measurement.
    freezer.tick(1)
    state = await _publish(entity, hass, row)
    assert state.state == "unknown"
    assert entity._attr_in_zones is None
    assert entity._attr_source_type == "gps"
    assert "ha_ble_last_seen" not in state.attributes


@pytest.mark.parametrize("last_location", [False, True])
async def test_only_a_heard_tracker_outranks_the_phone_of_a_person(
    freezer: FrozenDateTimeFactory, hass: HomeAssistant, radio: Any, last_location: bool
) -> None:
    """Home Assistant puts a tracker that is no GPS source before every phone."""
    from homeassistant.components.person import Person

    entity, sightings = await setup(hass, last_location=last_location)
    row = _row(900, 0, 10.0, time.time() - 60)
    sightings.async_note([match()], radio.hear("A1:B2"))
    radio.last.clear()
    seen = []
    for step in (0, 901):
        freezer.tick(step)
        assert (await _publish(entity, hass, row)).state == "home"
        source = str(entity._attr_source_type)
        hass.states.async_set(
            "device_tracker.key", "home", {"source_type": source}, force_update=True
        )
        freezer.tick(5)
        hass.states.async_set(
            "device_tracker.phone", "not_home", {"source_type": "gps"}, True
        )
        person = Person.from_yaml(
            {
                "id": "p",
                "name": "P",
                "device_trackers": ["device_tracker.key", "device_tracker.phone"],
            }
        )
        person.hass = hass
        person.async_write_ha_state = lambda: None  # type: ignore[method-assign]
        person._update_state()
        seen.append(person.state)
    assert seen == ["home", "not_home"]


async def test_short_stale_threshold_leaves_the_hold_alone(
    freezer: FrozenDateTimeFactory, hass: HomeAssistant, radio: Any
) -> None:
    entity, sightings = await setup(hass)
    entity._get_stale_threshold = lambda: 300
    sightings.async_note([match()], radio.hear("A1:B2"))
    row = _row(900, 0, 10.0, time.time() - 60)
    radio.last.clear()
    freezer.tick(900)
    assert (await _publish(entity, hass, row)).state == "home"
    freezer.tick(1)
    assert (await _publish(entity, hass, row)).attributes.get("status") != "HA_BLE"


async def test_later_detection_ends_the_silence(
    freezer: FrozenDateTimeFactory, hass: HomeAssistant, radio: Any
) -> None:
    entity, sightings = await setup(hass)
    sightings.async_note([match()], radio.hear("A1:B2"))
    radio.last.clear()
    freezer.tick(1200)
    state = await _publish(entity, hass, _row(900, 0, 10.0, time.time() - 1))
    assert (state.state, shown(state)) == ("not_home", at(900, 0))


@pytest.mark.parametrize(
    ("reported", "accuracy", "state_is"),
    [(0, 80.0, "home"), (110, 30.0, "not_home"), (100, None, "home")],
)
async def test_the_report_counts_not_the_place_it_was_moved_to(
    freezer: FrozenDateTimeFactory,
    hass: HomeAssistant,
    radio: Any,
    reported: float,
    accuracy: float | None,
    state_is: str,
) -> None:
    """A trusted anchor keeps its place 90 m away; the report decides."""
    entity, sightings = await setup(hass)
    cache = _coordinator(hass)
    before = _row(90, 0, 20.0, time.time() - 60, location_type="trusted")
    cache.update_device_cache(DEVICE, before)
    sightings.async_note([match()], radio.hear("A1:B2"))
    freezer.tick(60)
    report = _row(reported, 0, accuracy, time.time())  # type: ignore[arg-type]
    cache.update_device_cache(DEVICE, report)
    row = dict(cache._device_location_data[DEVICE])
    assert row[REPORTED_FIX_KEY][1:3] == at(reported, 0) != point(row)
    # The premise: the cached circle does not reach the home zone.
    assert not in_zone(hass.states.get("zone.home"), *point(row), row["accuracy"])
    assert (await _publish(entity, hass, row)).state == state_is
    assert "reported_fix" not in _as_ha_attributes(row)


async def test_reported_circle_counts_only_for_its_own_measurement(
    hass: HomeAssistant, radio: Any
) -> None:
    entity, sightings = await setup(hass)
    sightings.async_note([match()], radio.hear("A1:B2", age=60))
    now = time.time()
    for stamp, state_is in ((now, "home"), (now - 30, "not_home")):
        circle = (stamp, *at(0, 0), 20.0)
        row = _row(900, 0, 10.0, now, reported_fix=circle)
        assert (await _publish(entity, hass, row)).state == state_is


async def test_later_name_without_position_puts_nobody_elsewhere(
    hass: HomeAssistant, radio: Any
) -> None:
    entity, sightings = await setup(hass)
    sightings.async_note([match()], radio.hear("A1:B2", age=60))
    row = _row(0, 0, 10.0, time.time() - 1, semantic_name="Gym")
    row.update(latitude=None, longitude=None)
    assert (await _publish(entity, hass, row)).state == "home"


async def test_a_kept_row_keeps_its_reported_circle() -> None:
    """A report the merge turns down must not lend the row its circle."""
    now = time.time()
    held = _row(0, 0, 20.0, now - 60, reported_fix=(now - 60, *at(0, 0), 20.0))
    refused = _row(5, 0, 80.0, now - 90, reported_fix=(now - 90, *at(5, 0), 80.0))
    merged = merge_cache_row(held, refused)
    assert merged["latitude"] == held["latitude"]
    assert merged[REPORTED_FIX_KEY] == held[REPORTED_FIX_KEY]


async def test_a_copied_position_is_no_report(hass: HomeAssistant) -> None:
    """A place name without a position leaves the last reported circle alone."""
    cache = _coordinator(hass)
    now = time.time()
    cache.update_device_cache(DEVICE, _row(0, 0, 20.0, now - 60))
    first = cache._device_location_data[DEVICE][REPORTED_FIX_KEY]
    assert first == (int(now - 60), *at(0, 0), 20.0)
    copied = _row(0, 0, 20.0, now, semantic_name="Gym")
    copied[POSITION_REUSED_KEY] = True
    cache.update_device_cache(DEVICE, copied)
    assert cache._device_location_data[DEVICE][REPORTED_FIX_KEY] == first


@pytest.mark.parametrize(("after", "fresh"), [(4096, True), (4097 + 900, False)])
async def test_address_alone_proves_no_presence(
    freezer: FrozenDateTimeFactory,
    hass: HomeAssistant,
    radio: Any,
    after: int,
    fresh: bool,
) -> None:
    """A replayed signal keeps its address, but its EID stops resolving."""
    _entity_, sightings = await setup(hass)
    sightings.async_note([match()], radio.hear("A1:B2"))
    for _ in range(after // 60):
        freezer.tick(60)
        radio.hear("A1:B2")
        sightings.async_current(DEVICE)
    freezer.tick(after % 60)
    radio.hear("A1:B2")
    current = sightings.async_current(DEVICE)
    assert current is not None and current.is_fresh() is fresh
    if fresh:
        assert current.mono == radio.last["A1:B2"].time


async def test_clock_change_neither_ends_nor_revives(
    freezer: FrozenDateTimeFactory,
    hass: HomeAssistant,
    radio: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entity, sightings = await setup(hass)
    sightings.async_note([match()], radio.hear("A1:B2"))
    row = _row(900, 0, 10.0, time.time())
    frozen, shift = time.time, 7200.0
    monkeypatch.setattr(time, "time", lambda: frozen() + shift)
    radio.last.clear()
    freezer.tick(600)
    await _publish(entity, hass, row)
    assert entity._attr_source_type == "bluetooth_le"
    # A later signal counts although the clock was set back in between.
    shift = -7200.0
    sightings.async_note([match()], radio.hear("B"))
    freezer.tick(600)
    await _publish(entity, hass, row)
    assert entity._attr_source_type == "bluetooth_le"
    radio.last.clear()
    freezer.tick(301)
    state = await _publish(entity, hass, row)
    assert state.attributes["location_status"] == "last_known"


async def test_start_is_published_at_once_and_only_once(
    freezer: FrozenDateTimeFactory, hass: HomeAssistant, radio: Any
) -> None:
    from homeassistant.helpers.dispatcher import async_dispatcher_connect

    _entity_, sightings = await setup(hass)
    calls: list[int] = []
    async_dispatcher_connect(
        hass, ha_ble.ha_ble_signal(DEVICE), lambda: calls.append(1)
    )
    sightings.async_note([match()], radio.hear("A1:B2"))
    sightings.async_note([match()], radio.hear("B"))
    await hass.async_block_till_done()
    assert len(calls) == 1
    freezer.tick(901)
    radio.last.clear()
    sightings.async_note([match()], radio.hear("B"))
    await hass.async_block_till_done()
    assert len(calls) == 2


@pytest.mark.parametrize(("accuracy", "between"), [(50.0, "home"), (10.0, "not_home")])
async def test_later_detection_wins(
    freezer: FrozenDateTimeFactory,
    hass: HomeAssistant,
    radio: Any,
    accuracy: float,
    between: str,
) -> None:
    """A later report 60 m away counts only if its circle misses the home zone."""
    entity, sightings = await setup(hass)
    states = []
    for _ in range(3):
        sightings.async_note([match()], radio.hear("A1:B2"))
        states.append(await _publish(entity, hass, _row(0, 0, 10.0, time.time())))
        freezer.tick(150)
        states.append(await _publish(entity, hass, _row(60, 0, accuracy, time.time())))
        freezer.tick(150)
    assert [state.state for state in states] == ["home", between] * 3
    shown_as = "HA_BLE" if between == "home" else None
    assert [s.attributes.get("status") for s in states[1::2]] == [shown_as] * 3


async def test_corrected_clock_does_not_make_an_earlier_detection_later(
    freezer: FrozenDateTimeFactory,
    hass: HomeAssistant,
    radio: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The clock ran 2 h slow at the signal; Google saw the tracker 60 s before."""
    entity, sightings = await setup(hass)
    sightings.async_note([match()], radio.hear("A1:B2"))
    radio.last.clear()
    detected, frozen = time.time() + 7200 - 60, time.time
    monkeypatch.setattr(time, "time", lambda: frozen() + 7200)
    freezer.tick(60)
    state = await _publish(entity, hass, _row(900, 0, 10.0, detected))
    assert state.state == "home"


async def test_late_arrival_of_an_earlier_detection_changes_nothing(
    freezer: FrozenDateTimeFactory, hass: HomeAssistant, radio: Any
) -> None:
    entity, sightings = await setup(hass)
    detected = time.time()
    freezer.tick(60)
    sightings.async_note([match()], radio.hear("A1:B2"))
    freezer.tick(600)
    state = await _publish(entity, hass, _row(900, 0, 10.0, detected))
    assert state.state == "home"


@pytest.mark.parametrize(
    ("option"), ["ha_ble_location_enabled", "local_eid_resolution_enabled"]
)
async def test_option_off(hass: HomeAssistant, radio: Any, option: str) -> None:
    entity, sightings = await setup(hass)
    entity.coordinator.config_entry.options[option] = False
    entity.coordinator.row = None
    entity.async_get_last_extra_data = AsyncMock(
        return_value=SimpleNamespace(
            as_dict=lambda: {"ha_ble_wall": time.time() - 60, "ha_ble_area": "Hall"}
        )
    )
    await entity.async_added_to_hass()
    sightings.async_note([match()], radio.hear("A1:B2"))
    assert entity.available is False
    state = await _publish(entity, hass, _row(900, 0, 10.0, time.time()))
    assert shown(state) == at(900, 0)
    assert state.attributes.get("status") != "HA_BLE"
    assert entity._attr_source_type == "gps"
    assert entity._attr_in_zones is None
    # An old sighting must not come back when the option is switched on again.
    assert entity.extra_restore_state_data is None


async def test_first_signal_writes_the_state_until_the_entity_is_removed(
    hass: HomeAssistant, radio: Any
) -> None:
    entity, sightings = await setup(hass)
    removers: list[Any] = []
    entity.async_on_remove = removers.append
    await entity.async_added_to_hass()
    row = _row(900, 0, 10.0, time.time() - 600)
    assert (await _publish(entity, hass, row)).state == "not_home"
    sightings.async_note([match()], radio.hear("A1:B2"))
    await hass.async_block_till_done()
    assert hass.states.get(entity.entity_id).state == "home"
    for remove in removers:
        remove()
    assert not hass.data["dispatcher"].get(ha_ble.ha_ble_signal(DEVICE))


async def test_last_location_keeps_the_newest_evidence(
    freezer: FrozenDateTimeFactory, hass: HomeAssistant, radio: Any
) -> None:
    entity, sightings = await setup(hass, last_location=True)
    sightings.async_note([match()], radio.hear("A1:B2"))
    heard = time.time()
    old = _row(900, 0, 10.0, heard - 7200)
    assert "ha_ble_last_seen" not in (await _publish(entity, hass, old)).attributes
    radio.last.clear()
    freezer.tick(7200)
    state = await _publish(entity, hass, old)
    assert shown(state) == at(0, 0)
    assert state.attributes["location_status"] == "last_known"
    assert parse_last_seen_timestamp(
        state.attributes["ha_ble_last_seen"]
    ) == pytest.approx(heard, abs=1)
    # A mere place name renews ``last_seen``, not the measurement behind it.
    named = _row(900, 0, 10.0, heard + 60, position_seen=heard - 7200)
    assert shown(await _publish(entity, hass, named)) == at(0, 0)
    newer = _row(900, 0, 10.0, heard + 60)
    assert shown(await _publish(entity, hass, newer)) == at(900, 0)


async def test_last_location_outlasts_a_name_without_position(
    freezer: FrozenDateTimeFactory, hass: HomeAssistant, radio: Any
) -> None:
    entity, sightings = await setup(hass, last_location=True)
    sightings.async_note([match()], radio.hear("A1:B2"))
    radio.last.clear()
    freezer.tick(7200)
    named = _row(0, 0, 0.0, time.time(), semantic_name="Gym")
    named.update(latitude=None, longitude=None, accuracy=None)
    assert shown(await _publish(entity, hass, named)) == at(0, 0)


@pytest.mark.parametrize("last_location", [False, True])
@pytest.mark.parametrize(("google_after", "home"), [(-60, True), (60, False)])
async def test_restart_restores_the_sighting(
    freezer: FrozenDateTimeFactory,
    hass: HomeAssistant,
    radio: Any,
    google_after: float,
    home: bool,
    last_location: bool,
) -> None:
    entity, sightings = await setup(hass, last_location=last_location)
    assert entity.extra_restore_state_data is None
    sightings.async_note([match()], radio.hear("A1:B2"))
    heard = time.time()
    state = await _publish(entity, hass, _row(900, 0, 10.0, heard - 3600))
    freezer.tick(120)
    again = _entity(hass, last_location=last_location)
    again.coordinator.row = None
    hass.data[DOMAIN].clear()
    again.async_get_last_state = AsyncMock(return_value=state)
    again.async_get_last_extra_data = AsyncMock(
        return_value=entity.extra_restore_state_data
    )
    await again.async_added_to_hass()
    row = again.coordinator.row
    assert (row["latitude"], row["longitude"]) == at(900, 0)
    assert row["last_seen"] == pytest.approx(heard - 3600, abs=1)
    after = await _publish(again, hass, _row(900, 0, 10.0, heard + google_after))
    assert shown(after) == (at(0, 0) if home else at(900, 0))


@pytest.mark.parametrize("stored", [None, {}, {"ha_ble_wall": "x"}])
async def test_unusable_stored_sighting_is_ignored(
    hass: HomeAssistant, radio: Any, stored: Any
) -> None:
    entity, _sightings = await setup(hass)
    entity.async_get_last_extra_data = AsyncMock(
        return_value=stored and SimpleNamespace(as_dict=lambda: stored)
    )
    await entity.async_added_to_hass()
    assert entity._ha_ble_last is None


async def test_restored_sighting_is_never_ahead_of_the_clock(
    freezer: FrozenDateTimeFactory, hass: HomeAssistant, radio: Any
) -> None:
    """The clock ran 1 h fast at the last signal and was right after the restart."""
    entity, sightings = await setup(hass)
    entity.async_get_last_extra_data = AsyncMock(
        return_value=SimpleNamespace(
            as_dict=lambda: {"ha_ble_wall": time.time() + 3600}
        )
    )
    await entity.async_added_to_hass()
    freezer.tick(60)
    state = await _publish(entity, hass, _row(900, 0, 10.0, time.time() - 1))
    assert state.state == "not_home"
    # A signal received now counts, although the stored time is later.
    sightings.async_note([match()], radio.hear("A1:B2"))
    state = await _publish(entity, hass, _row(900, 0, 10.0, time.time() - 1))
    assert state.state == "home"
    assert entity._attr_source_type == "bluetooth_le"


async def test_restored_sighting_survives_a_clock_set_after_the_start(
    freezer: FrozenDateTimeFactory,
    hass: HomeAssistant,
    radio: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The clock runs 30 min slow while HA starts and is set afterwards."""
    entity, _sightings = await setup(hass)
    now = time.time()
    entity.async_get_last_extra_data = AsyncMock(
        return_value=SimpleNamespace(as_dict=lambda: {"ha_ble_wall": now - 120})
    )
    with monkeypatch.context() as slow:
        slow.setattr(time, "time", lambda: now - 1800)
        await entity.async_added_to_hass()
    # Google detected the tracker elsewhere before the last signal.
    state = await _publish(entity, hass, _row(900, 0, 10.0, now - 900))
    assert state.state == "home"
    assert entity.extra_restore_state_data.as_dict()["ha_ble_wall"] == now - 120


async def test_replayed_older_signal_does_not_displace_the_restored_one(
    hass: HomeAssistant, radio: Any
) -> None:
    entity, sightings = await setup(hass, last_location=True)
    now = time.time()
    entity.async_get_last_extra_data = AsyncMock(
        return_value=SimpleNamespace(
            as_dict=lambda: {"ha_ble_wall": now - 1800, "ha_ble_area": "Hall"}
        )
    )
    await entity.async_added_to_hass()
    sightings.async_note([match()], radio.hear("A1:B2", age=7200))
    row = _row(900, 0, 10.0, now - 3600)
    state = await _publish(entity, hass, row)
    assert shown(state) == at(0, 0)
    assert parse_last_seen_timestamp(
        state.attributes["ha_ble_last_seen"]
    ) == pytest.approx(now - 1800, abs=1)
    # A newer one does, and so does any signal received just now.
    sightings.async_note([match()], radio.hear("A1:B2", age=1000))
    state = await _publish(entity, hass, row)
    assert parse_last_seen_timestamp(
        state.attributes["ha_ble_last_seen"]
    ) == pytest.approx(now - 1000, abs=1)
    sightings.async_note([match()], radio.hear("A1:B2"))
    state = await _publish(entity, hass, row)
    assert "ha_ble_last_seen" not in state.attributes


async def test_zone_snap_starts_afresh_after_ha_ble(
    hass: HomeAssistant, radio: Any
) -> None:
    entity, sightings = await setup(hass)
    now = time.time()
    await _publish(entity, hass, _row(10, 0, 10.0, now - 60))
    assert entity._zone_snap_last is not None
    sightings.async_note([match()], radio.hear("A1:B2"))
    await _publish(entity, hass, _row(10, 0, 10.0, now - 60))
    assert entity._zone_snap_last is None


HALL, KITCHEN, YARD = ("Hall", "S1"), ("Kitchen", "S2"), ("Yard", "S3")


def packet(rssi: int) -> SimpleNamespace:
    return SimpleNamespace(rssi=rssi)


class Air:
    """Feed a ``RoomVote`` one new packet per receiver every ten seconds."""

    def __init__(self) -> None:
        self.vote, self.now = ha_ble.RoomVote(), 1000.0
        self.floors: dict[str, str] = {}
        # The first packet of a receiver does not count.
        keys = (HALL, KITCHEN, YARD, ("Hall", "S9"))
        self.vote.update(self.now, [(*key, packet(-1)) for key in keys], {})

    def run(self, seconds: int, *rows: dict[tuple[str, str], int]) -> str | None:
        """Repeat ``rows`` in turn for ``seconds``."""
        for step in range(seconds // 10):
            self.now += 10
            row = rows[step % len(rows)]
            heard = [(*k, packet(v)) for k, v in row.items()]
            self.vote.update(self.now, heard, self.floors)
        return self.vote.room

    def in_hall(self) -> None:
        """Choose the hall, then hear nothing until every value has expired."""
        assert self.run(310, {HALL: -70}) == "Hall"
        assert self.run(310, {}) == "Hall"


@pytest.mark.parametrize(
    ("lead", "switches_after"),
    [(14, 60), (13, 420), (7, 420), (6, 1800), (4, 1800), (3, None)],
)
@pytest.mark.parametrize(
    "floors", [{}, {"Hall": "ground", "Kitchen": "upper"}], ids=["no floors", "floors"]
)
async def test_a_clear_lead_must_last(
    lead: int, switches_after: int | None, floors: dict[str, str]
) -> None:
    """Floors with one room each change nothing."""
    air = Air()
    air.floors = floors
    air.in_hall()
    row = {HALL: -80, KITCHEN: -80 + lead}
    # The third value makes the median, the lead starts there.
    assert air.run(30, row) == "Hall"
    assert air.run((switches_after or 7200) - 10, row) == "Hall"
    assert air.run(10, row) == ("Kitchen" if switches_after else "Hall")


async def test_an_interrupted_lead_starts_afresh() -> None:
    air = Air()
    air.in_hall()
    row = {HALL: -80, KITCHEN: -76}
    air.run(1200, row)
    # The values of the last five minutes still count, then the lead is lost.
    air.run(310, {})
    assert air.run(1820, row) == "Hall"
    assert air.run(10, row) == "Kitchen"


async def test_two_rooms_in_turn_do_not_block_a_move() -> None:
    """The strongest room alternates, but both lead the room that was left."""
    air = Air()
    air.in_hall()
    left = [{KITCHEN: -65, YARD: rssi} for rssi in (-60, -80)]
    assert air.run(120, *left) in ("Kitchen", "Yard")


async def test_a_move_to_a_rarely_heard_room() -> None:
    """Too few packets for a median do not keep a tracker in a silent room."""
    air = Air()
    air.in_hall()
    assert air.run(600, {YARD: -80}, *[{}] * 11) == "Yard"


async def test_a_nearer_room_heard_in_gaps_is_not_silent() -> None:
    """A single strong value in the shown room outweighs a steady weak room."""
    air = Air()
    assert air.run(310, {HALL: -60}) == "Hall"
    gaps = [{HALL: -60, KITCHEN: -95}, *[{KITCHEN: -95}] * 19]
    assert air.run(3600, *gaps) == "Hall"


async def test_a_lead_does_not_run_on_out_of_range() -> None:
    air = Air()
    air.in_hall()
    air.run(60, {KITCHEN: -70})
    air.now += 7200
    assert air.run(50, {KITCHEN: -70}) == "Hall"
    assert air.run(60, {KITCHEN: -70}) == "Kitchen"


async def test_a_single_outlier_does_not_move_a_tracker() -> None:
    air = Air()
    rows = [{HALL: -70, KITCHEN: -75}] * 4 + [{HALL: -95, KITCHEN: -40}]
    assert air.run(310, *rows) == "Hall"
    assert air.run(3600, *rows) == "Hall"


async def test_first_choice_waits_for_a_full_window() -> None:
    air = Air()
    row = {HALL: -70, KITCHEN: -80}
    assert air.run(300, row) is None
    assert air.run(10, row) == "Hall"


async def test_first_choice_of_a_rarely_heard_tracker() -> None:
    """Two values are too few for a median, but better than no room."""
    air = Air()
    air.run(10, {HALL: -70})
    air.run(280, {})
    assert air.run(10, {HALL: -70}) is None
    assert air.run(10, {}) == "Hall"


async def test_first_choice_prefers_a_median_to_a_loud_single_value() -> None:
    air = Air()
    air.run(280, {HALL: -80})
    assert air.run(30, {HALL: -80, KITCHEN: -30}, {HALL: -80}, {HALL: -80}) == "Hall"


@pytest.mark.parametrize("far_first", [False, True])
async def test_the_best_receiver_speaks_for_its_room(far_first: bool) -> None:
    near, far = (("Hall", "S9"), HALL) if far_first else (HALL, ("Hall", "S9"))
    assert Air().run(320, {near: -60, far: -90, KITCHEN: -70}) == "Hall"


FLOORS = {"Hall": "ground", "Kitchen": "ground", "Yard": "upper", "Attic": "upper"}


@pytest.mark.parametrize(
    ("row", "floors", "room"),
    [
        # Upstairs hears best, but only one receiver there hears it at all.
        pytest.param((-77, -81, -76), FLOORS, "Hall", id="floor wins"),
        pytest.param((-77, -81, -76), {}, "Yard", id="no floors"),
        # Means of -78 and -86, then of -78 and -85.5.
        pytest.param((-76, -80, -75, -97), FLOORS, "Hall", id="lead of 8"),
        pytest.param((-76, -80, -75, -96), FLOORS, "Yard", id="lead below 8"),
        # Silence counts as -105: means of -85.5 and -93.5, then of -86.5 and -94.
        pytest.param((-83, -88, -82), FLOORS, "Hall", id="silent, lead of 8"),
        pytest.param((-84, -89, -83), FLOORS, "Yard", id="silent, lead below 8"),
        # Next to the one receiver that hears it: 6 dB is not, 7 dB is.
        pytest.param((-70, -71, -64), FLOORS, "Hall", id="6 dB stronger"),
        pytest.param((-71, -71, -64), FLOORS, "Yard", id="7 dB stronger"),
        # A floor with one receiver cannot offer a second one.
        pytest.param(
            (-77, -78, -76),
            {"Hall": "ground", "Kitchen": "ground", "Yard": "upper"},
            "Yard",
            id="only receiver of its floor",
        ),
        pytest.param(
            (-77, -81, -76),
            {"Hall": "ground", "Kitchen": "ground", "Attic": "upper"},
            "Yard",
            id="room without a floor",
        ),
    ],
)
async def test_a_clearly_leading_floor_rules_the_others_out(
    row: tuple[int, ...], floors: dict[str, str], room: str
) -> None:
    air = Air()
    air.floors = floors
    attic = ("Attic", "S4")
    air.vote.update(air.now, [(*attic, packet(-1))], floors)
    keys = (HALL, KITCHEN, YARD, attic)
    assert air.run(310, dict(zip(keys, row, strict=False))) == room


async def test_a_tracker_leaves_a_floor_that_is_ruled_out() -> None:
    """The first choice fell before the ground floor was heard."""
    air = Air()
    air.floors = FLOORS
    assert air.run(310, {YARD: -76}) == "Yard"
    row = {HALL: -80, KITCHEN: -82, YARD: -76}
    # The third value of the ground floor makes its medians.
    assert air.run(80, row) == "Yard"
    assert air.run(10, row) == "Hall"
    # The yard around the limit of 6 dB does not move the tracker back and forth.
    for _ in range(4):
        assert air.run(900, {**row, YARD: -73}) == "Hall"
        assert air.run(900, {**row, YARD: -74}) == "Hall"


@pytest.mark.parametrize(
    ("yard", "attic", "out"),
    [
        # Means of -81 and -88 or -87.5, the yard is 9 or 10 dB stronger.
        pytest.param(-71, None, {"upper"}, id="9 dB stronger"),
        pytest.param(-70, None, set(), id="10 dB stronger"),
        # Means of -81 and -86 or -85.5.
        pytest.param(-79, -93, {"upper"}, id="lead of 5"),
        pytest.param(-79, -92, set(), id="lead below 5"),
    ],
)
async def test_the_floor_of_the_shown_room_has_a_start(
    yard: int, attic: int | None, out: set[str]
) -> None:
    scores = {"Hall": -80, "Kitchen": -82, "Yard": yard}
    if attic is not None:
        scores["Attic"] = attic
    assert ha_ble._ruled_out_floors(scores, FLOORS, "ground") == out
    for stay in ("upper", None):
        assert ha_ble._ruled_out_floors(scores, FLOORS, stay) == set()


async def test_a_rarely_heard_room_is_not_silent() -> None:
    """Too few packets for a median still show that a receiver hears it."""
    air = Air()
    air.floors = FLOORS
    attic = ("Attic", "S4")
    air.vote.update(air.now, [(*attic, packet(-1))], FLOORS)
    row = {HALL: -72, YARD: -76, attic: -80}
    rows = [{**row, KITCHEN: -74}, *[row] * 14]
    assert air.run(310, *rows) == "Hall"
    assert air.run(3600, *rows) == "Hall"


async def test_a_single_loud_value_does_not_make_a_floor_lead() -> None:
    air = Air()
    air.floors = FLOORS
    attic = ("Attic", "S4")
    air.vote.update(air.now, [(*attic, packet(-1))], FLOORS)
    row = {HALL: -72, KITCHEN: -82, YARD: -76}
    assert air.run(280, row) is None
    assert air.run(30, {**row, attic: -30}, row, row) == "Hall"


@pytest.mark.parametrize(
    ("middle", "out"), [((-64, -82), {"middle"}), ((-64, -66), {"top"})]
)
async def test_only_a_floor_that_is_not_led_rules_others_out(
    middle: tuple[int, int], out: set[str]
) -> None:
    scores = {"A1": -65, "A2": -65, "B1": middle[0], "B2": middle[1], "C1": -58}
    floors = {"A": "low", "B": "middle", "C": "top"}
    rooms = {room: floors[room[0]] for room in (*scores, "C2")}
    assert ha_ble._ruled_out_floors(scores, rooms, None) == out


async def test_only_new_packets_with_a_strength_count() -> None:
    vote = ha_ble.RoomVote()
    old = packet(-40)
    for now in range(0, 400, 10):
        hall = packet(-90 if now else -1)
        vote.update(
            float(now),
            [
                ("Kitchen", "S2", old),
                ("Yard", "S3", packet(-127)),
                ("Hall", "S1", hall),
            ],
            {},
        )
        # The hall's first packet, of unknown age, starts no window either.
        assert vote.room == ("Hall" if now >= 310 else None)
    assert vote._scores(1) == {"Hall": -90}


AREAS = {
    "S1": SimpleNamespace(name="Hall", floor_id="ground"),
    "S2": SimpleNamespace(name="Kitchen", floor_id="ground"),
    "S3": SimpleNamespace(name="Yard", floor_id="upper"),
    "S4": SimpleNamespace(name="Attic", floor_id="upper"),
    "S5": SimpleNamespace(name="Shed", floor_id=None),
    "S6": SimpleNamespace(name="Barn", floor_id=None),
}


@pytest.fixture
def house(
    hass: HomeAssistant,
    radio: Any,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> SimpleNamespace:
    """Receivers with areas; ``run`` lets every poll find new packets."""
    air: dict[str, dict[str, Any]] = {}
    # Receivers Home Assistant has an entry for, and those it is connected to.
    state = SimpleNamespace(polls=0, lookups=0, known=["S1", "S2"], offline=[])

    def devices(hass: Any, address: str, connectable: bool) -> list[Any]:
        assert connectable is False
        state.polls += 1
        return [
            SimpleNamespace(scanner=SimpleNamespace(source=source), advertisement=adv)
            for source, adv in air.get(address, {}).items()
        ]

    def area(_hass: Any, source: str) -> Any:
        state.lookups += 1
        return AREAS.get(source)

    def scanner(_hass: Any, source: str) -> Any:
        return None if source in state.offline else object()

    all_entries = hass.config_entries.async_entries

    def entries(domain: str | None = None, *args: Any, **kwargs: Any) -> list[Any]:
        if domain != "bluetooth":
            # The ``hass`` fixture asks for all entries when it stops.
            return all_entries(domain, *args, **kwargs)
        return [SimpleNamespace(unique_id=source) for source in state.known]

    bluetooth = sys.modules["homeassistant.components.bluetooth"]
    monkeypatch.setattr(
        bluetooth, "async_scanner_devices_by_address", devices, raising=False
    )
    monkeypatch.setattr(bluetooth, "async_scanner_by_source", scanner, raising=False)
    monkeypatch.setattr(hass.config_entries, "async_entries", entries)
    monkeypatch.setattr(ha_ble, "_scanner_area", area)

    def run(sightings: Any, seconds: int, address: str = "A1:B2", **rssi: int) -> None:
        for step in range(seconds // 10):
            freezer.tick(10)
            # HA's own choice of the receiver changes with every packet.
            radio.hear(address, source=("S1", "S2")[step % 2])
            air[address] = {source: packet(value) for source, value in rssi.items()}
            sightings.async_sample(datetime.now(UTC))

    state.run = run
    return state


async def test_resting_tracker_keeps_its_room(
    hass: HomeAssistant, radio: Any, house: Any
) -> None:
    """HA's receiver changes all the time, the strengths do not."""
    entity, sightings = await setup(hass)
    row = _row(900, 0, 10.0, time.time() - 7200)
    sightings.async_note([match()], radio.hear("A1:B2"))
    house.run(sightings, 320, S1=-70, S2=-74)
    seen = set()
    for _ in range(12):
        state = await _publish(entity, hass, row)
        seen.add((state.attributes["semantic_name"], state.last_updated))
        house.run(sightings, 310, S1=-70, S2=-74)
    assert [room for room, _ in seen] == ["Hall"]


async def test_move_is_written_at_once(
    hass: HomeAssistant, radio: Any, house: Any
) -> None:
    entity, sightings = await setup(hass)
    await entity.async_added_to_hass()
    await _publish(entity, hass, _row(900, 0, 10.0, time.time() - 7200))
    sightings.async_note([match()], radio.hear("A1:B2"))
    # The median turns after half a window, then the lead must last a minute.
    for seconds, hall, room in ((320, -60, "Hall"), (240, -90, "Kitchen")):
        house.run(sightings, seconds, S1=hall, S2=-70)
        await hass.async_block_till_done()
        state = hass.states.get(entity.entity_id)
        assert state is not None and state.attributes["semantic_name"] == room


async def test_new_address_keeps_the_history(
    hass: HomeAssistant, radio: Any, house: Any
) -> None:
    _entity_, sightings = await setup(hass)
    sightings.async_note([match()], radio.hear("A1:B2"))
    house.run(sightings, 160, S1=-60)
    sightings.async_note([match()], radio.hear("B"))
    house.run(sightings, 160, "B", S1=-60)
    current = sightings.async_current(DEVICE)
    assert current is not None and current.area == "Hall"


async def test_receiver_without_an_area_does_not_vote(
    hass: HomeAssistant, radio: Any, house: Any
) -> None:
    _entity_, sightings = await setup(hass)
    other = EIDMatch("reg2", "entry", "other", 0, False)
    sightings.async_note([match(), other], radio.hear("A1:B2"))
    house.known = ["S1", "S9"]
    house.run(sightings, 320, S1=-80, S9=-40)
    current = sightings.async_current(DEVICE)
    assert current is not None and current.area == "Hall"
    # Each poll looks up every receiver once, however many trackers there are.
    assert (house.polls, house.lookups) == (64, 64)


@pytest.mark.parametrize(
    ("offline", "shed", "room"),
    [([], -90, "Hall"), (["S4"], -90, "Yard"), ([], -75, "Shed")],
    ids=["silent", "offline", "areas without a floor are not one floor"],
)
async def test_floors_come_from_the_connected_receivers(
    hass: HomeAssistant,
    radio: Any,
    house: Any,
    offline: list[str],
    shed: int,
    room: str,
) -> None:
    """Silence of the attic counts only while its receiver is connected."""
    _entity_, sightings = await setup(hass)
    sightings.async_note([match()], radio.hear("A1:B2"))
    house.known, house.offline = list(AREAS), offline
    house.run(sightings, 320, S1=-77, S2=-81, S3=-76, S5=shed)
    current = sightings.async_current(DEVICE)
    assert current is not None and current.area == room


async def test_only_trackers_in_range_are_polled(
    freezer: FrozenDateTimeFactory, hass: HomeAssistant, radio: Any, house: Any
) -> None:
    _entity_, sightings = await setup(hass)
    sightings.async_note([match()], radio.hear("A1:B2"))
    for step in (900, 1):
        freezer.tick(step)
        sightings.async_sample(datetime.now(UTC))
        assert (house.polls, house.lookups) == (1, 2)


async def test_stored_room_stays_until_one_is_chosen(
    hass: HomeAssistant, radio: Any, house: Any
) -> None:
    entity, sightings = await setup(hass)
    stored = {"ha_ble_wall": time.time() - 60, "ha_ble_area": "Hall"}
    entity.async_get_last_extra_data = AsyncMock(
        return_value=SimpleNamespace(as_dict=lambda: stored)
    )
    await entity.async_added_to_hass()
    row = _row(900, 0, 10.0, time.time() - 7200)
    sightings.async_note([match()], radio.hear("A1:B2"))
    for seconds, room in ((290, "Hall"), (30, "Kitchen")):
        house.run(sightings, seconds, S2=-60)
        state = await _publish(entity, hass, row)
        assert state.attributes["semantic_name"] == room
        assert state.attributes["location_status"] == "current"
    assert entity.extra_restore_state_data.as_dict()["ha_ble_area"] == "Kitchen"


async def test_poll_runs_once_per_interval_until_stopped(
    hass: HomeAssistant, radio: Any, house: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from homeassistant.helpers.event import async_track_time_interval

    from tests.helpers.ha_plugin import async_fire_time_changed

    # Imported under the stubs of conftest.py; the timer must be the real one.
    monkeypatch.setattr(ha_ble, "async_track_time_interval", async_track_time_interval)
    _entity_, sightings = await setup(hass)
    sightings.async_note([match()], radio.hear("A1:B2"))
    sightings.async_start()
    sightings.async_start()
    for polls in (1, 2):
        async_fire_time_changed(hass, datetime.now(UTC) + timedelta(seconds=11))
        await hass.async_block_till_done(wait_background_tasks=True)
        assert house.polls == polls
    sightings.async_stop()
    sightings.async_stop()
    async_fire_time_changed(hass, datetime.now(UTC) + timedelta(seconds=11))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert house.polls == 2


async def test_scanner_area_is_the_room(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    entries = {"S1": SimpleNamespace(entry_id="e1"), "S2": SimpleNamespace(entry_id="")}
    fake = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_entry_for_domain_unique_id=lambda domain, uid: (
                entries.get(uid) if domain == "bluetooth" else None
            )
        )
    )
    devices = {"e1": [SimpleNamespace(area_id="a")], "": [SimpleNamespace(area_id="")]}
    monkeypatch.setattr(ha_ble.dr, "async_get", lambda hass: devices)
    monkeypatch.setattr(
        ha_ble.dr, "async_entries_for_config_entry", lambda reg, entry_id: reg[entry_id]
    )
    monkeypatch.setattr(
        ha_ble.ar,
        "async_get",
        lambda hass: SimpleNamespace(async_get_area=lambda area_id: AREAS["S2"]),
    )
    assert [ha_ble._scanner_area(fake, s) for s in ("S1", "S2", "S3")] == [
        AREAS["S2"],
        None,
        None,
    ]
