# tests/test_sensor_ownership.py
"""Behavior tests for the per-device "Ownership" sensor and its data path.

Google's device list carries one ``AccessInformation`` entry per account that
can see a device. The decoder reduces them to ``own``, ``shared_with_account``
or ``None``; nothing else of an entry leaves the decoder. Measured on
2026-12-28 with two accounts: one entry for 13 unshared trackers, two entries
for two shared trackers in both lists, none for a phone and a Fast Pair
device. More guests than that do not change the answer. Any shape without exactly
one owner and one entry for this account must read as ``None`` (HA state
``unknown``), never as a guess.

Data path: decoder row ``ownership`` -> ``async_get_basic_device_list`` ->
poll cycle (``_device_caps[device_id]["ownership"]``) ->
``GoogleFindMyCoordinator.get_device_ownership`` -> sensor. The latest list
decides, also when it says nothing or does not name the device, so an old value
cannot stay behind. A first empty list is deferred by the poll and does not count.

All names, ids and addresses here are made up.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.googlefindmy import sensor
from custom_components.googlefindmy.api import GoogleFindMyAPI
from custom_components.googlefindmy.const import (
    DOMAIN,
    SERVICE_SUBENTRY_KEY,
    TRACKER_SUBENTRY_KEY,
)
from custom_components.googlefindmy.coordinator.cache import _METADATA_KEYS
from custom_components.googlefindmy.coordinator.main import _PERSISTED_METADATA_KEYS
from custom_components.googlefindmy.ProtoDecoders import DeviceUpdate_pb2, decoder
from tests.helpers.config_entries_stub import make_config_entry

_ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "googlefindmy"
_LANGUAGE_FILES = [
    _ROOT / "strings.json",
    *sorted((_ROOT / "translations").glob("*.json")),
]
_OWN = "own"
_SHARED = "shared_with_account"
_MAIL_OWNER = "owner-sentinel@example.com"
_MAIL_GUEST = "guest-sentinel@example.com"
_MAIL_THIRD = "third-sentinel@example.com"
_KEYS = b"sharing-keys-sentinel"


# ---------------------------------------------------------------------------
# Decoder: which shapes say something
# ---------------------------------------------------------------------------


def _access(
    email: str, *, owner: bool, this: bool, access: bool = True
) -> DeviceUpdate_pb2.AccessInformation:
    return DeviceUpdate_pb2.AccessInformation(
        email=email,
        hasAccess=access,
        isOwner=owner,
        thisAccount=this,
        sharingKeys=_KEYS,
    )


_OWN_ONLY = (_access(_MAIL_OWNER, owner=True, this=True),)
_OWN_AND_SHARED_OUT = (
    _access(_MAIL_OWNER, owner=True, this=True),
    _access(_MAIL_GUEST, owner=False, this=False),
)
_SHARED_IN = (
    _access(_MAIL_OWNER, owner=True, this=False),
    _access(_MAIL_GUEST, owner=False, this=True),
)


def _device(
    *entries: DeviceUpdate_pb2.AccessInformation, canonic_id: str | None = "dev-1"
) -> DeviceUpdate_pb2.DeviceMetadata:
    device = DeviceUpdate_pb2.DeviceMetadata()
    device.userDefinedDeviceName = "Tracker"
    if canonic_id is None:
        identifier = device.identifierInformation
        identifier.type = DeviceUpdate_pb2.IDENTIFIER_ANDROID
        identifier.phoneInformation.phoneInformationField1 = 1_234_567_890_123_456_789
    else:
        device.identifierInformation.type = DeviceUpdate_pb2.IDENTIFIER_SPOT
        device.identifierInformation.canonicIds.canonicId.add().id = canonic_id
    device.information.accessInformation.extend(entries)
    return device


def _hex(*devices: DeviceUpdate_pb2.DeviceMetadata) -> str:
    listing = DeviceUpdate_pb2.DevicesList()
    listing.deviceMetadata.extend(devices)
    return listing.SerializeToString().hex()


def _api_rows(*devices: DeviceUpdate_pb2.DeviceMetadata) -> list[dict[str, Any]]:
    """Rows as the poll receives them, from the wire format on."""

    class _Cache:
        entry_id = "entry-ownership"

        async def async_get_cached_value(self, key: str) -> Any:
            return None

        async def async_set_cached_value(self, key: str, value: Any) -> None:
            return None

    api = GoogleFindMyAPI(cache=_Cache())
    api._phone_id_key = bytes(range(32))
    return api._process_device_list_response(_hex(*devices))


@pytest.mark.parametrize(
    ("entries", "expected"),
    [
        pytest.param(_OWN_ONLY, _OWN, id="own"),
        pytest.param(_OWN_AND_SHARED_OUT, _OWN, id="own-shared-with-others"),
        pytest.param(_SHARED_IN, _SHARED, id="shared-with-this-account"),
        pytest.param(tuple(reversed(_SHARED_IN)), _SHARED, id="order-is-irrelevant"),
        pytest.param(
            (*_OWN_AND_SHARED_OUT, _access(_MAIL_THIRD, owner=False, this=False)),
            _OWN,
            id="own-shared-with-two-others",
        ),
        pytest.param(
            (*_SHARED_IN, _access(_MAIL_THIRD, owner=False, this=False)),
            _SHARED,
            id="shared-with-this-account-and-another",
        ),
        pytest.param((), None, id="no-entries"),
        pytest.param(
            (_access(_MAIL_OWNER, owner=True, this=False),),
            None,
            id="this-account-not-listed",
        ),
        pytest.param(
            (
                _access(_MAIL_OWNER, owner=True, this=True),
                _access(_MAIL_GUEST, owner=False, this=True),
            ),
            None,
            id="two-entries-claim-this-account",
        ),
        pytest.param(
            (_access(_MAIL_GUEST, owner=False, this=True),), None, id="no-owner"
        ),
        pytest.param(
            (
                _access(_MAIL_OWNER, owner=True, this=True),
                _access(_MAIL_GUEST, owner=True, this=False),
            ),
            None,
            id="two-owners",
        ),
        pytest.param(
            (
                _access(_MAIL_OWNER, owner=True, this=False),
                _access(_MAIL_GUEST, owner=False, this=True, access=False),
            ),
            None,
            id="this-account-without-access",
        ),
        pytest.param(
            (
                _access(_MAIL_OWNER, owner=True, this=False, access=False),
                _access(_MAIL_GUEST, owner=False, this=True),
            ),
            None,
            id="owner-without-access",
        ),
    ],
)
def test_ownership_is_read_from_the_list_and_never_guessed(
    entries: tuple[Any, ...], expected: str | None
) -> None:
    (row,) = _api_rows(_device(*entries))
    assert row["ownership"] == expected


@pytest.mark.parametrize(
    ("entries", "expected"), [((), None), (_SHARED_IN, _SHARED), (_OWN_ONLY, _OWN)]
)
def test_a_phone_without_canonical_id_carries_it_too(
    entries: tuple[Any, ...], expected: str | None
) -> None:
    (row,) = _api_rows(_device(*entries, canonic_id=None))
    assert row["locate_route"] == "phone"
    assert row["ownership"] == expected


def test_an_object_without_the_fields_has_no_ownership() -> None:
    assert decoder.ownership_of(SimpleNamespace()) is None
    broken = SimpleNamespace(information=SimpleNamespace(accessInformation=None))
    assert decoder.ownership_of(broken) is None


def test_no_account_data_leaves_the_decoder(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Neither e-mail address nor sharing keys reach a row or a log record."""

    caplog.set_level(logging.DEBUG)
    rows = _api_rows(_device(*_SHARED_IN), _device(*_SHARED_IN, canonic_id=None))
    assert [row["ownership"] for row in rows] == [_SHARED, _SHARED]
    seen = repr(rows) + caplog.text
    for secret in (_MAIL_OWNER, _MAIL_GUEST, _KEYS.decode(), _KEYS.hex()):
        assert secret not in seen


# ---------------------------------------------------------------------------
# Lifecycle through the real coordinator poll
# ---------------------------------------------------------------------------


class _DummyAPI:
    def __init__(self) -> None:
        self.device_list: list[dict[str, Any]] = []
        self.fcm: Any | None = None
        self.list_calls = 0

    async def async_get_basic_device_list(self) -> list[dict[str, Any]]:
        self.list_calls += 1
        return [dict(row) for row in self.device_list]

    def is_push_ready(self) -> bool:
        return True


class _DummyCache:
    async def async_get_cached_value(self, key: str) -> Any:
        return None

    async def async_set_cached_value(self, key: str, value: Any) -> None:
        return None


class _DummyHass:
    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.bus = SimpleNamespace(async_fire=lambda *_a, **_k: None)
        self.config_entries = SimpleNamespace(async_get_subentries=lambda _entry_id: [])
        self.data: dict[str, dict[str, Any]] = {DOMAIN: {}}

    def async_create_task(self, coro: Any, *, name: str | None = None) -> Any:
        return self.loop.create_task(coro, name=name)


@pytest.fixture
def list_api(monkeypatch: pytest.MonkeyPatch) -> _DummyAPI:
    api = _DummyAPI()
    monkeypatch.setattr(
        "custom_components.googlefindmy.coordinator.main.GoogleFindMyAPI",
        lambda *_a, **_k: api,
    )
    monkeypatch.setattr(
        "custom_components.googlefindmy.coordinator.GoogleFindMyCoordinator._async_load_stats",
        AsyncMock(return_value=None),
    )
    return api


def _poll_coordinator() -> Any:
    from custom_components.googlefindmy.coordinator import (
        FcmStatus,
        GoogleFindMyCoordinator,
    )

    coord = GoogleFindMyCoordinator(
        _DummyHass(asyncio.get_running_loop()), cache=_DummyCache()
    )
    coord.config_entry = make_config_entry(
        entry_id="entry-ownership",
        options={},
        async_start_reauth=lambda _hass: None,
        async_create_background_task=lambda hass, coro, *, name: hass.async_create_task(
            coro, name=name
        ),
    )
    coord.async_set_updated_data = Mock()
    coord._async_build_device_snapshot_with_fallbacks = AsyncMock(return_value=[])
    coord._async_start_poll_cycle = AsyncMock()
    coord._ensure_registry_for_devices = lambda *_args, **_kwargs: 0
    coord._schedule_short_retry = lambda *_args, **_kwargs: None
    coord._get_ignored_set = set
    coord._is_fcm_ready_soft = lambda: True
    coord._set_fcm_status(FcmStatus.CONNECTED)
    # No debounced stats writer: it would outlive the test as a pending task.
    coord._schedule_stats_persist = lambda: None
    return coord


async def _poll(coord: Any, api: _DummyAPI, rows: list[dict[str, Any]]) -> None:
    """Run one cycle that really fetches ``rows``."""

    api.device_list = rows
    calls = api.list_calls
    coord.request_device_list_refresh(reason="test", schedule_refresh=False)
    await coord._async_update_data()
    assert api.list_calls == calls + 1


@pytest.mark.asyncio
async def test_the_latest_list_decides(list_api: _DummyAPI) -> None:
    """A change is taken over, and a list without the information clears it."""

    coord = _poll_coordinator()
    assert coord.get_device_ownership("dev-1") is None  # restart: before a list

    await _poll(coord, list_api, _api_rows(_device(*_OWN_ONLY)))
    assert coord.get_device_ownership("dev-1") == _OWN

    await _poll(coord, list_api, _api_rows(_device(*_SHARED_IN)))
    assert coord.get_device_ownership("dev-1") == _SHARED

    await _poll(coord, list_api, _api_rows(_device()))
    assert coord.get_device_ownership("dev-1") is None

    # The reduced rows ``api.py`` builds from ``get_canonic_ids`` carry no key.
    await _poll(coord, list_api, _api_rows(_device(*_OWN_ONLY)))
    assert coord.get_device_ownership("dev-1") == _OWN
    await _poll(coord, list_api, [{"id": "dev-1", "name": "Tracker"}])
    assert coord.get_device_ownership("dev-1") is None


@pytest.mark.asyncio
async def test_an_accepted_empty_list_clears_it(list_api: _DummyAPI) -> None:
    """The poll defers one empty list; the second one says nothing any more.

    The sensor stays available across both: an empty list leaves the visible
    devices of a subentry as they are, so an old value would be shown.
    """

    coord = _poll_coordinator()
    entity = _entity(coord)
    await _poll(coord, list_api, _api_rows(_device(*_OWN_ONLY)))
    calls = list_api.list_calls
    await coord._async_update_data()  # a cycle on the kept list, without a fetch
    assert list_api.list_calls == calls
    assert (entity.available, entity.native_value) == (True, _OWN)

    await _poll(coord, list_api, [])
    assert (entity.available, entity.native_value) == (True, _OWN)
    await _poll(coord, list_api, [])
    assert (entity.available, entity.native_value) == (True, None)

    await _poll(coord, list_api, _api_rows(_device(*_SHARED_IN)))
    assert entity.native_value == _SHARED


def test_ownership_is_not_preserved_metadata() -> None:
    """Both key sets would bring an old owner back when a new answer is missing."""

    assert "ownership" not in _METADATA_KEYS
    assert "ownership" not in _PERSISTED_METADATA_KEYS


@pytest.mark.asyncio
async def test_a_device_missing_from_the_list_has_none(list_api: _DummyAPI) -> None:
    """A subentry that stores the device keeps it visible without a list row."""

    coord = _poll_coordinator()
    coord.config_entry.subentries = MappingProxyType(
        {
            "tracker-subentry": SimpleNamespace(
                subentry_id="tracker-subentry",
                subentry_type="tracker",
                title="Trackers",
                data={
                    "group_key": TRACKER_SUBENTRY_KEY,
                    "visible_device_ids": ["dev-1", "dev-2"],
                },
            )
        }
    )
    listed = _entity(coord)
    missing = _entity(coord, {"id": "dev-2", "name": "Tracker 2"})
    rows = _api_rows(_device(*_OWN_ONLY), _device(*_SHARED_IN, canonic_id="dev-2"))

    await _poll(coord, list_api, rows)
    assert (listed.native_value, missing.native_value) == (_OWN, _SHARED)
    await _poll(coord, list_api, rows[:1])
    assert (listed.available, listed.native_value) == (True, _OWN)
    assert (missing.available, missing.native_value) == (True, None)


@pytest.mark.asyncio
async def test_a_location_answer_does_not_touch_it(list_api: _DummyAPI) -> None:
    """A locate answer says nothing about the owner, with or without the key."""

    coord = _poll_coordinator()
    coord._is_on_hass_loop = lambda: True
    await _poll(coord, list_api, _api_rows(_device(*_SHARED_IN)))

    now = float(int(time.time()))
    answer = {"latitude": 45.0, "longitude": -30.0, "accuracy": 12.0}
    coord.update_device_cache("dev-1", {**answer, "last_seen": now - 60})
    assert coord.get_device_ownership("dev-1") == _SHARED
    coord.update_device_cache("dev-1", {**answer, "last_seen": now, "ownership": None})
    assert coord.get_device_ownership("dev-1") == _SHARED
    assert coord.get_device_location_data("dev-1")["last_seen"] == now


@pytest.mark.asyncio
async def test_unknown_devices_and_foreign_values_are_none(
    list_api: _DummyAPI,
) -> None:
    coord = _poll_coordinator()
    await _poll(
        coord, list_api, [{"id": "dev-1", "name": "T", "ownership": _MAIL_OWNER}]
    )
    assert coord.get_device_ownership("dev-1") is None
    assert coord.get_device_ownership("dev-unknown") is None
    coord._device_caps["dev-1"] = None
    assert coord.get_device_ownership("dev-1") is None


# ---------------------------------------------------------------------------
# The entity
# ---------------------------------------------------------------------------


class _EntityCoordinator:
    """What the sensor asks of a coordinator."""

    def __init__(self, ownership: Any) -> None:
        self.ownership = ownership
        self.asked: list[str] = []
        self.hass = SimpleNamespace()
        self.config_entry = make_config_entry(entry_id="entry-ownership")
        self.data: list[dict[str, Any]] = []
        self.last_update_success = True
        self.visible = True

    def async_add_listener(self, *_args: Any) -> Callable[[], None]:
        return lambda: None

    def is_device_visible_in_subentry(self, _key: str, _device_id: str) -> bool:
        return self.visible

    def get_device_ownership(self, device_id: str) -> Any:
        self.asked.append(device_id)
        return self.ownership


def _entity(coordinator: Any, device: dict[str, Any] | None = None) -> Any:
    return sensor.GoogleFindMyOwnershipSensor(
        coordinator,
        device if device is not None else {"id": "dev-1", "name": "Tracker"},
        subentry_key=TRACKER_SUBENTRY_KEY,
        subentry_identifier="tracker-subentry",
    )


@pytest.mark.parametrize("value", [_OWN, _SHARED, None])
def test_sensor_shows_what_the_coordinator_knows(value: str | None) -> None:
    coordinator = _EntityCoordinator(value)
    assert _entity(coordinator).native_value == value
    assert coordinator.asked == ["dev-1"]


def test_sensor_follows_a_later_change() -> None:
    coordinator = _EntityCoordinator(_OWN)
    entity = _entity(coordinator)
    assert entity.native_value == _OWN
    coordinator.ownership = None
    assert entity.native_value is None


def test_sensor_is_unknown_without_id_accessor_or_known_value() -> None:
    coordinator = _EntityCoordinator(_MAIL_OWNER)
    entity = _entity(coordinator)
    assert entity.native_value is None  # nothing but the two states gets through

    coordinator.get_device_ownership = _OWN
    assert entity.native_value is None

    coordinator.get_device_ownership = lambda _device_id: _OWN
    assert entity.native_value == _OWN
    entity._device_id = None
    assert entity.native_value is None
    assert entity.available is False


def test_sensor_contract() -> None:
    """ENUM with two options, diagnostic, enabled, own unique id, no attributes."""

    from homeassistant.components.sensor import SensorDeviceClass
    from homeassistant.helpers.entity import EntityCategory

    entity = _entity(_EntityCoordinator(_OWN))
    description = entity.entity_description
    assert description.key == description.translation_key == "ownership"
    assert description.device_class == SensorDeviceClass.ENUM
    assert list(description.options) == [_OWN, _SHARED]
    assert description.entity_category == EntityCategory.DIAGNOSTIC
    assert entity._attr_entity_registry_enabled_default is True
    assert entity._attr_has_entity_name is True
    assert (
        entity.unique_id == f"{DOMAIN}_entry-ownership_tracker-subentry_dev-1_ownership"
    )
    assert not getattr(entity, "extra_state_attributes", None)


def test_availability_follows_the_device() -> None:
    coordinator = _EntityCoordinator(None)
    entity = _entity(coordinator)
    assert entity.available is True  # "unknown" is a state, not an outage
    coordinator.visible = False
    assert entity.available is False
    coordinator.visible = True
    coordinator.last_update_success = False
    assert entity.available is False


def test_coordinator_update_writes_once_and_syncs_the_label() -> None:
    coordinator = _EntityCoordinator(_OWN)
    entity = _entity(coordinator)
    writes: list[None] = []
    renames: list[str] = []
    labels: list[str] = []
    entity.async_write_ha_state = lambda: writes.append(None)
    entity.maybe_update_device_registry_name = renames.append
    entity.refresh_device_label_from_coordinator = lambda **kwargs: labels.append(
        kwargs["log_prefix"]
    )

    entity._handle_coordinator_update()
    assert (len(writes), renames, labels) == (1, ["Tracker"], ["Ownership"])

    entity._device = {"id": "dev-1"}
    entity._handle_coordinator_update()
    assert (len(writes), renames) == (2, ["Tracker"])

    coordinator.visible = False
    entity._handle_coordinator_update()
    assert (len(writes), labels) == (3, ["Ownership", "Ownership"])


@pytest.mark.asyncio
async def test_every_device_gets_the_sensor_also_without_information() -> None:
    """A phone without the information shows ``unknown`` instead of nothing."""

    from custom_components.googlefindmy.coordinator import GoogleFindMyCoordinator

    class _SetupCoordinator(_EntityCoordinator, GoogleFindMyCoordinator):
        def stable_subentry_identifier(
            self, *, key: str | None = None, feature: str | None = None
        ) -> str:
            return "tracker-subentry" if key == TRACKER_SUBENTRY_KEY else "service"

        def get_subentry_metadata(
            self, *, key: str | None = None, feature: str | None = None
        ) -> Any:
            fallback = (
                SERVICE_SUBENTRY_KEY
                if feature == "binary_sensor"
                else TRACKER_SUBENTRY_KEY
            )
            return SimpleNamespace(key=key or fallback)

        def get_subentry_snapshot(
            self, _key: str | None = None, **_kwargs: Any
        ) -> list[dict[str, Any]]:
            return [
                {"id": "tag-1", "name": "Tag"},
                {"id": "aphone-1", "name": "Phone", "locate_route": "phone"},
            ]

        def get_device_ownership(self, device_id: str) -> str | None:
            return _OWN if device_id == "tag-1" else None

    coordinator = _SetupCoordinator(None)
    added: list[Any] = []

    def _add(entities: Iterable[Any], *_args: Any, **_kwargs: Any) -> None:
        added.extend(entities)

    entry = make_config_entry(
        entry_id="entry-ownership",
        runtime_data=coordinator,
        async_on_unload=lambda _callback: None,
    )
    await sensor.async_setup_entry(SimpleNamespace(), entry, _add)
    values = {
        entity.unique_id: entity.native_value
        for entity in added
        if isinstance(entity, sensor.GoogleFindMyOwnershipSensor)
    }
    prefix = f"{DOMAIN}_entry-ownership_tracker-subentry"
    assert values == {
        f"{prefix}_tag-1_ownership": _OWN,
        f"{prefix}_aphone-1_ownership": None,
    }


# ---------------------------------------------------------------------------
# Texts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", _LANGUAGE_FILES, ids=lambda p: p.name)
def test_every_language_names_the_sensor_and_both_states(path: Path) -> None:
    entry = json.loads(path.read_text(encoding="utf-8"))["entity"]["sensor"][
        "ownership"
    ]
    assert entry["name"].strip()
    assert set(entry["state"]) == {_OWN, _SHARED}
    assert all(text.strip() for text in entry["state"].values())
    assert entry["state"][_OWN] != entry["state"][_SHARED]


def test_all_language_files_are_checked() -> None:
    assert len(_LANGUAGE_FILES) == 11


def test_both_states_have_an_icon() -> None:
    icons = json.loads((_ROOT / "icons.json").read_text(encoding="utf-8"))
    entry = icons["entity"]["sensor"]["ownership"]
    assert entry["default"].startswith("mdi:")
    assert set(entry["state"]) == {_OWN, _SHARED}
