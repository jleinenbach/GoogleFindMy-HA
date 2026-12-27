# tests/test_ble_sighting_publication.py
"""How often the BLE battery and UWT-Mode sensors publish a new sighting time.

A tracker in range is sighted every few seconds. Home Assistant writes a
recorder row for every changed state or attribute, also for an attribute that is
excluded from the recorder. ``last_ble_observation`` is therefore renewed at most
every 15 minutes, but at once when the state, the raw battery level or the
availability changes, when the resolver data returns after a gap, and when a
sighting lies more than a second before the shown time because the wall clock was
set back. The interval appears here as a literal: it is the decided behaviour,
not a copy of the code under test.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from custom_components.googlefindmy.binary_sensor import (
    UWT_MODE_DESC,
    GoogleFindMyUWTModeSensor,
)
from custom_components.googlefindmy.const import DATA_EID_RESOLVER, DOMAIN
from custom_components.googlefindmy.eid_resolver import BLEBatteryState
from custom_components.googlefindmy.sensor import (
    BLE_BATTERY_DESCRIPTION,
    GoogleFindMyBLEBatterySensor,
)
from tests.helpers.config_entries_stub import make_config_entry

START = 1_800_000_000.0
QUARTER_S = 900
WEEK_S = 7 * 24 * 3600
TICK_S = 20
DEV_ID = "dev-1"

BATTERY = pytest.param(
    GoogleFindMyBLEBatterySensor, BLE_BATTERY_DESCRIPTION, id="battery"
)
UWT = pytest.param(GoogleFindMyUWTModeSensor, UWT_MODE_DESC, id="uwt")
BOTH = pytest.mark.parametrize(("cls", "description"), [BATTERY, UWT])


class _World:
    """One entity, its resolver state, the clocks, and the rows Core would write."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, cls: Any, description: Any
    ) -> None:
        self.elapsed = 0.0
        self.wall_step = 0.0
        self.present = True
        self.known = True
        self.state: BLEBatteryState | None = None
        self.rows: list[tuple[Any, ...]] = []
        clock = SimpleNamespace(
            time=lambda: START + self.elapsed + self.wall_step,
            monotonic=lambda: 5000.0 + self.elapsed,
        )
        for module in ("entity", "sensor"):
            monkeypatch.setattr(f"custom_components.googlefindmy.{module}.time", clock)
        coordinator = SimpleNamespace(
            config_entry=make_config_entry(entry_id="entry-1"),
            is_device_present=lambda _did: self.present,
            is_device_visible_in_subentry=lambda _key, _did: self.known,
            async_update_listeners=lambda: None,
            get_subentry_snapshot=lambda _key: [{"id": DEV_ID, "name": "Tag"}],
            last_update_success=True,
        )
        resolver = SimpleNamespace(get_ble_battery_state=lambda _did: self.state)
        entity = cls.__new__(cls)
        entity._subentry_identifier = "tracker"
        entity._subentry_key = "core_tracking"
        entity.coordinator = coordinator
        entity.hass = SimpleNamespace(data={DOMAIN: {DATA_EID_RESOLVER: resolver}})
        entity._device_id = DEV_ID
        entity._device = {"id": DEV_ID, "name": "Tag"}
        entity._attr_native_value = None
        entity.entity_description = description
        entity._fallback_label = "Tag"
        entity.entity_id = f"sensor.{DEV_ID}"
        entity.async_write_ha_state = MagicMock(side_effect=self._write)
        self.entity = entity

    def _write(self) -> None:
        """Read the entity as Core does: no attributes while unavailable."""
        entity = self.entity
        if not entity.available:
            row: tuple[Any, ...] = ("unavailable", None)
        else:
            value = (
                entity.native_value
                if isinstance(entity, GoogleFindMyBLEBatterySensor)
                else entity.is_on
            )
            row = (value, entity.extra_state_attributes)
        if not self.rows or self.rows[-1] != row:
            self.rows.append(row)

    def sight(self, **changes: Any) -> None:
        """Store a sighting at the current time."""
        fields: dict[str, Any] = {
            "battery_level": 1,
            "battery_pct": 100,
            "uwt_mode": False,
            "decoded_flags": 0,
        }
        fields.update(changes)
        self.state = BLEBatteryState(
            observed_at_wall=START + self.elapsed + self.wall_step, **fields
        )

    def tick(self) -> None:
        self.entity._handle_coordinator_update()

    def shown(self) -> float:
        """Return the shown sighting time as seconds since the start."""
        attributes = self.rows[-1][1]
        assert attributes is not None
        stamp = datetime.fromisoformat(attributes["last_ble_observation"])
        return stamp.timestamp() - START


@BOTH
def test_steady_sightings_write_one_row_per_quarter_hour(
    monkeypatch: pytest.MonkeyPatch, cls: Any, description: Any
) -> None:
    """One hour of sightings every 20 s: the first row and one per 15 min."""
    world = _World(monkeypatch, cls, description)
    shown: list[float] = []
    for elapsed in range(0, 3600, TICK_S):
        world.elapsed = elapsed
        world.sight()
        world.tick()
        shown.append(world.shown())

    assert len(world.rows) == 4
    assert sorted(set(shown)) == [0, QUARTER_S, 2 * QUARTER_S, 3 * QUARTER_S]
    assert shown == sorted(shown), "the shown time never moves back"


@BOTH
def test_interval_boundary(
    monkeypatch: pytest.MonkeyPatch, cls: Any, description: Any
) -> None:
    """Held one second before the interval ends, renewed when it ends."""
    world = _World(monkeypatch, cls, description)
    world.sight()
    world.tick()
    world.elapsed = QUARTER_S - 1
    world.sight()
    world.tick()
    assert world.shown() == 0
    world.elapsed = QUARTER_S
    world.sight()
    world.tick()
    assert world.shown() == QUARTER_S


@BOTH
def test_final_sighting_is_shown_after_the_interval(
    monkeypatch: pytest.MonkeyPatch, cls: Any, description: Any
) -> None:
    """The last sighting of a silent tracker is not withheld for good."""
    world = _World(monkeypatch, cls, description)
    world.sight()
    world.tick()
    world.elapsed = 600
    world.sight()
    world.tick()
    assert world.shown() == 0
    world.elapsed = QUARTER_S
    world.tick()
    assert world.shown() == 600
    assert len(world.rows) == 2


@BOTH
def test_first_sighting_after_silence_is_shown_at_once(
    monkeypatch: pytest.MonkeyPatch, cls: Any, description: Any
) -> None:
    """Unchanged sightings do not restart the interval."""
    world = _World(monkeypatch, cls, description)
    world.sight()
    world.tick()
    world.elapsed = 1000
    world.tick()
    world.elapsed = 1100
    world.sight()
    world.tick()
    assert world.shown() == 1100


@pytest.mark.parametrize(
    ("cls", "description", "changes", "state"),
    [
        pytest.param(
            GoogleFindMyBLEBatterySensor,
            BLE_BATTERY_DESCRIPTION,
            {"battery_pct": 25},
            25,
            id="battery-state",
        ),
        pytest.param(
            GoogleFindMyBLEBatterySensor,
            BLE_BATTERY_DESCRIPTION,
            {"battery_level": 2},
            100,
            id="battery-raw-level",
        ),
        pytest.param(
            GoogleFindMyUWTModeSensor,
            UWT_MODE_DESC,
            {"uwt_mode": True},
            True,
            id="uwt-state",
        ),
    ],
)
def test_a_real_change_is_shown_at_once_with_its_sighting(
    monkeypatch: pytest.MonkeyPatch,
    cls: Any,
    description: Any,
    changes: dict[str, Any],
    state: Any,
) -> None:
    world = _World(monkeypatch, cls, description)
    world.sight()
    world.tick()
    world.elapsed = TICK_S
    world.sight(**changes)
    world.tick()
    assert world.rows[-1][0] == state
    assert world.shown() == TICK_S


@BOTH
def test_return_from_unavailable_shows_the_exact_time(
    monkeypatch: pytest.MonkeyPatch, cls: Any, description: Any
) -> None:
    """Core reads no attributes while the entity is unavailable."""
    world = _World(monkeypatch, cls, description)
    world.sight()
    world.tick()
    world.elapsed = TICK_S
    world.known = False
    world.tick()
    assert world.rows[-1] == ("unavailable", None)
    world.elapsed = 2 * TICK_S
    world.known = True
    world.sight()
    world.tick()
    assert world.shown() == 2 * TICK_S


@BOTH
def test_return_of_the_resolver_shows_the_exact_time(
    monkeypatch: pytest.MonkeyPatch, cls: Any, description: Any
) -> None:
    """The resolver goes with the last account that uses local resolution."""
    world = _World(monkeypatch, cls, description)
    world.sight()
    world.tick()
    domain_data = world.entity.hass.data[DOMAIN]
    resolver = domain_data.pop(DATA_EID_RESOLVER)
    world.tick()
    assert world.rows[-1][1] is None
    world.elapsed = TICK_S
    domain_data[DATA_EID_RESOLVER] = resolver
    world.sight()
    world.tick()
    assert world.shown() == TICK_S


@BOTH
def test_return_of_resolver_data_shows_the_exact_time(
    monkeypatch: pytest.MonkeyPatch, cls: Any, description: Any
) -> None:
    """Lost resolver data ends the held time as well."""
    world = _World(monkeypatch, cls, description)
    world.sight()
    world.tick()
    world.state = None
    world.tick()
    assert world.rows[-1][1] is None
    world.elapsed = TICK_S
    world.sight()
    world.tick()
    assert world.shown() == TICK_S


@BOTH
@pytest.mark.parametrize(
    ("step", "expected"),
    [
        pytest.param(-3600.0, TICK_S - 3600.0, id="hour"),
        pytest.param(-TICK_S - 2.0, -2.0, id="two-seconds"),
        pytest.param(-TICK_S - 1.0, 0.0, id="within-tolerance"),
    ],
)
def test_sighting_after_a_clock_set_back(
    monkeypatch: pytest.MonkeyPatch,
    cls: Any,
    description: Any,
    step: float,
    expected: float,
) -> None:
    """A held time more than a second after the sighting is replaced at once."""
    world = _World(monkeypatch, cls, description)
    world.sight()
    world.tick()
    world.elapsed = TICK_S
    world.wall_step = step
    world.sight()
    world.tick()
    assert world.shown() == expected


def test_battery_lost_while_absent_ends_the_held_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The update that makes the sensor unavailable already drops the time."""
    world = _World(monkeypatch, GoogleFindMyBLEBatterySensor, BLE_BATTERY_DESCRIPTION)
    world.sight()
    world.tick()
    world.present = False
    world.elapsed = TICK_S
    world.sight(battery_level=0, battery_pct=None)
    world.tick()
    assert world.rows[-1] == ("unavailable", None)
    world.present = True
    world.elapsed = 2 * TICK_S
    world.sight()
    world.tick()
    assert world.shown() == 2 * TICK_S


def test_restore_data_keeps_the_exact_sighting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(monkeypatch, GoogleFindMyBLEBatterySensor, BLE_BATTERY_DESCRIPTION)
    world.sight()
    world.tick()
    world.elapsed = 600
    world.sight()
    world.tick()
    assert world.shown() == 0
    assert world.entity.extra_restore_state_data.last_observation_wall == START + 600


def test_held_time_does_not_shorten_the_seven_day_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The value ages from the exact sighting, not from the shown one."""
    world = _World(monkeypatch, GoogleFindMyBLEBatterySensor, BLE_BATTERY_DESCRIPTION)
    world.sight()
    world.tick()
    world.elapsed = 600
    world.sight()
    world.tick()
    assert world.shown() == 0
    world.elapsed = 600 + WEEK_S
    world.tick()
    assert world.rows[-1][0] == 100
    world.elapsed += 1
    world.tick()
    assert world.rows[-1][0] is None
    assert world.shown() == 600
