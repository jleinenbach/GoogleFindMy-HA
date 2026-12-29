# custom_components/googlefindmy/ha_ble.py
"""Presence of a tracker that Home Assistant's own Bluetooth hears (``HA_BLE``)."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, NamedTuple

from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import DATA_HA_BLE_SIGHTINGS, DOMAIN
from .eid_resolver import EIDMatch, _observation_clock
from .FMDNCrypto.eid_generator import ROTATION_PERIOD
from .ha_typing import callback

if TYPE_CHECKING:
    from collections.abc import Iterable

    from homeassistant.components.bluetooth import BluetoothServiceInfoBleak

# HA's own fallback for a non-connectable device. Shorter would flap: HA drops an
# address after its learned interval, measured at 42 s without a signal.
HA_BLE_HOLD_S = 900.0
# How long an address stands in for a resolved EID, longer than the longest known
# EID rotation (3600 s). Every resolved advertisement renews it, so a tracker in
# protection mode, which keeps its address for a day, stays in range as well.
HA_BLE_ADDRESS_TRUST_S = 4 * ROTATION_PERIOD


class Sighting(NamedTuple):
    """Last advertisement of a tracker in range.

    Age and order come from ``mono``, so a changed system clock neither ends nor
    revives a sighting. ``wall`` is for display and for comparing with Google.
    """

    mono: float
    wall: float
    area: str | None

    def is_fresh(self) -> bool:
        """Return True while the tracker counts as in range."""
        return time.monotonic() - self.mono <= HA_BLE_HOLD_S


def ha_ble_signal(canonical_id: str) -> str:
    """Dispatcher signal sent when a tracker comes into range."""
    return f"{DOMAIN}_ha_ble_{canonical_id}"


def _scanner_area(hass: HomeAssistant, source: str) -> str | None:
    """Return the area of the Bluetooth scanner ``source``, if it has one."""
    entry = hass.config_entries.async_entry_for_domain_unique_id("bluetooth", source)
    if entry is None:
        return None
    for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id):
        if device.area_id and (
            area := ar.async_get(hass).async_get_area(device.area_id)
        ):
            return str(area.name)
    return None


class HaBleSightings:
    """Last address and last signal per tracker (cf. HA's ``private_ble_device``).

    A static EID (``EIDMatch.static_eid``, DIY firmware) is never a sighting:
    whoever records it once can replay it and keep the tracker "home" for good.
    A rotating EID stops resolving some hours after its recording, and
    ``HA_BLE_ADDRESS_TRUST_S`` keeps the address of a replay from outliving that.
    Neither stops somebody who relays the live signal.
    """

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._seen: dict[str, tuple[str, float, Sighting]] = {}

    @callback
    def async_note(
        self, matches: Iterable[EIDMatch], info: BluetoothServiceInfoBleak
    ) -> None:
        """Remember the trackers an advertisement resolved to."""
        for match in matches:
            key = match.canonical_id
            if match.static_eid or not key:
                continue
            sighting = self._sighting(info)
            # Not ``async_current``: HA has already filed ``info`` in its history.
            previous = self._seen[key][2] if key in self._seen else None
            if previous is not None and previous.mono > sighting.mono:
                continue  # history replay in dict order
            self._seen[key] = (info.address, sighting.mono, sighting)
            if previous is None or not previous.is_fresh():
                async_dispatcher_send(self._hass, ha_ble_signal(key))

    @callback
    def async_current(self, canonical_id: str) -> Sighting | None:
        """Return the last sighting, renewed from HA's advertisement history."""
        # Lazy, so the integration loads without Bluetooth. No file access here:
        # a sighting exists only once the scanner has loaded the module.
        from homeassistant.components.bluetooth import (  # noqa: PLC0415
            async_last_service_info,
        )

        known = self._seen.get(canonical_id)
        if known is None:
            return None
        address, resolved, sighting = known
        info = async_last_service_info(self._hass, address, False)
        if info is not None:
            heard = self._sighting(info)
            if sighting.mono < heard.mono <= resolved + HA_BLE_ADDRESS_TRUST_S:
                sighting = heard
                self._seen[canonical_id] = (address, resolved, sighting)
        return sighting

    def _sighting(self, info: BluetoothServiceInfoBleak) -> Sighting:
        clock = _observation_clock(info.time)
        return Sighting(
            clock.monotonic, clock.wall, _scanner_area(self._hass, info.source)
        )


@callback
def async_current_sighting(hass: HomeAssistant, canonical_id: str) -> Sighting | None:
    """Return the last sighting of a tracker, None without Bluetooth."""
    sightings = (
        (getattr(hass, "data", None) or {}).get(DOMAIN, {}).get(DATA_HA_BLE_SIGHTINGS)
    )
    if isinstance(sightings, HaBleSightings):
        return sightings.async_current(canonical_id)
    return None
