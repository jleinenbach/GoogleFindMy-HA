# custom_components/googlefindmy/ha_ble.py
"""Presence of a tracker that Home Assistant's own Bluetooth hears (``HA_BLE``)."""

from __future__ import annotations

import math
import time
from collections import Counter, defaultdict, deque
from datetime import datetime, timedelta
from statistics import fmean, median
from typing import TYPE_CHECKING, NamedTuple

from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval

from .const import DATA_HA_BLE_SIGHTINGS, DOMAIN
from .eid_resolver import EIDMatch, _observation_clock
from .FMDNCrypto.eid_generator import ROTATION_PERIOD
from .ha_typing import callback

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from bleak.backends.scanner import AdvertisementData
    from homeassistant.components.bluetooth import BluetoothServiceInfoBleak

# HA's own fallback for a non-connectable device. Shorter would flap: HA drops an
# address after its learned interval, measured at 42 s without a signal.
HA_BLE_HOLD_S = 900.0
# How long an address stands in for a resolved EID, longer than the longest known
# EID rotation (3600 s). Every resolved advertisement renews it, so a tracker in
# protection mode, which keeps its address for a day, stays in range as well.
HA_BLE_ADDRESS_TRUST_S = 4 * ROTATION_PERIOD
# HA calls back only for changed data, so the signal strengths are polled.
ROOM_SAMPLE_INTERVAL = timedelta(seconds=10)
ROOM_WINDOW_S = 300.0
ROOM_MIN_VALUES = 3
# Lead in dB over the shown room and how long it must last, in seconds: the smaller
# the lead, the longer. The last rule corrects a first choice between close rooms.
ROOM_RULES = ((13.0, 60.0), (6.0, 420.0), (3.0, 1800.0))
# A floor is as strong as the mean of its two best rooms: a single receiver, for
# example at an open stairwell, can hear a tracker on another floor very well.
FLOOR_ROOMS = 2
# Lead in dB from which a floor rules the rooms of another one out.
FLOOR_LEAD_DB = 8.0
# A room more than this much stronger than the best one of the leading floor keeps
# its floor in the choice.
FLOOR_NEAR_DB = 6.0
# The floor of the shown room rules others out this much more easily, so that a
# tracker at rest does not change floors whenever a median crosses a limit.
FLOOR_STAY_DB = 3.0
# Stands for a room whose receiver does not hear the tracker, in dBm.
_SILENT_RSSI = -105.0
# What Bluetooth stacks report when they have no signal strength.
_NO_RSSI = -127


class RoomVote:
    """Room of one tracker, from the median signal strength per receiver.

    The receiver HA took the last packet from is no location: HA hands a tracker
    over after a short silence, also to a much weaker receiver.
    """

    def __init__(self) -> None:
        self.room: str | None = None
        self._first: float | None = None
        self._newest: dict[tuple[str, str], AdvertisementData] = {}
        self._values: defaultdict[tuple[str, str], deque[tuple[float, int]]] = (
            defaultdict(deque)
        )
        self._leads: list[dict[str, float]] = [{} for _ in ROOM_RULES]
        self._updated = -math.inf

    def update(
        self,
        now: float,
        heard: Iterable[tuple[str, str, AdvertisementData]],
        floors: Mapping[str, str],
    ) -> bool:
        """Add ``(room, receiver, packet)`` and return True if the room changed.

        ``floors`` holds the floor of every room with a connected receiver, also
        of those that do not hear the tracker.
        """
        if now - self._updated > ROOM_WINDOW_S:
            # Out of range in between, so no room has led all the time.
            self._leads = [{} for _ in ROOM_RULES]
        self._updated = now
        for room, source, packet in heard:
            key = (room, source)
            known = self._newest.get(key)
            self._newest[key] = packet
            # The first packet of a receiver may be old, an unchanged one is.
            if known is None or known is packet or packet.rssi == _NO_RSSI:
                continue
            self._values[key].append((now, packet.rssi))
            if self._first is None:
                self._first = now
        for values in self._values.values():
            while values and values[0][0] <= now - ROOM_WINDOW_S:
                values.popleft()
        scores = self._scores(ROOM_MIN_VALUES)
        if self.room is None:
            if self._first is None or now - self._first < ROOM_WINDOW_S:
                return False
        # Too few packets for a median: in the shown room they still count, and
        # without it (first choice, or it went silent) any room is better than none.
        single = self._scores(1)
        if self.room in single:
            scores.setdefault(self.room, single[self.room])
        else:
            scores = scores or single
        # A room heard too rarely for a median is not silent, and a single loud
        # value is no lead: a floor is out only if it is with and without them.
        stay = floors.get(self.room or "")
        gone = _ruled_out_floors(scores, floors, stay)
        gone &= _ruled_out_floors(single, floors, stay)
        scores = {
            room: score
            for room, score in scores.items()
            if floors.get(room) not in gone
        }
        best = max(scores, key=scores.__getitem__, default=None)
        # A shown room that is ruled out is missing, so the first rule applies.
        if self.room is not None and not self._leads_long(best, scores, now):
            return False
        self.room = best
        self._leads = [{} for _ in ROOM_RULES]
        return best is not None

    def _scores(self, minimum: int) -> dict[str, float]:
        """Return the median of the best receiver per room."""
        scores: dict[str, float] = {}
        for (room, _source), values in self._values.items():
            if len(values) >= minimum:
                score = median(rssi for _, rssi in values)
                scores[room] = max(score, scores.get(room, -math.inf))
        return scores

    def _leads_long(
        self, best: str | None, scores: dict[str, float], now: float
    ) -> bool:
        """Return True if ``best`` has led the shown room for long enough.

        Every room has its own clock, so two close rooms that take turns as the
        strongest do not keep a tracker in the room it left.
        """
        shown = scores.get(self.room or "", -math.inf)
        self._leads = [
            # A room that lost its lead is missing here and starts afresh.
            {
                room: since.get(room, now)
                for room, score in scores.items()
                if score - shown > margin
            }
            for since, (margin, _) in zip(self._leads, ROOM_RULES, strict=True)
        ]
        return any(
            now - since.get(best or "", now) >= hold
            for since, (_, hold) in zip(self._leads, ROOM_RULES, strict=True)
        )


def _ruled_out_floors(
    scores: Mapping[str, float], floors: Mapping[str, str], stay: str | None
) -> set[str]:
    """Return the floors that another one clearly leads, ``stay`` more easily.

    A floor with a single room that could hear the tracker is not compared: the
    rules for single rooms say all there is to say about it.
    """
    rooms = Counter(floors.values())
    heard: defaultdict[str, list[float]] = defaultdict(list)
    for room, score in sorted(scores.items(), key=lambda item: -item[1]):
        if room in floors and rooms[floors[room]] >= FLOOR_ROOMS:
            heard[floors[room]].append(score)

    def leads(floor: str, other: str) -> bool:
        lead = _floor_score(heard[floor]) - _floor_score(heard[other])
        nearer = heard[other][0] - heard[floor][0]
        slack = FLOOR_STAY_DB if floor == stay else 0.0
        return lead >= FLOOR_LEAD_DB - slack and nearer <= FLOOR_NEAR_DB + slack

    led = {floor for floor in heard if any(leads(other, floor) for other in heard)}
    # A floor that is led itself does not rule out a third one.
    return {
        floor
        for floor in led
        if any(leads(other, floor) for other in heard.keys() - led)
    }


def _floor_score(strongest_first: list[float]) -> float:
    """Return the mean of the best rooms of a floor, silent ones included."""
    return fmean((strongest_first + [_SILENT_RSSI] * FLOOR_ROOMS)[:FLOOR_ROOMS])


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
    """Dispatcher signal sent when a tracker comes into range or changes rooms."""
    return f"{DOMAIN}_ha_ble_{canonical_id}"


def _scanner_area(hass: HomeAssistant, source: str) -> ar.AreaEntry | None:
    """Return the area of the Bluetooth scanner ``source``, if it has one."""
    entry = hass.config_entries.async_entry_for_domain_unique_id("bluetooth", source)
    if entry is None:
        return None
    for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id):
        if device.area_id and (
            area := ar.async_get(hass).async_get_area(device.area_id)
        ):
            return area
    return None


def _connected_scanner_areas(hass: HomeAssistant) -> dict[str, ar.AreaEntry]:
    """Return the area of every connected Bluetooth scanner that has one.

    ``async_current_scanners`` would be shorter, but Home Assistant 2025.9 lacks it.
    """
    from homeassistant.components.bluetooth import (  # noqa: PLC0415
        async_scanner_by_source,
    )

    return {
        source: area
        for entry in hass.config_entries.async_entries("bluetooth")
        if (source := entry.unique_id)
        and async_scanner_by_source(hass, source) is not None
        and (area := _scanner_area(hass, source)) is not None
    }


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
        self._rooms: defaultdict[str, RoomVote] = defaultdict(RoomVote)
        self._unsub: CALLBACK_TYPE | None = None

    @callback
    def async_start(self) -> None:
        """Start to poll the signal strengths, once."""
        if self._unsub is None:
            self._unsub = async_track_time_interval(
                self._hass,
                self.async_sample,
                ROOM_SAMPLE_INTERVAL,
                name=f"{DOMAIN} room of heard trackers",
                cancel_on_shutdown=True,
            )

    @callback
    def async_stop(self) -> None:
        """Stop polling."""
        if self._unsub is not None:
            self._unsub()
            self._unsub = None

    @callback
    def async_sample(self, _now: datetime) -> None:
        """Let every receiver of every tracker in range vote for its room."""
        from homeassistant.components.bluetooth import (  # noqa: PLC0415
            async_scanner_devices_by_address,
        )

        fresh = [
            key
            for key in self._seen
            if (sighting := self.async_current(key)) and sighting.is_fresh()
        ]
        if not fresh:
            return
        now = time.monotonic()
        areas = _connected_scanner_areas(self._hass)
        floors = {area.name: area.floor_id for area in areas.values() if area.floor_id}
        for key in fresh:
            heard = [
                (areas[source].name, source, device.advertisement)
                for device in async_scanner_devices_by_address(
                    self._hass, self._seen[key][0], False
                )
                if (source := device.scanner.source) in areas
            ]
            if self._rooms[key].update(now, heard, floors):
                async_dispatcher_send(self._hass, ha_ble_signal(key))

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
        return sighting._replace(area=self._rooms[canonical_id].room)

    def _sighting(self, info: BluetoothServiceInfoBleak) -> Sighting:
        clock = _observation_clock(info.time)
        return Sighting(clock.monotonic, clock.wall, None)


@callback
def async_current_sighting(hass: HomeAssistant, canonical_id: str) -> Sighting | None:
    """Return the last sighting of a tracker, None without Bluetooth."""
    sightings = (
        (getattr(hass, "data", None) or {}).get(DOMAIN, {}).get(DATA_HA_BLE_SIGHTINGS)
    )
    if isinstance(sightings, HaBleSightings):
        return sightings.async_current(canonical_id)
    return None
