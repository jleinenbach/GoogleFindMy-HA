# tests/test_decoder_hidden_phone_warning.py
"""A phone that gets no row although the phone key is loaded raises a WARNING.

With a per-entry ``phone_id_for`` callable the decoder can show an Android phone that
Google lists without a canonical ID. A phone that still yields no row was dropped with
a DEBUG line only, so the user never learned that a device is missing
(BSkando/GoogleFindMy-HA#264). These tests pin the WARNING for that case: a count,
once per account and count, never a name or an ID, and only from the main poll.

Which of the shapes below Google really sends is not known; they are the ones the
decoder cannot turn into a row. All IDs are invented.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.googlefindmy.api import GoogleFindMyAPI
from custom_components.googlefindmy.const import PHONE_ID_PREFIX
from custom_components.googlefindmy.ProtoDecoders import DeviceUpdate_pb2, decoder

_ANDROID_ID = 1_234_567_890_123_456_789
_DIRECT_ID = "direct-canonic-id"
_SECOND_ID = "second-canonic-id"

_HIDDEN = "Android phone(s)"
_DROPPED = "without a canonical ID are not shown"


@pytest.fixture(autouse=True)
def _reset_decoder_state() -> None:
    """Clear the process-wide guards, so every test is order-independent."""
    decoder._reset_canonicless_warning_state()


def _device(
    name: str, id_type: int = DeviceUpdate_pb2.IDENTIFIER_ANDROID
) -> DeviceUpdate_pb2.DeviceMetadata:
    device = DeviceUpdate_pb2.DeviceMetadata()
    device.userDefinedDeviceName = name
    device.identifierInformation.type = id_type
    return device


def _no_android_id(name: str) -> DeviceUpdate_pb2.DeviceMetadata:
    """Return a phone without any ID."""
    return _device(name)


def _direct_id_only(name: str) -> DeviceUpdate_pb2.DeviceMetadata:
    """Return a phone whose canonical ID sits in the generic branch."""
    device = _device(name)
    device.identifierInformation.phoneInformation.phoneInformationField1 = _ANDROID_ID
    device.identifierInformation.canonicIds.canonicId.add().id = _DIRECT_ID
    return device


def _blank_first_id(name: str) -> DeviceUpdate_pb2.DeviceMetadata:
    """Return a phone whose first canonical ID is blank and whose second is not."""
    device = _device(name)
    phone = device.identifierInformation.phoneInformation
    phone.phoneInformationField1 = _ANDROID_ID
    phone.canonicIds.canonicId.add().id = ""
    phone.canonicIds.canonicId.add().id = _SECOND_ID
    return device


def _shown_phone(name: str) -> DeviceUpdate_pb2.DeviceMetadata:
    """Return a phone without a canonical ID that the Android ID makes visible."""
    device = _device(name)
    device.identifierInformation.phoneInformation.phoneInformationField1 = _ANDROID_ID
    return device


def _tracker() -> DeviceUpdate_pb2.DeviceMetadata:
    """Return a tracker with a canonical ID, which always gets a row."""
    device = _device("Tag", DeviceUpdate_pb2.IDENTIFIER_SPOT)
    device.identifierInformation.canonicIds.canonicId.add().id = "tag-canonic-id"
    return device


def _poll(
    *devices: DeviceUpdate_pb2.DeviceMetadata,
    entry_id: str = "entry-a",
    main: bool = True,
    key: bool = True,
) -> list[dict[str, Any]]:
    """Decode one device list the way ``api.py`` does and return the rows."""
    listing = DeviceUpdate_pb2.DevicesList()
    for device in devices:
        listing.deviceMetadata.add().CopyFrom(device)
    return decoder.get_devices_with_location(
        listing,
        cache=SimpleNamespace(entry_id=entry_id),  # type: ignore[arg-type]
        emit_canonicless_diagnostics=main,
        phone_id_for=(lambda _android_id: f"{PHONE_ID_PREFIX}shown") if key else None,
    )


def _take(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Return the WARNING texts since the last call and forget them."""
    records = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert all(r.levelno == logging.WARNING for r in records)
    caplog.clear()
    return [r.getMessage() for r in records]


@pytest.mark.parametrize("build", [_no_android_id, _direct_id_only, _blank_first_id])
def test_hidden_phone_warns_once_with_count(
    build: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Every shape without a row warns once, and the line it asks for exists."""
    caplog.set_level(logging.DEBUG)
    rows = _poll(build("Phone A"), build("Phone B"), _tracker())
    assert [row["name"] for row in rows] == ["Tag"]
    debug = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]
    for name in ("Phone A", "Phone B"):
        assert len([t for t in debug if f"'{name}' IDENTIFIER STRUCTURE: " in t]) == 1
        # The per-phone line asks for the same report instead of excluding phones.
        (hint,) = [t for t in debug if t.startswith(f"Android phone '{name}'")]
        assert "open an issue" in hint
    assert not [t for t in debug if "not a phone or tablet" in t]
    (warning,) = _take(caplog)
    assert warning.startswith(f"2 {_HIDDEN}")

    _poll(build("Phone A"), build("Phone B"), _tracker())
    assert _take(caplog) == []


@pytest.mark.parametrize(
    ("build", "beside_tracker", "shown", "warns"),
    [
        (_blank_first_id, False, ["Phone A"], False),
        (_blank_first_id, True, ["Tag"], True),
        (_direct_id_only, False, [], True),
        (_no_android_id, False, [], True),
    ],
)
def test_warning_matches_what_the_api_shows(
    build: Any,
    beside_tracker: bool,
    shown: list[str],
    warns: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The API shows a later ID when the decoder has no row: no WARNING then."""
    listing = DeviceUpdate_pb2.DevicesList()
    listing.deviceMetadata.add().CopyFrom(build("Phone A"))
    if beside_tracker:
        listing.deviceMetadata.add().CopyFrom(_tracker())
    api = GoogleFindMyAPI(cache=SimpleNamespace(entry_id="entry-a"))  # type: ignore[arg-type]
    api._phone_id_key = bytes(32)

    rows = api._process_device_list_response(listing.SerializeToString().hex())

    assert [row["name"] for row in rows] == shown
    assert bool([t for t in _take(caplog) if _HIDDEN in t]) is warns


def test_unreadable_later_id_keeps_the_phone_visible() -> None:
    """Counting later IDs must not cost a phone its row for a usable first ID."""

    class _Unreadable:
        @property
        def id(self) -> str:
            raise ValueError("unreadable")

    device = SimpleNamespace(
        identifierInformation=SimpleNamespace(
            type=DeviceUpdate_pb2.IDENTIFIER_ANDROID,
            phoneInformation=SimpleNamespace(
                canonicIds=SimpleNamespace(
                    canonicId=[SimpleNamespace(id="first-id"), _Unreadable()]
                )
            ),
        ),
        userDefinedDeviceName="Phone A",
        imageInformation=SimpleNamespace(url=""),
        HasField=lambda _name: False,
        ListFields=lambda: [],
    )
    rows = decoder.get_devices_with_location(
        SimpleNamespace(deviceMetadata=[device]),  # type: ignore[arg-type]
        emit_canonicless_diagnostics=True,
        phone_id_for=lambda _android_id: f"{PHONE_ID_PREFIX}shown",
    )
    assert [row["id"] for row in rows] == ["first-id"]


def test_failing_row_id_warns(caplog: pytest.LogCaptureFixture) -> None:
    """A phone whose row ID cannot be built is missing too."""

    def fail(_android_id: int) -> str:
        raise ValueError("no id")

    listing = DeviceUpdate_pb2.DevicesList()
    listing.deviceMetadata.add().CopyFrom(_shown_phone("Phone A"))
    rows = decoder.get_devices_with_location(
        listing, emit_canonicless_diagnostics=True, phone_id_for=fail
    )
    assert rows == []
    (warning,) = _take(caplog)
    assert warning.startswith(f"1 {_HIDDEN}")


def test_changed_count_warns_again(caplog: pytest.LogCaptureFixture) -> None:
    """A count that rises, or falls back to an earlier value, is reported again."""
    one = [_no_android_id("Phone A")]
    two = [*one, _no_android_id("Phone B")]
    counts = []
    for devices in (one, two, one):
        _poll(*devices)
        (warning,) = _take(caplog)
        counts.append(warning.split(" ", 1)[0])
    assert counts == ["1", "2", "1"]


def test_recovery_rearms(caplog: pytest.LogCaptureFixture) -> None:
    """A phone that is hidden again after a list without one is reported again."""
    _poll(_no_android_id("Phone A"))
    assert len(_take(caplog)) == 1
    _poll()
    assert _take(caplog) == []
    _poll(_no_android_id("Phone A"))
    assert len(_take(caplog)) == 1


def test_accounts_are_independent(caplog: pytest.LogCaptureFixture) -> None:
    """Two accounts with the same count do not silence each other."""
    for entry_id in ("entry-a", "entry-b"):
        _poll(_no_android_id("Phone A"), entry_id=entry_id)
        assert len(_take(caplog)) == 1


def test_reset_rearms(caplog: pytest.LogCaptureFixture) -> None:
    """Unloading one account re-arms that one; the full reset re-arms all."""

    def warned() -> list[bool]:
        result = []
        for entry_id in ("entry-a", "entry-b"):
            _poll(_no_android_id("Phone A"), entry_id=entry_id)
            result.append(bool(_take(caplog)))
        return result

    assert warned() == [True, True]
    decoder._reset_canonicless_warning_state("entry-a")
    assert warned() == [True, False]
    decoder._reset_canonicless_warning_state()
    assert warned() == [True, True]


def test_probe_is_silent_and_keeps_state(caplog: pytest.LogCaptureFixture) -> None:
    """The capability probe neither warns nor touches the guard of the main poll."""
    phone = _no_android_id("Phone A")
    _poll(phone, main=False)
    assert _take(caplog) == []
    _poll(phone)
    assert len(_take(caplog)) == 1
    _poll(main=False)
    _poll(phone)
    assert _take(caplog) == []


def test_without_key_is_silent(caplog: pytest.LogCaptureFixture) -> None:
    """Before the phone key is loaded no phone can have a row, so nothing is wrong."""
    _poll(_no_android_id("Phone A"), key=False)
    assert _take(caplog) == []


def test_previously_visible_phone_warns_old_then_new(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A phone that just vanished keeps the existing WARNING, the new one follows."""
    assert len(_poll(_shown_phone("Phone A"))) == 1
    assert _take(caplog) == []

    _poll(_no_android_id("Phone A"))
    (first,) = _take(caplog)
    assert _DROPPED in first
    assert _HIDDEN not in first

    _poll(_no_android_id("Phone A"))
    (second,) = _take(caplog)
    assert second.startswith(f"1 {_HIDDEN}")


def test_other_devices_do_not_warn(caplog: pytest.LogCaptureFixture) -> None:
    """Only a phone without a row counts, not other devices and not a shown phone."""
    accessory = _device("Buds", DeviceUpdate_pb2.IDENTIFIER_SPOT)
    foreign = _device("Watch", DeviceUpdate_pb2.IDENTIFIER_SPOT)
    foreign.identifierInformation.phoneInformation.phoneInformationField1 = _ANDROID_ID
    tracker = _device("Tag", DeviceUpdate_pb2.IDENTIFIER_SPOT)
    tracker.information.deviceRegistration.manufacturer = "Motorola"

    rows = _poll(_shown_phone("Phone A"), accessory, foreign, tracker)

    assert [row["name"] for row in rows] == ["Phone A"]
    assert not [text for text in _take(caplog) if _HIDDEN in text]


def test_tallies_stay_benign() -> None:
    """The drop stays benign: a ``warn`` drop would pause the stale-device removal."""
    _poll(_no_android_id("Phone A"))
    assert decoder.get_canonicless_counts("entry-a") == {
        "total": 1,
        "benign": 1,
        "warn": 0,
    }


def test_message_is_private_and_actionable(caplog: pytest.LogCaptureFixture) -> None:
    """The text names no device and says what to send."""
    _poll(_direct_id_only("Private Name"), _blank_first_id("Private Name"), _tracker())
    (warning,) = _take(caplog)
    for private in ("Private Name", str(_ANDROID_ID), _DIRECT_ID, _SECOND_ID):
        assert private not in warning
    for needed in (
        "custom_components.googlefindmy",
        "reload",
        "open an issue",
        "'IDENTIFIER STRUCTURE' line of each missing phone",
        "Replace the device name",
    ):
        assert needed in warning
    # The canonicless tests tell the two WARNINGs apart by this phrase.
    assert "canonical ID" not in warning
