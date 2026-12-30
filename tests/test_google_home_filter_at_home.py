# tests/test_google_home_filter_at_home.py
"""The Google Home filter recognizes a tracker that is already at home.

The filter used to look for a unique_id format the tracker no longer has, so
every "Nest Hub" report moved a precisely located tracker to the centre of the
Home zone. These tests take the unique_id from the tracker itself and look it up
with the coordinator's real lookup in Home Assistant's real entity registry: a
format written down here could drift away from the entity again unnoticed.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from custom_components.googlefindmy import device_tracker
from custom_components.googlefindmy import google_home_filter as filter_module
from custom_components.googlefindmy.Auth.fcm_receiver_ha import FcmReceiverHA
from custom_components.googlefindmy.const import (
    DOMAIN,
    OPT_GOOGLE_HOME_FILTER_KEYWORDS,
    OPT_SEMANTIC_LOCATIONS,
    OPT_STALE_THRESHOLD,
    TRACKER_SUBENTRY_KEY,
)
from custom_components.googlefindmy.coordinator import registry as coordinator_registry
from custom_components.googlefindmy.coordinator.helpers.geo import (
    recorded_position,
)
from custom_components.googlefindmy.coordinator.subentry import SubentryMetadata
from custom_components.googlefindmy.ha_ble import Sighting
from tests.test_cache_outlier_hold import _coordinator
from tests.test_device_tracker_zone_snap import (
    DEVICE,
    _as_row,
    _entity,
    _publish,
    _report,
    _wall,
    at,
    from_centre,
    set_zone,
    shown,
)
from tests.test_hass_data_layout import _prepare_async_setup_entry_harness

HOME_RADIUS_M = 100.0
FIX = (30.0, 20.0, 8.0)  # east, north, accuracy: at home, 36 m from the centre
EDGE = (110.0, 0.0, 30.0)  # outside the circle, but home within its accuracy
AWAY = (3000.0, 0.0, 8.0)
SPEAKER = "Nest Hub"


class _Account:
    """One tracker behind the real push path, lookup, cache and registry."""

    def __init__(
        self, hass: HomeAssistant, freezer: FrozenDateTimeFactory, stale: int
    ) -> None:
        from homeassistant.helpers import entity_registry as er

        self.hass = hass
        self.freezer = freezer
        self.start = float(int(time.time()))
        self.uptime = 0.0
        self.entity = _entity(hass)
        entry = self.entity.coordinator.config_entry
        entry.options[OPT_STALE_THRESHOLD] = stale
        self.registered = er.async_get(hass).async_get_or_create(
            "device_tracker", DOMAIN, self.entity.unique_id
        )
        self.entity.entity_id = self.registered.entity_id

        self.coord = _coordinator(hass)
        self.coord.config_entry = entry
        # Without metadata the identifier is the tracker key, which is also what
        # ``_entity`` builds its unique_id from.
        self.coord._subentry_metadata = {}
        self.filter = filter_module.GoogleHomeFilter(
            hass,
            {OPT_GOOGLE_HOME_FILTER_KEYWORDS: "nest", OPT_STALE_THRESHOLD: stale},
            find_tracker_entity_id=self.coord.get_tracker_entity_id,
        )
        entry.runtime_data = SimpleNamespace(google_home_filter=self.filter)
        self.receiver = FcmReceiverHA.__new__(FcmReceiverHA)

    async def state_at(self, seconds: float) -> Any:
        """Return what the tracker publishes at ``seconds`` after the start."""
        self.uptime = seconds
        _wall(self.freezer, self.start + seconds)
        return await _publish(self.entity, self.hass, _as_row(self.coord))

    async def push(self, seconds: float, report: dict[str, Any]) -> Any:
        """Deliver one report on the push path and return the published state."""
        self.uptime = seconds
        _wall(self.freezer, self.start + seconds)
        payload = self.receiver._prepare_coordinator_payload(
            self.coord, (self.coord.config_entry.entry_id, DEVICE), report
        )
        if payload is not None:
            self.coord.update_device_cache(DEVICE, payload)
        return await self.state_at(seconds)

    async def push_fix(self, seconds: float, fix: tuple[float, float, float]) -> Any:
        return await self.push(seconds, _report(*fix, self.start + seconds))

    async def push_label(self, seconds: float, label: str) -> Any:
        """A semantic report as the decoder sends it: a name, no coordinates."""
        return await self.push(
            seconds,
            {
                "semantic_name": label,
                "latitude": None,
                "longitude": None,
                "last_seen": self.start + seconds,
            },
        )


@pytest.fixture
def hass_config_dir(tmp_path: Path) -> str:
    """Keep the real registry of one test out of the next one.

    ``hass`` saves it on shutdown, by default into the ``testing_config`` of the
    installed test plugin, where it outlives the test run.
    """
    return str(tmp_path)


@pytest.fixture
async def account(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
    use_real_homeassistant_modules: None,
) -> Callable[..., _Account]:
    """Build an account in a Home Assistant with a Home zone."""
    from homeassistant.components import zone
    from homeassistant.helpers import entity_registry as er

    # The package is bound to the stubbed registry of conftest.py.
    monkeypatch.setattr(coordinator_registry, "er", er)
    zone.async_setup_track_zone_entity_ids(hass)
    set_zone(hass, "home", at(0, 0), HOME_RADIUS_M)
    await hass.async_block_till_done()

    def _build(*, stale: int = 3900) -> _Account:
        built = _Account(hass, freezer, stale)
        monkeypatch.setattr(
            filter_module, "time", SimpleNamespace(monotonic=lambda: built.uptime)
        )
        return built

    return _build


@pytest.mark.asyncio
async def test_speaker_report_leaves_a_tracker_at_home_where_it_was_measured(
    account: Callable[..., _Account],
) -> None:
    """At home, a speaker report moves nothing and is debounced (README)."""
    acc = account()
    measured = await acc.push_fix(0, FIX)
    assert measured.state == "home"

    for seconds in (240, 480, 1200):
        state = await acc.push_label(seconds, SPEAKER)
        assert state.state == "home"
        assert shown(state) == shown(measured)
        assert state.attributes["accuracy_m"] == FIX[2]
    # 240 was accepted, 480 fell into its 15 minutes, 1200 is past them.
    assert acc.filter.should_filter_detection(DEVICE, SPEAKER) == (True, None)


@pytest.mark.parametrize(
    "fix", [EDGE, (900.0, 0.0, 850.0), (*FIX[:2], HOME_RADIUS_M + 50)]
)
@pytest.mark.asyncio
async def test_speaker_report_replaces_a_position_worse_than_the_home_circle(
    account: Callable[..., _Account], fix: tuple[float, float, float]
) -> None:
    """``home`` by accuracy alone gives way, and only once: then it is debounced."""
    acc = account()
    assert (await acc.push_fix(0, fix)).state == "home"

    state = await acc.push_label(240, SPEAKER)

    assert state.state == "home"
    assert from_centre(shown(state)) < HOME_RADIUS_M / 2
    assert state.attributes["accuracy_m"] == HOME_RADIUS_M
    assert acc.filter.should_filter_detection(DEVICE, SPEAKER) == (True, None)


@pytest.mark.parametrize(
    ("fix", "school"), [((180.0, 0.0, 90.0), 180.0), ((90.0, 0.0, 80.0), 200.0)]
)
@pytest.mark.asyncio
async def test_speaker_report_brings_a_tracker_home_from_a_zone_next_to_home(
    hass: HomeAssistant,
    account: Callable[..., _Account],
    fix: tuple[float, float, float],
    school: float,
) -> None:
    """A fix that reaches into both zones does not hold the tracker next door."""
    acc = account()
    set_zone(hass, "school", at(school, 0.0), 60.0)
    await hass.async_block_till_done()
    await acc.push_fix(0, fix)

    for seconds in (240, 480, 1200):
        assert (await acc.push_label(seconds, SPEAKER)).state == "home"


@pytest.mark.asyncio
async def test_speaker_report_brings_a_tracker_home(
    account: Callable[..., _Account],
) -> None:
    """Away from home, the same report still puts the tracker into Home."""
    acc = account()
    assert (await acc.push_fix(0, AWAY)).state == "not_home"

    state = await acc.push_label(1800, SPEAKER)

    assert state.state == "home"
    assert from_centre(shown(state)) < HOME_RADIUS_M


@pytest.mark.asyncio
async def test_expired_position_at_home_is_not_debounced(
    hass: HomeAssistant, account: Callable[..., _Account]
) -> None:
    """An ``unknown`` tracker needs the report, wherever it was measured last."""
    acc = account()
    fixed = await acc.push_fix(0, FIX)
    hass.states.async_set(acc.entity.entity_id, "unknown", fixed.attributes)

    assert acc.filter.is_device_at_home(DEVICE) is False
    _drop, replacement = acc.filter.should_filter_detection(DEVICE, SPEAKER)
    assert replacement is not None


@pytest.mark.asyncio
async def test_home_without_a_measured_position_there_is_not_debounced(
    hass: HomeAssistant, account: Callable[..., _Account]
) -> None:
    """``home`` for another reason than the position keeps the substitution.

    A presence source beside the cache may publish ``home`` while the measured
    position is elsewhere. A debounced report would keep that old position and
    date it "now".
    """
    acc = account()
    await acc.push_fix(0, AWAY)
    state = hass.states.get(acc.entity.entity_id)
    assert state is not None
    for measured in (at(*AWAY[:2]), (None, None)):
        hass.states.async_set(
            acc.entity.entity_id,
            "home",
            {
                **state.attributes,
                "latitude": at(0, 0)[0],
                "longitude": at(0, 0)[1],
                "measured_latitude": measured[0],
                "measured_longitude": measured[1],
            },
        )
        assert acc.filter.is_device_at_home(DEVICE) is False
    _drop, replacement = acc.filter.should_filter_detection(DEVICE, SPEAKER)
    assert replacement is not None
    assert (replacement["latitude"], replacement["longitude"]) == at(0, 0)


@pytest.mark.parametrize(("fix", "stays"), [(FIX, True), (AWAY, False)])
@pytest.mark.asyncio
async def test_tracker_heard_by_bluetooth_is_judged_by_its_measurement(
    account: Callable[..., _Account],
    monkeypatch: pytest.MonkeyPatch,
    fix: tuple[float, float, float],
    stays: bool,
) -> None:
    """``HA_BLE`` shows Home, but Google's own position decides."""
    monkeypatch.setattr(
        device_tracker,
        "async_current_sighting",
        lambda _hass, _device_id: Sighting(time.monotonic(), time.time(), None),
    )
    acc = account()
    state = await acc.push_fix(0, fix)
    assert (state.state, state.attributes["status"]) == ("home", "HA_BLE")
    assert acc.filter.is_device_at_home(DEVICE) is stays

    state = await acc.push_label(240, SPEAKER)

    assert state.state == "home"
    assert recorded_position(state.attributes) == at(*(fix[:2] if stays else (0, 0)))


@pytest.mark.asyncio
async def test_speaker_mapped_to_a_place_elsewhere_keeps_the_tracker_there(
    account: Callable[..., _Account],
) -> None:
    """A user's own place for the speaker's name goes before the filter."""
    acc = account()
    latitude, longitude = at(600.0, 0.0)
    acc.coord.config_entry.options[OPT_SEMANTIC_LOCATIONS] = {
        SPEAKER: {"latitude": latitude, "longitude": longitude, "accuracy": 20.0}
    }
    await acc.push_fix(0, FIX)

    for seconds in range(300, 4200, 300):
        assert (await acc.push_label(seconds, SPEAKER)).state == "not_home", seconds


@pytest.mark.parametrize("label", [SPEAKER, "Home"])
@pytest.mark.parametrize("stale", [300, 480, 1200, 3900])
@pytest.mark.asyncio
async def test_debounced_reports_do_not_let_the_position_expire(
    account: Callable[..., _Account], stale: int, label: str
) -> None:
    """A tracker reported at home every four minutes never turns ``unknown``.

    At 300 and 480 seconds the window is no longer than the interval, so every
    report is accepted; a wider window fails there. At 1200 and 3900 seconds
    reports are dropped in between.
    """
    acc = account(stale=stale)
    await acc.push_fix(0, FIX)
    for seconds in range(240, 3600, 240):
        await acc.push_label(seconds, label)
        assert (await acc.state_at(seconds + 239)).state == "home", seconds


@pytest.mark.asyncio
async def test_another_account_does_not_answer_for_this_one(
    hass: HomeAssistant, account: Callable[..., _Account]
) -> None:
    """The same device at home in a second account says nothing here."""
    from homeassistant.helpers import entity_registry as er

    from tests.helpers.ha_plugin import MockConfigEntry

    acc = account()
    at_home = await acc.push_fix(0, FIX)
    er.async_get(hass).async_remove(acc.registered.entity_id)
    account_b = MockConfigEntry(domain=DOMAIN, entry_id="other-account")
    account_b.add_to_hass(hass)
    other = er.async_get(hass).async_get_or_create(
        "device_tracker",
        DOMAIN,
        f"other-account:{TRACKER_SUBENTRY_KEY}:{DEVICE}",
        config_entry=account_b,
    )
    hass.states.async_set(other.entity_id, "home", at_home.attributes)

    assert acc.filter.is_device_at_home(DEVICE) is False


@pytest.mark.asyncio
async def test_tracker_of_a_config_subentry_is_found(
    hass: HomeAssistant, account: Callable[..., _Account]
) -> None:
    """An installed account names the subentry by its id, not by its key."""
    from homeassistant.helpers import entity_registry as er

    acc = account()
    await acc.push_fix(0, FIX)
    acc.coord._subentry_metadata = {
        TRACKER_SUBENTRY_KEY: SubentryMetadata(
            key=TRACKER_SUBENTRY_KEY,
            config_subentry_id="subentry-1",
            features=("device_tracker",),
            title=None,
            poll_intervals={},
            filters={},
            feature_flags={},
            visible_device_ids=(DEVICE,),
            enabled_device_ids=(DEVICE,),
        )
    }
    assert acc.filter.is_device_at_home(DEVICE) is False
    entry_id = acc.coord.config_entry.entry_id
    er.async_get(hass).async_update_entity(
        acc.registered.entity_id, new_unique_id=f"{entry_id}:subentry-1:{DEVICE}"
    )

    assert acc.filter.is_device_at_home(DEVICE) is True


@pytest.mark.asyncio
async def test_missing_account_has_no_tracker(
    account: Callable[..., _Account],
) -> None:
    """During setup the coordinator may not know its entry yet."""
    acc = account()
    acc.coord.config_entry = None
    assert acc.coord.get_tracker_entity_id(DEVICE) is None


@pytest.mark.asyncio
async def test_asking_changes_no_registry_entry(
    hass: HomeAssistant, account: Callable[..., _Account]
) -> None:
    """Without the main tracker, the "last location" one stays what it is."""
    from homeassistant.helpers import entity_registry as er

    acc = account()
    await acc.push_fix(0, FIX)
    registry = er.async_get(hass)
    unique_id = f"{acc.entity.unique_id}:last_location"
    second = registry.async_get_or_create("device_tracker", DOMAIN, unique_id)
    registry.async_remove(acc.registered.entity_id)

    assert acc.filter.is_device_at_home(DEVICE) is False

    kept = registry.async_get(second.entity_id)
    assert kept is not None and kept.unique_id == unique_id


@pytest.mark.asyncio
async def test_failing_lookup_counts_as_not_at_home(
    hass: HomeAssistant, account: Callable[..., _Account]
) -> None:
    """The filter runs in the location paths and must never raise there."""
    acc = account()
    await acc.push_fix(0, FIX)

    def _fail(_device_id: str) -> Any:
        raise RuntimeError("registry not ready")

    broken = filter_module.GoogleHomeFilter(hass, {}, find_tracker_entity_id=_fail)

    assert acc.filter.is_device_at_home(DEVICE) is True
    assert broken.is_device_at_home(DEVICE) is False


@pytest.mark.parametrize(
    ("stale", "window"),
    [(None, 900.0), ("broken", 900.0), (1800, 900.0), (1200, 600.0), (300, 150.0)],
)
@pytest.mark.parametrize("as_entry", [False, True])
@pytest.mark.asyncio
async def test_debounce_window_follows_the_stale_threshold(
    hass: HomeAssistant,
    account: Callable[..., _Account],
    monkeypatch: pytest.MonkeyPatch,
    stale: Any,
    window: float,
    as_entry: bool,
) -> None:
    """At most 15 minutes and at most half the threshold, from both sources."""
    acc = account()
    source: Any = {} if stale is None else {OPT_STALE_THRESHOLD: stale}
    if as_entry:
        entry = object.__new__(ConfigEntry)
        object.__setattr__(entry, "data", MappingProxyType({}))
        object.__setattr__(entry, "options", MappingProxyType(source))
        monkeypatch.setattr(filter_module, "ConfigEntry", type(entry))
        source = entry
    acc.filter.update_config(source)

    acc.uptime = 0.0
    assert acc.filter.should_filter_detection(DEVICE, "Home") == (False, None)
    acc.uptime = window - 1
    assert acc.filter.should_filter_detection(DEVICE, "Home") == (True, None)
    acc.uptime = window
    assert acc.filter.should_filter_detection(DEVICE, "Home") == (False, None)


@pytest.mark.asyncio
async def test_setup_gives_the_filter_the_lookup_of_its_coordinator(
    monkeypatch: pytest.MonkeyPatch,
    stub_coordinator_factory: Callable[..., type[Any]],
) -> None:
    """Setup only logs a failed filter at DEBUG, so the wiring is pinned here."""
    harness = _prepare_async_setup_entry_harness(
        monkeypatch, stub_coordinator_factory, asyncio.get_running_loop()
    )
    given: list[Any] = []

    def _filter(_hass: Any, _config: Any, *, find_tracker_entity_id: Any) -> Any:
        given.append(find_tracker_entity_id)
        return SimpleNamespace(async_shutdown=lambda: None)

    monkeypatch.setattr(
        harness.integration, "_resolve_google_home_filter_class", lambda: _filter
    )

    assert await harness.integration.async_setup(harness.hass, {}) is True
    assert await harness.integration.async_setup_entry(harness.hass, harness.entry)

    coordinator = harness.entry.runtime_data.coordinator
    assert given == [coordinator.get_tracker_entity_id]
