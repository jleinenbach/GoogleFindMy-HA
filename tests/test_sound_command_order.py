# tests/test_sound_command_order.py
"""Sound commands for one device leave in the order they were given.

A stop used to overtake a play whose request was still running: Google took the
stop first, the play second, and the device rang on (IRR-CA-SOUND-COMMAND-ORDER).
A play given after a held-back stop went out before it, for the same reason.

Every case runs inside ``asyncio.timeout``: without the order some of them would
wait forever for a request the test holds open. The ring clock is the fake one
of ``test_stop_waits_for_ring_start``; only the bound for a stop that waits for
an earlier play runs on the event loop's own clock, shortened per test.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Coroutine
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import MagicMock

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed

from custom_components.googlefindmy.const import (
    NOVA_REQUEST_TOTAL_TIMEOUT_S,
    STOP_SOUND_ORDER_WAIT_MAX_S,
    PlaySoundOutcome,
    PlaySoundResult,
    SoundDispatchOutcome,
    StopSoundOutcome,
)
from custom_components.googlefindmy.coordinator import locate as locate_module
from tests.test_phone_ring_paths import _PHONE
from tests.test_stop_waits_for_ring_start import (
    _DEV,
    _PUSH3_START,
    _V2,
    Harness,
    _harness,
    _settle,
)

_OTHER = "tracker-2"
_LIMIT_S = 5
_ROUTES = pytest.mark.parametrize("device_id", [_DEV, _PHONE], ids=["tracker", "phone"])


@dataclass
class Wire:
    """What left for Google, in order; numbered requests can be held open."""

    sent: list[str] = field(default_factory=list)
    targets: list[tuple[str, str]] = field(default_factory=list)
    hold_plays: set[int] = field(default_factory=set)
    hold_stops: set[int] = field(default_factory=set)
    rejected_plays: set[int] = field(default_factory=set)
    gates: dict[str, asyncio.Event] = field(
        default_factory=lambda: defaultdict(asyncio.Event)
    )
    plays: int = 0
    stops: int = 0

    async def async_play_sound(self, device_id: str) -> PlaySoundResult:
        self.plays += 1
        number = self.plays
        self.sent.append(f"play{number}")
        self.targets.append(("play", device_id))
        if number in self.hold_plays:
            await self.gates[f"play{number}"].wait()
        if number in self.rejected_plays:
            return PlaySoundResult(SoundDispatchOutcome.REJECTED_SERVER, None)
        return PlaySoundResult(
            SoundDispatchOutcome.ACCEPTED, f"play-uuid-{number:07d}-{device_id}"
        )

    async def async_stop_sound(
        self, device_id: str, _request_uuid: str | None
    ) -> SoundDispatchOutcome:
        self.stops += 1
        number = self.stops
        self.sent.append(f"stop{number}")
        self.targets.append(("stop", device_id))
        if number in self.hold_stops:
            await self.gates[f"stop{number}"].wait()
        return SoundDispatchOutcome.ACCEPTED


def _wired(monkeypatch: pytest.MonkeyPatch, **wire: set[int]) -> tuple[Harness, Wire]:
    """Return the ring harness with a recording wire and a phone that can ring."""
    h = _harness(monkeypatch)
    recorder = Wire(**wire)  # type: ignore[arg-type]
    h.coordinator.api = recorder
    h.coordinator._sound_actions_valid = True
    h.coordinator._device_caps = {
        _PHONE: {"can_ring": True, "supported_actions": [1, 5]}
    }
    return h, recorder


async def _start[T](command: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
    """Give one command from its own task and let everything settle."""
    task = asyncio.create_task(command)
    await _settle()
    return task


async def _end_hold(h: Harness) -> None:
    """Let the stop hold of the latest play run out (no confirmed ring start)."""
    h.clock.now += _V2
    h.scheduler.fire_only_pending()
    await _settle()


def test_the_bound_is_the_length_of_one_request() -> None:
    """A stop waits as long as one request to Google may take."""
    assert STOP_SOUND_ORDER_WAIT_MAX_S == NOVA_REQUEST_TOTAL_TIMEOUT_S == 30


@pytest.mark.asyncio
async def test_stop_waits_for_the_play_in_flight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stop leaves after the play it follows, and after the ring-start hold."""
    async with asyncio.timeout(_LIMIT_S):
        h, wire = _wired(monkeypatch, hold_plays={1})
        play = await _start(h.coordinator.async_play_sound(_DEV))
        stop = await _start(h.coordinator.async_stop_sound(_DEV))
        assert wire.sent == ["play1"]

        wire.gates["play1"].set()
        await _settle()
        assert play.result() is PlaySoundOutcome.ACCEPTED
        assert wire.sent == ["play1"]
        assert [t.delay for t in h.scheduler.pending()] == [_V2]

        await _end_hold(h)
        assert wire.sent == ["play1", "stop1"]
        assert stop.result() is StopSoundOutcome.CANCELLED


@pytest.mark.asyncio
async def test_play_does_not_overtake_a_held_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The last press wins: play, stop, play ends with a ringing device."""
    async with asyncio.timeout(_LIMIT_S):
        h, wire = _wired(monkeypatch)
        await _start(h.coordinator.async_play_sound(_DEV))
        stop = await _start(h.coordinator.async_stop_sound(_DEV))
        second = await _start(h.coordinator.async_play_sound(_DEV))
        assert wire.sent == ["play1"]

        await _end_hold(h)
        assert wire.sent == ["play1", "stop1", "play2"]
        assert stop.result() is StopSoundOutcome.CANCELLED
        assert second.result() is PlaySoundOutcome.ACCEPTED


@pytest.mark.asyncio
async def test_a_stop_after_a_new_play_is_its_own_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stop given after a second play does not join the stop before that play."""
    async with asyncio.timeout(_LIMIT_S):
        h, wire = _wired(monkeypatch)
        await _start(h.coordinator.async_play_sound(_DEV))
        await _start(h.coordinator.async_stop_sound(_DEV))
        await _start(h.coordinator.async_play_sound(_DEV))
        last = await _start(h.coordinator.async_stop_sound(_DEV))

        await _end_hold(h)
        assert wire.sent == ["play1", "stop1", "play2"]
        assert not last.done()

        await _end_hold(h)
        assert wire.sent == ["play1", "stop1", "play2", "stop2"]
        assert last.result() is StopSoundOutcome.CANCELLED


@pytest.mark.asyncio
async def test_stop_after_a_rejected_play_goes_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A play Google refused starts no ring, so nothing holds the stop back."""
    async with asyncio.timeout(_LIMIT_S):
        h, wire = _wired(monkeypatch, hold_plays={1}, rejected_plays={1})
        play = await _start(h.coordinator.async_play_sound(_DEV))
        stop = await _start(h.coordinator.async_stop_sound(_DEV))
        assert wire.sent == ["play1"]

        wire.gates["play1"].set()
        await _settle()
        assert play.result() is PlaySoundOutcome.FAILED
        assert wire.sent == ["play1", "stop1"]
        assert h.scheduler.timers == []
        assert stop.result() is StopSoundOutcome.CANCELLED


@pytest.mark.asyncio
async def test_stop_withdraws_a_play_that_takes_too_long(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The stop does not wait for minutes of retries; the play reports a failure."""
    monkeypatch.setattr(locate_module, "STOP_SOUND_ORDER_WAIT_MAX_S", 0.0)
    async with asyncio.timeout(_LIMIT_S):
        h, wire = _wired(monkeypatch, hold_plays={1})
        play = await _start(h.coordinator.async_play_sound(_DEV))
        with caplog.at_level(logging.WARNING):
            stop = asyncio.create_task(h.coordinator.async_stop_sound(_DEV))
            assert await stop is StopSoundOutcome.CANCELLED
            assert await play is PlaySoundOutcome.FAILED
        assert wire.sent == ["play1", "stop1"]
        assert not h.coordinator._sound_order_lock(_DEV).locked()
        withdrawn = [r for r in caplog.records if "withdrawn" in r.getMessage()]
        assert [r.levelno for r in withdrawn] == [logging.WARNING]
        assert _DEV not in withdrawn[0].getMessage()


@pytest.mark.asyncio
async def test_stop_keeps_its_place_when_it_withdraws_a_play(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later play still goes out after the stop that ran into the bound."""
    monkeypatch.setattr(locate_module, "STOP_SOUND_ORDER_WAIT_MAX_S", 0.05)
    async with asyncio.timeout(_LIMIT_S):
        h, wire = _wired(monkeypatch, hold_plays={1})
        first = await _start(h.coordinator.async_play_sound(_DEV))
        stop = await _start(h.coordinator.async_stop_sound(_DEV))
        second = await _start(h.coordinator.async_play_sound(_DEV))

        assert await first is PlaySoundOutcome.FAILED
        assert await stop is StopSoundOutcome.CANCELLED
        assert await second is PlaySoundOutcome.ACCEPTED
        assert wire.sent == ["play1", "stop1", "play2"]


@pytest.mark.asyncio
async def test_cancelled_caller_frees_the_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller that gives up gets its cancellation, and the next command runs."""
    async with asyncio.timeout(_LIMIT_S):
        h, wire = _wired(monkeypatch, hold_plays={1})
        play = await _start(h.coordinator.async_play_sound(_DEV))
        stop = await _start(h.coordinator.async_stop_sound(_DEV))
        assert wire.sent == ["play1"]

        play.cancel()
        await _settle()
        assert play.cancelled()
        assert not h.coordinator._pending_plays_of(_DEV)
        assert wire.sent == ["play1", "stop1"]
        assert stop.result() is StopSoundOutcome.CANCELLED
        assert not h.coordinator._sound_order_lock(_DEV).locked()


@pytest.mark.asyncio
@_ROUTES
async def test_unload_sends_nothing_more(
    monkeypatch: pytest.MonkeyPatch, device_id: str
) -> None:
    """A command still waiting for its turn is not sent after the unload."""
    async with asyncio.timeout(_LIMIT_S):
        tracker = device_id == _DEV
        h, wire = _wired(monkeypatch, hold_plays=set() if tracker else {1})
        await _start(h.coordinator.async_play_sound(device_id))
        waiting = [await _start(h.coordinator.async_stop_sound(device_id))]
        waiting.append(await _start(h.coordinator.async_play_sound(device_id)))
        waiting.append(await _start(h.coordinator.async_stop_sound(device_id)))

        await h.coordinator._async_on_hass_stop(MagicMock())
        wire.gates["play1"].set()
        await _settle()
        assert wire.sent == ["play1"]
        assert [str(task.result()) for task in waiting] == ["suppressed"] * 3


@pytest.mark.asyncio
async def test_phone_stop_waits_for_the_play_but_not_for_the_ring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A phone stop follows the answer to the play at once, without the hold."""
    async with asyncio.timeout(_LIMIT_S):
        h, wire = _wired(monkeypatch, hold_plays={1})
        play = await _start(h.coordinator.async_play_sound(_PHONE))
        stop = await _start(h.coordinator.async_stop_sound(_PHONE))
        assert wire.sent == ["play1"]

        wire.gates["play1"].set()
        await _settle()
        assert play.result() is PlaySoundOutcome.ACCEPTED
        assert wire.sent == ["play1", "stop1"]
        assert stop.result() is StopSoundOutcome.CANCELLED
        assert h.scheduler.timers == []


@pytest.mark.asyncio
async def test_two_stops_still_share_one_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two stops behind one play put one stop on the wire."""
    async with asyncio.timeout(_LIMIT_S):
        h, wire = _wired(monkeypatch, hold_plays={1}, rejected_plays={1})
        await _start(h.coordinator.async_play_sound(_DEV))
        first = await _start(h.coordinator.async_stop_sound(_DEV))
        second = await _start(h.coordinator.async_stop_sound(_DEV))
        assert wire.sent == ["play1"]

        wire.gates["play1"].set()
        await _settle()
        assert wire.sent == ["play1", "stop1"]
        assert first.result() is second.result() is StopSoundOutcome.CANCELLED


@pytest.mark.asyncio
async def test_other_devices_do_not_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """The order is per device: a stuck play does not delay another tracker."""
    async with asyncio.timeout(_LIMIT_S):
        h, wire = _wired(monkeypatch, hold_plays={1})
        play = await _start(h.coordinator.async_play_sound(_DEV))
        stop = await _start(h.coordinator.async_stop_sound(_OTHER))
        assert wire.targets == [("play", _DEV), ("stop", _OTHER)]
        assert stop.result() is StopSoundOutcome.CANCELLED

        wire.gates["play1"].set()
        assert await play is PlaySoundOutcome.ACCEPTED


@pytest.mark.asyncio
@_ROUTES
async def test_commands_of_one_loop_pass_keep_their_order(
    monkeypatch: pytest.MonkeyPatch, device_id: str
) -> None:
    """Two commands given without a pause between them keep their order, too."""
    async with asyncio.timeout(_LIMIT_S):
        # A rejected tracker play starts no ring, so no hold hides the order.
        rejected = {1} if device_id == _DEV else set()
        h, wire = _wired(monkeypatch, hold_plays={1}, rejected_plays=rejected)
        play = asyncio.create_task(h.coordinator.async_play_sound(device_id))
        stop = asyncio.create_task(h.coordinator.async_stop_sound(device_id))
        await _settle()
        assert wire.sent == ["play1"]

        wire.gates["play1"].set()
        await asyncio.gather(play, stop)
        assert wire.sent == ["play1", "stop1"]


@pytest.mark.asyncio
@_ROUTES
async def test_a_stop_withdraws_only_the_plays_given_before_it(
    monkeypatch: pytest.MonkeyPatch, device_id: str
) -> None:
    """A play given right after the stop, in the same loop pass, is kept."""
    monkeypatch.setattr(locate_module, "STOP_SOUND_ORDER_WAIT_MAX_S", 0.05)
    async with asyncio.timeout(_LIMIT_S):
        h, wire = _wired(monkeypatch, hold_plays={1})
        first = await _start(h.coordinator.async_play_sound(device_id))
        stop = asyncio.create_task(h.coordinator.async_stop_sound(device_id))
        second = asyncio.create_task(h.coordinator.async_play_sound(device_id))

        assert await first is PlaySoundOutcome.FAILED
        assert await stop is StopSoundOutcome.CANCELLED
        assert await second is PlaySoundOutcome.ACCEPTED
        assert wire.sent == ["play1", "stop1", "play2"]


@pytest.mark.asyncio
async def test_a_pause_does_not_refuse_the_stop_of_a_running_play(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A push pause that another device caused must not leave this one ringing."""
    async with asyncio.timeout(_LIMIT_S):
        h, wire = _wired(monkeypatch, hold_plays={1})
        await _start(h.coordinator.async_play_sound(_DEV))
        h.coordinator._api_push_ready = lambda: False
        h.coordinator._push_cooldown_until = h.clock.now + 90.0
        stop = await _start(h.coordinator.async_stop_sound(_DEV))
        assert not stop.done()

        wire.gates["play1"].set()
        await _settle()
        await _end_hold(h)
        assert stop.result() is StopSoundOutcome.CANCELLED
        assert wire.sent == ["play1", "stop1"]


@pytest.mark.asyncio
async def test_a_play_refused_in_the_pause_does_not_open_the_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A play that was never sent gives its stop no reason to pass the pause."""
    async with asyncio.timeout(_LIMIT_S):
        h, wire = _wired(monkeypatch)
        h.coordinator._api_push_ready = lambda: False
        h.coordinator._push_cooldown_until = h.clock.now + 90.0
        play = asyncio.create_task(h.coordinator.async_play_sound(_DEV))
        stop = asyncio.create_task(h.coordinator.async_stop_sound(_DEV))
        assert await play is PlaySoundOutcome.SUPPRESSED
        assert await stop is StopSoundOutcome.SUPPRESSED
        assert wire.sent == []


@pytest.mark.asyncio
async def test_unload_settles_a_replaced_stop_on_the_wire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The unload also ends a stop that a later play took out of the directory."""
    async with asyncio.timeout(_LIMIT_S):
        h, wire = _wired(monkeypatch, hold_stops={1})
        play = await _start(h.coordinator.async_play_sound(_DEV))
        assert h.coordinator.note_sound_feedback(
            _DEV, f"play-uuid-0000001-{_DEV}", _PUSH3_START
        )
        h.clock.now = 20.0
        commands = [
            play,
            await _start(h.coordinator.async_stop_sound(_DEV)),
            await _start(h.coordinator.async_play_sound(_DEV)),
            await _start(h.coordinator.async_stop_sound(_DEV)),
        ]
        assert wire.sent == ["play1", "stop1"]

        await h.coordinator._async_on_hass_stop(MagicMock())
        await _settle()
        assert [str(task.result()) for task in commands] == [
            "accepted",
            "failed",
            "suppressed",
            "suppressed",
        ]
        assert wire.sent == ["play1", "stop1"]


@pytest.mark.asyncio
async def test_unload_after_the_send_is_not_reported_as_unsent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stop that was refused and still refreshes has left, so it is a failure."""
    async with asyncio.timeout(_LIMIT_S):
        h, wire = _wired(monkeypatch)
        refreshing = asyncio.Event()

        async def _refused(device_id: str, _uuid: str | None) -> SoundDispatchOutcome:
            wire.sent.append("stop1")
            raise ConfigEntryAuthFailed("sign-in expired")

        async def _endless_refresh() -> None:
            refreshing.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(wire, "async_stop_sound", _refused)
        monkeypatch.setattr(
            h.coordinator, "async_request_refresh", _endless_refresh, raising=False
        )
        stop = asyncio.create_task(h.coordinator.async_stop_sound(_DEV))
        await refreshing.wait()

        await h.coordinator._async_on_hass_stop(MagicMock())
        assert await stop is StopSoundOutcome.FAILED
        assert wire.sent == ["stop1"]
        assert not h.coordinator._sound_order_lock(_DEV).locked()


@pytest.mark.asyncio
@_ROUTES
async def test_a_stop_given_after_the_unload_is_not_sent(
    monkeypatch: pytest.MonkeyPatch, device_id: str
) -> None:
    """A stop that arrives late waits its turn like any other and is not sent."""
    async with asyncio.timeout(_LIMIT_S):
        h, wire = _wired(monkeypatch, hold_plays={1}, rejected_plays={1})
        await _start(h.coordinator.async_play_sound(device_id))
        await h.coordinator._async_on_hass_stop(MagicMock())
        stop = await _start(h.coordinator.async_stop_sound(device_id))

        wire.gates["play1"].set()
        assert await stop is StopSoundOutcome.SUPPRESSED
        assert wire.sent == ["play1"]


@pytest.mark.asyncio
async def test_a_stop_does_not_join_one_that_has_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stop that ended in the same loop pass has nothing left to share."""
    async with asyncio.timeout(_LIMIT_S):
        h, wire = _wired(monkeypatch)
        stops = [
            asyncio.create_task(h.coordinator.async_stop_sound(_DEV)) for _ in range(2)
        ]
        assert await asyncio.gather(*stops) == [StopSoundOutcome.CANCELLED] * 2
        assert wire.sent == ["stop1", "stop2"]


@pytest.mark.asyncio
async def test_an_old_stop_leaves_the_entry_of_a_newer_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The end of a replaced stop does not keep a third stop from joining."""
    async with asyncio.timeout(_LIMIT_S):
        h, wire = _wired(monkeypatch, hold_stops={1})
        await _start(h.coordinator.async_play_sound(_DEV))
        assert h.coordinator.note_sound_feedback(
            _DEV, f"play-uuid-0000001-{_DEV}", _PUSH3_START
        )
        h.clock.now = 20.0
        await _start(h.coordinator.async_stop_sound(_DEV))
        await _start(h.coordinator.async_play_sound(_DEV))
        second = await _start(h.coordinator.async_stop_sound(_DEV))
        wire.gates["stop1"].set()
        await _settle()
        assert wire.sent == ["play1", "stop1", "play2"]

        third = await _start(h.coordinator.async_stop_sound(_DEV))
        await _end_hold(h)
        assert wire.sent == ["play1", "stop1", "play2", "stop2"]
        assert second.result() is third.result() is StopSoundOutcome.CANCELLED


@pytest.mark.asyncio
@_ROUTES
async def test_the_bound_never_withdraws_an_earlier_stop(
    monkeypatch: pytest.MonkeyPatch, device_id: str
) -> None:
    """Past the bound only the play is given up; the first stop still finishes."""
    monkeypatch.setattr(locate_module, "STOP_SOUND_ORDER_WAIT_MAX_S", 0.0)
    async with asyncio.timeout(_LIMIT_S):
        h, wire = _wired(monkeypatch, hold_stops={1})
        first = await _start(h.coordinator.async_stop_sound(device_id))
        play = await _start(h.coordinator.async_play_sound(device_id))
        second = await _start(h.coordinator.async_stop_sound(device_id))
        assert await play is PlaySoundOutcome.FAILED
        await _settle()
        assert wire.sent == ["stop1"]
        assert not first.done() and not second.done()

        wire.gates["stop1"].set()
        assert await first is StopSoundOutcome.CANCELLED
        assert await second is StopSoundOutcome.CANCELLED
        assert wire.sent == ["stop1", "stop2"]
