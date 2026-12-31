from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.util import dt as dt_util

from custom_components.googlefindmy.button import (
    GoogleFindMyLocateButton,
    GoogleFindMyPlaySoundButton,
)
from custom_components.googlefindmy.const import (
    DOMAIN,
    SERVICE_LOCATE_DEVICE,
    SERVICE_PLAY_SOUND,
    SERVICE_SUBENTRY_KEY,
    TRACKER_SUBENTRY_KEY,
)
from tests.helpers.config_entries_stub import make_config_entry


@pytest.mark.asyncio
async def test_button_restores_last_pressed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Restoring last state populates ``last_pressed`` when available."""

    hass = SimpleNamespace(data={DOMAIN: {}}, services=SimpleNamespace(), loop=None)
    coordinator = SimpleNamespace(
        hass=hass,
        config_entry=make_config_entry(entry_id="entry-id"),
        is_device_visible_in_subentry=lambda *_args: True,
        is_ignored=lambda _dev_id: False,
        raise_if_locate_refused=lambda *_a, **_k: None,
        async_request_refresh=AsyncMock(),
    )
    button = GoogleFindMyLocateButton(
        coordinator,
        {"id": "device-1", "name": "Tracker"},
        "Tracker",
        subentry_key=TRACKER_SUBENTRY_KEY,
        subentry_identifier=f"{SERVICE_SUBENTRY_KEY}:tracker",
    )
    button.hass = hass
    button._handle_coordinator_update = lambda: None
    restored_state = SimpleNamespace(
        state="unknown", attributes={"last_press": "2025-01-02T03:04:05+00:00"}
    )
    monkeypatch.setattr(
        button, "async_get_last_state", AsyncMock(return_value=restored_state)
    )

    await button.async_added_to_hass()

    assert button._attr_last_pressed == datetime(
        2025, 1, 2, 3, 4, 5, tzinfo=dt_util.UTC
    )


@pytest.mark.asyncio
async def test_button_records_last_pressed_on_press() -> None:
    """Button presses update ``last_pressed`` so availability recovers cleanly."""

    service_call = AsyncMock()
    hass = SimpleNamespace(
        services=SimpleNamespace(async_call=service_call),
        data={DOMAIN: {}},
        loop=None,
    )
    coordinator = SimpleNamespace(
        hass=hass,
        config_entry=make_config_entry(entry_id="entry-id"),
        is_device_visible_in_subentry=lambda *_args: True,
        can_play_sound=lambda _dev_id: True,
        async_request_refresh=AsyncMock(),
    )
    button = GoogleFindMyPlaySoundButton(
        coordinator,
        {"id": "device-1", "name": "Tracker"},
        "Tracker",
        subentry_key=TRACKER_SUBENTRY_KEY,
        subentry_identifier=f"{SERVICE_SUBENTRY_KEY}:tracker",
    )
    button.hass = hass

    await button.async_press()

    assert button._attr_last_pressed is not None
    service_call.assert_awaited_once_with(
        DOMAIN,
        SERVICE_PLAY_SOUND,
        {"device_id": "device-1"},
        blocking=True,
        context=button._context,
    )


@pytest.mark.asyncio
async def test_locate_button_does_not_claim_success(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A locate that ended without an error is reported as ended, not as a success.

    The button waits for the action, but no error does not mean that a location
    arrived: a tracker out of range ends without one. Claiming success would be
    the same class of unbacked claim that made the Stop Sound button report a
    stop for a ring that kept playing (BSkando#195).
    """

    service_call = AsyncMock()
    hass = SimpleNamespace(
        services=SimpleNamespace(async_call=service_call),
        data={DOMAIN: {}},
        loop=None,
    )
    coordinator = SimpleNamespace(
        hass=hass,
        config_entry=make_config_entry(entry_id="entry-id"),
        is_device_visible_in_subentry=lambda *_args: True,
        is_ignored=lambda _dev_id: False,
        raise_if_locate_refused=lambda *_a, **_k: None,
        async_request_refresh=AsyncMock(),
    )
    button = GoogleFindMyLocateButton(
        coordinator,
        {"id": "device-1", "name": "Tracker"},
        "Tracker",
        subentry_key=TRACKER_SUBENTRY_KEY,
        subentry_identifier=f"{SERVICE_SUBENTRY_KEY}:tracker",
    )
    button.hass = hass

    with caplog.at_level("DEBUG", logger="custom_components.googlefindmy.button"):
        await button.async_press()

    service_call.assert_awaited_once_with(
        DOMAIN,
        SERVICE_LOCATE_DEVICE,
        {"device_id": "device-1", "origin": "button"},
        blocking=True,
        context=button._context,
    )
    assert "Successfully" not in caplog.text
    assert "Manual locate finished for Tracker" in caplog.text
