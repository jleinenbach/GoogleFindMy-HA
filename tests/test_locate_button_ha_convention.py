# tests/test_locate_button_ha_convention.py
"""The locate button follows the Home Assistant rules for availability and errors.

``entity-unavailable``: the button is unavailable only while its tracker is
absent or ignored; a running request, the request floor and a push recovery
never grey it out. ``action-exceptions``: a request that would be refused ends
in a translated error instead of a log line. A press by a user skips the floor,
requests without a user keep it.

Coordinator, clock and API double come from
``tests/test_coordinator_tracker_guard.py``: the coordinator is the real one,
time is a fake clock, and a request counts as sent when it reaches the POST.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from custom_components.googlefindmy import services
from custom_components.googlefindmy.button import GoogleFindMyLocateButton
from custom_components.googlefindmy.const import (
    DOMAIN,
    SERVICE_LOCATE_DEVICE,
    SERVICE_LOCATE_EXTERNAL,
    TRACKER_SUBENTRY_KEY,
)
from custom_components.googlefindmy.services import (
    HomeAssistantError,
    ServiceValidationError,
)
from tests.helpers.config_entries_stub import make_config_entry
from tests.helpers.service_doubles import (
    FakeContext,
    FakeServiceCall,
    FakeServiceRegistry,
)
from tests.test_coordinator_tracker_guard import (
    _A,
    _FIX,
    _FLOOR_S,
    _bounded,
    _cycle,
    _Harness,
    _harness,
)

if TYPE_CHECKING:
    from tests.helpers.uptime_clock import UptimeClock

pytest_plugins = ("tests.helpers.uptime_clock",)

_USER = "user-1"
_BOTH_SERVICES = pytest.mark.parametrize(
    "service", [SERVICE_LOCATE_DEVICE, SERVICE_LOCATE_EXTERNAL]
)


class _ServiceLog:
    """Records the service calls of the button without running them."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.blocking: list[bool | None] = []

    async def async_call(
        self, domain: str, service: str, data: dict[str, Any], **kwargs: Any
    ) -> None:
        self.calls.append((domain, service, data))
        self.blocking.append(kwargs.get("blocking"))


def _just_sent(h: _Harness) -> float:
    """Give A a POST stamp now and a report just as fresh; return the stamp."""
    stamp = h.clock.mono
    h.coord._locate_requested_mono[_A] = stamp
    h.coord._device_location_data[_A] = {**_FIX, "last_seen": h.clock.wall}
    return stamp


def _button(
    h: _Harness, monkeypatch: pytest.MonkeyPatch, *, user_id: str | None = _USER
) -> tuple[GoogleFindMyLocateButton, _ServiceLog]:
    """Return the locate button of A, present, pressed by ``user_id``."""
    monkeypatch.setattr(h.coord, "is_device_visible_in_subentry", lambda *_a: True)
    monkeypatch.setattr(h.coord, "is_device_present", lambda _dev_id: True)
    button = GoogleFindMyLocateButton(
        h.coord,
        {"id": _A, "name": "Tag A"},
        "Tag A",
        subentry_key=TRACKER_SUBENTRY_KEY,
        subentry_identifier="tracker",
    )
    log = _ServiceLog()
    button.hass = SimpleNamespace(services=log, data={})
    button._context = FakeContext(user_id=user_id)
    return button, log


async def _call_service(
    h: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    service: str,
    *,
    user_id: str | None = None,
    origin: str | None = None,
    resolve: Any = None,
) -> None:
    """Run the registered handler of ``service`` for A."""
    monkeypatch.setattr(
        services.dr,
        "async_get",
        lambda _hass: SimpleNamespace(async_get=lambda _id: None),
    )
    # The service finds the account of a device by its name or its last report.
    monkeypatch.setattr(h.coord, "get_device_display_name", lambda _dev_id: "Tag A")
    runtime = SimpleNamespace(coordinator=h.coord)
    entry = make_config_entry(
        entry_id="entry-cadence", domain=DOMAIN, runtime_data=runtime
    )

    async def _get_user(_user_id: str) -> Any:
        return SimpleNamespace(is_admin=True)

    hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_entries=lambda domain: [entry] if domain == DOMAIN else [],
            async_get_entry=lambda entry_id: (
                entry if entry_id == entry.entry_id else None
            ),
            async_get_subentries=lambda _entry_id: [],
        ),
        services=FakeServiceRegistry(),
        data={DOMAIN: {"entries": {entry.entry_id: runtime}}},
        auth=SimpleNamespace(async_get_user=_get_user),
    )
    ctx = {
        "resolve_canonical": resolve or (lambda _hass, _raw_id: (_A, "Tag A")),
        "is_active_entry": lambda _entry: True,
    }
    await services.async_register_services(hass, ctx)
    data = {"device_id": "device-a"}
    if origin is not None:
        data["origin"] = origin
    call = FakeServiceCall(data, context=FakeContext(user_id=user_id))
    handler = hass.services.registered[(DOMAIN, service)]
    await _bounded(handler(call), f"the service {service}")


def _refusal_key(err: BaseException) -> str | None:
    """Return the translation key of ``err`` after checking its domain."""
    assert getattr(err, "translation_domain", None) == DOMAIN
    return getattr(err, "translation_key", None)


def _assert_floor_refusal(err: BaseException) -> None:
    assert _refusal_key(err) == "locate_within_floor"
    placeholders = getattr(err, "translation_placeholders", None)
    # The clock stands still between the stamp and the refusal minus 0.5 s,
    # so the rest of the floor is rounded up to the full floor.
    assert placeholders == {"seconds": str(int(_FLOOR_S))}


# --- availability ------------------------------------------------------------


@pytest.mark.asyncio
async def test_locate_button_available_inside_floor(
    monkeypatch: pytest.MonkeyPatch, uptime_clock: UptimeClock
) -> None:
    h = _harness(monkeypatch, uptime_clock)
    button, _log = _button(h, monkeypatch)
    _just_sent(h)
    assert button.available is True, "the floor greyed the button out"

    async with h.coord._get_device_lock(_A):
        assert button.available is True, "a running request greyed the button out"


@pytest.mark.asyncio
async def test_locate_button_unavailable_when_absent_or_ignored(
    monkeypatch: pytest.MonkeyPatch, uptime_clock: UptimeClock
) -> None:
    h = _harness(monkeypatch, uptime_clock)
    button, _log = _button(h, monkeypatch)
    assert button.available is True

    with monkeypatch.context() as patch:
        patch.setattr(h.coord, "is_device_present", lambda _dev_id: False)
        assert button.available is False, "an absent tracker kept its button"
    with monkeypatch.context() as patch:
        patch.setattr(h.coord, "is_ignored", lambda dev_id: dev_id == _A)
        assert button.available is False, "an ignored tracker kept its button"


@pytest.mark.asyncio
async def test_locate_button_available_after_a_failed_account_update(
    monkeypatch: pytest.MonkeyPatch, uptime_clock: UptimeClock
) -> None:
    """One timed-out tracker can fail the update; a press must still arrive."""
    h = _harness(monkeypatch, uptime_clock)
    button, _log = _button(h, monkeypatch)
    monkeypatch.setattr(h.coord, "last_update_success", False, raising=False)
    assert super(GoogleFindMyLocateButton, button).available is False
    assert button.available is True, "a failed update greyed the button out"


# --- a press by a user skips the floor ---------------------------------------


@pytest.mark.asyncio
async def test_user_press_inside_floor_sends(
    monkeypatch: pytest.MonkeyPatch, uptime_clock: UptimeClock
) -> None:
    h = _harness(monkeypatch, uptime_clock)
    button, log = _button(h, monkeypatch)
    _just_sent(h)

    await button.async_press()
    ((domain, service, data),) = log.calls
    assert (domain, service, data["origin"]) == (
        DOMAIN,
        SERVICE_LOCATE_DEVICE,
        "button",
    )

    await _call_service(h, monkeypatch, service, user_id=_USER, origin="button")
    assert len(h.api.post_times(_A)) == 1, "the press inside the floor sent nothing"


@pytest.mark.asyncio
async def test_guarded_request_lets_a_press_through_inside_the_floor(
    monkeypatch: pytest.MonkeyPatch, uptime_clock: UptimeClock
) -> None:
    h = _harness(monkeypatch, uptime_clock)
    _just_sent(h)
    calls: list[str] = []

    async def _call() -> dict[str, Any]:
        calls.append(_A)
        return {}

    async with h.coord._get_device_lock(_A):
        result = await h.coord._async_guarded_request(
            _A, _call, outer_timeout=None, press=True
        )

    assert result == {}
    assert calls == [_A]


@pytest.mark.asyncio
async def test_user_press_on_phone_route_inside_floor_sends(
    monkeypatch: pytest.MonkeyPatch, uptime_clock: UptimeClock
) -> None:
    h = _harness(monkeypatch, uptime_clock)
    monkeypatch.setattr(h.coord, "is_on_phone_route", lambda _dev_id: True)
    _just_sent(h)

    await _call_service(
        h, monkeypatch, SERVICE_LOCATE_DEVICE, user_id=_USER, origin="button"
    )
    assert len(h.api.post_times(_A)) == 1, "the press for a phone sent nothing"


@pytest.mark.asyncio
async def test_user_press_stamps_and_the_cycle_keeps_its_floor(
    monkeypatch: pytest.MonkeyPatch, uptime_clock: UptimeClock
) -> None:
    h = _harness(monkeypatch, uptime_clock)
    stamp = h.clock.mono
    await _call_service(
        h, monkeypatch, SERVICE_LOCATE_DEVICE, user_id=_USER, origin="button"
    )
    assert h.api.post_times(_A) == [stamp]
    assert h.coord._locate_requested_mono.get(_A) == stamp, "the press left no stamp"

    h.clock.advance_to(stamp + _FLOOR_S - 0.1)
    await _bounded(_cycle(h, _A), "the cycle inside the floor ends")
    assert h.api.post_times(_A) == [stamp], "the cycle ignored the POST of the press"

    h.clock.advance_to(stamp + _FLOOR_S)
    await _bounded(_cycle(h, _A), "the cycle after the floor ends")
    assert len(h.api.post_times(_A)) == 2, "the cycle never asks, so it proves nothing"


# --- a refusal is shown ------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("running", ["lock", "inflight"])
async def test_press_while_running_raises_in_progress(
    monkeypatch: pytest.MonkeyPatch, uptime_clock: UptimeClock, running: str
) -> None:
    h = _harness(monkeypatch, uptime_clock)
    button, log = _button(h, monkeypatch)
    if running == "lock":
        await h.coord._get_device_lock(_A).acquire()
    else:
        h.coord._locate_inflight.add(_A)

    with pytest.raises(HomeAssistantError) as caught:
        await button.async_press()

    assert _refusal_key(caught.value) == "locate_in_progress"
    assert log.calls == []


@pytest.mark.asyncio
async def test_press_on_a_tracker_that_went_absent_raises(
    monkeypatch: pytest.MonkeyPatch, uptime_clock: UptimeClock
) -> None:
    """The tracker can go absent after Home Assistant has checked the button."""
    h = _harness(monkeypatch, uptime_clock)
    button, log = _button(h, monkeypatch)
    monkeypatch.setattr(h.coord, "is_device_present", lambda _dev_id: False)

    with pytest.raises(HomeAssistantError) as caught:
        await button.async_press()

    assert _refusal_key(caught.value) == "locate_device_absent"
    assert log.calls == []


@pytest.mark.asyncio
async def test_press_on_an_ignored_tracker_names_the_ignore_list(
    monkeypatch: pytest.MonkeyPatch, uptime_clock: UptimeClock
) -> None:
    """The ignore list also makes the button unavailable; it is the reason to name."""
    h = _harness(monkeypatch, uptime_clock)
    button, log = _button(h, monkeypatch)
    monkeypatch.setattr(h.coord, "is_ignored", lambda dev_id: dev_id == _A)

    with pytest.raises(ServiceValidationError) as caught:
        await button.async_press()

    assert _refusal_key(caught.value) == "locate_device_ignored"
    assert log.calls == []


@pytest.mark.asyncio
async def test_locate_press_waits_and_reports_a_failure(
    monkeypatch: pytest.MonkeyPatch, uptime_clock: UptimeClock
) -> None:
    """The press waits for the locate, so its failure reaches the person pressing."""
    h = _harness(monkeypatch, uptime_clock)
    button, log = _button(h, monkeypatch)
    await button.async_press()
    assert log.blocking == [True], "the press did not wait for the result"

    button, log = _button(h, monkeypatch)
    updates: list[None] = []
    monkeypatch.setattr(button, "_update_last_pressed", lambda: updates.append(None))
    error = HomeAssistantError("the locate failed")

    async def _failing_call(*_args: Any, **_kwargs: Any) -> None:
        raise error

    monkeypatch.setattr(log, "async_call", _failing_call)

    with pytest.raises(HomeAssistantError) as caught:
        await button.async_press()

    assert caught.value is error
    assert updates == [], "a failed locate counted as a press"


@pytest.mark.asyncio
async def test_button_origin_refused_in_the_service_raises(
    monkeypatch: pytest.MonkeyPatch, uptime_clock: UptimeClock
) -> None:
    """A refusal that arises after the check of the button is shown as well."""
    h = _harness(monkeypatch, uptime_clock)

    async with h.coord._get_device_lock(_A):
        with pytest.raises(HomeAssistantError) as caught:
            await _call_service(
                h, monkeypatch, SERVICE_LOCATE_DEVICE, user_id=_USER, origin="button"
            )

    assert _refusal_key(caught.value) == "locate_in_progress"
    assert h.api.entered == []


@pytest.mark.asyncio
async def test_press_during_push_recovery_raises(
    monkeypatch: pytest.MonkeyPatch, uptime_clock: UptimeClock
) -> None:
    h = _harness(monkeypatch, uptime_clock)
    button, log = _button(h, monkeypatch)
    h.coord._push_cooldown_until = h.clock.mono + 60.0
    assert button.available is True, "the push recovery greyed the button out"

    with pytest.raises(HomeAssistantError) as caught:
        await button.async_press()
    assert _refusal_key(caught.value) == "locate_push_recovering"
    assert log.calls == []

    # After the window an unconfirmed transport no longer refuses.
    h.clock.advance(60.0)
    monkeypatch.setattr(h.api, "is_push_ready", lambda: False)
    await button.async_press()
    assert len(log.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("context", ["no_user", "no_context"])
async def test_automation_press_inside_floor_raises_with_seconds(
    monkeypatch: pytest.MonkeyPatch, uptime_clock: UptimeClock, context: str
) -> None:
    h = _harness(monkeypatch, uptime_clock)
    button, log = _button(h, monkeypatch, user_id=None)
    if context == "no_context":
        button._context = None
    stamp = _just_sent(h)
    h.clock.advance(0.5)

    with pytest.raises(HomeAssistantError) as caught:
        await button.async_press()
    _assert_floor_refusal(caught.value)
    assert log.calls == []

    h.clock.advance_to(stamp + _FLOOR_S)
    await button.async_press()
    assert len(log.calls) == 1, "the press was refused after the floor"


@pytest.mark.asyncio
@_BOTH_SERVICES
@pytest.mark.parametrize("user_id", [None, _USER])
async def test_service_without_user_inside_floor_raises(
    monkeypatch: pytest.MonkeyPatch,
    uptime_clock: UptimeClock,
    service: str,
    user_id: str | None,
) -> None:
    """An action is no press, even when a user calls it."""
    h = _harness(monkeypatch, uptime_clock)
    _just_sent(h)
    h.clock.advance(0.5)

    with pytest.raises(HomeAssistantError) as caught:
        await _call_service(h, monkeypatch, service, user_id=user_id)

    _assert_floor_refusal(caught.value)
    assert h.api.entered == []


@pytest.mark.asyncio
@_BOTH_SERVICES
async def test_service_during_push_recovery_raises(
    monkeypatch: pytest.MonkeyPatch, uptime_clock: UptimeClock, service: str
) -> None:
    h = _harness(monkeypatch, uptime_clock)
    h.coord._push_cooldown_until = h.clock.mono + 60.0

    with pytest.raises(HomeAssistantError) as caught:
        await _call_service(h, monkeypatch, service)

    assert _refusal_key(caught.value) == "locate_push_recovering"
    assert h.api.entered == []


@pytest.mark.asyncio
async def test_higher_minimum_interval_extends_the_refusal(
    monkeypatch: pytest.MonkeyPatch, uptime_clock: UptimeClock
) -> None:
    h = _harness(monkeypatch, uptime_clock)
    h.coord.min_poll_interval = 600
    stamp = _just_sent(h)
    h.clock.advance_to(stamp + _FLOOR_S)

    with pytest.raises(HomeAssistantError) as caught:
        await _call_service(h, monkeypatch, SERVICE_LOCATE_DEVICE)

    assert _refusal_key(caught.value) == "locate_within_floor"
    placeholders = getattr(caught.value, "translation_placeholders", None)
    assert placeholders == {"seconds": "300"}


@pytest.mark.asyncio
@_BOTH_SERVICES
async def test_service_reports_an_unexpected_resolver_error(
    monkeypatch: pytest.MonkeyPatch, uptime_clock: UptimeClock, service: str
) -> None:
    """The split of resolving and sending keeps the key of unexpected errors."""
    h = _harness(monkeypatch, uptime_clock)

    def _broken(_hass: Any, _raw_id: str) -> Any:
        raise RuntimeError("registry broken")

    with pytest.raises(HomeAssistantError) as caught:
        await _call_service(h, monkeypatch, service, resolve=_broken)

    # The input was fine; Home Assistant reserves the other class for wrong input.
    assert not isinstance(caught.value, ServiceValidationError)
    assert _refusal_key(caught.value) == "locate_failed"
    assert h.api.entered == []


@pytest.mark.asyncio
@_BOTH_SERVICES
async def test_service_keeps_the_error_of_an_unknown_device(
    monkeypatch: pytest.MonkeyPatch, uptime_clock: UptimeClock, service: str
) -> None:
    h = _harness(monkeypatch, uptime_clock)

    def _unknown(_hass: Any, _raw_id: str) -> Any:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="device_not_found"
        )

    with pytest.raises(ServiceValidationError) as caught:
        await _call_service(h, monkeypatch, service, resolve=_unknown)

    assert _refusal_key(caught.value) == "device_not_found"
    assert h.api.entered == []


@pytest.mark.asyncio
@_BOTH_SERVICES
async def test_service_for_ignored_device_raises(
    monkeypatch: pytest.MonkeyPatch, uptime_clock: UptimeClock, service: str
) -> None:
    h = _harness(monkeypatch, uptime_clock)
    monkeypatch.setattr(h.coord, "is_ignored", lambda dev_id: dev_id == _A)
    # Ignored wins over a running request: waiting would not help.
    h.coord._locate_inflight.add(_A)

    with pytest.raises(ServiceValidationError) as caught:
        await _call_service(h, monkeypatch, service, user_id=_USER)

    assert _refusal_key(caught.value) == "locate_device_ignored"
    assert h.api.entered == []
