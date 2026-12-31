# tests/test_action_failures_surface.py
"""A button press or an action that fails ends with an error the user sees.

Home Assistant shows an exception raised by ``async_press`` or by a service
handler to the person who triggered it. A log line reaches nobody who does not
look for it. ``ServiceValidationError`` is reserved for wrong input (a REST call
answers 400); a valid call that failed or was held back raises
``HomeAssistantError`` (500). Each test pins the raised class and the translation
key, not only that something was raised.
"""

from __future__ import annotations

import importlib
import logging
from collections.abc import Iterator
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.googlefindmy import services
from custom_components.googlefindmy.const import PlaySoundOutcome, StopSoundOutcome
from custom_components.googlefindmy.services import (
    HomeAssistantError,
    ServiceValidationError,
)
from tests.helpers.config_entries_stub import make_config_entry
from tests.helpers.service_doubles import FakeServiceCall, FakeServiceRegistry

PACKAGE = "custom_components.googlefindmy"
DEVICE_ID = "device-1"
ENTRY_ID = "entry-failures"
SOUND_BUTTONS = {
    "play": "GoogleFindMyPlaySoundButton",
    "stop": "GoogleFindMyStopSoundButton",
}


def _button_module() -> ModuleType:
    return importlib.import_module(f"{PACKAGE}.button")


# --- Sound buttons -----------------------------------------------------------


def _sound_button(
    kind: str,
    *,
    present: bool = True,
    capable: bool = True,
    error: Exception | None = None,
) -> Any:
    """Return a pressable sound button in front of a recording service registry."""

    base = getattr(_button_module(), SOUND_BUTTONS[kind])

    # Subclass rather than patch: mutating the production class would leak into
    # every later test in the session. ``available`` stays the production one.
    class _Pressable(base):  # type: ignore[misc, valid-type]
        device_id = DEVICE_ID

        def device_label(self) -> str:
            return "Device 1"

    button = _Pressable.__new__(_Pressable)
    button._subentry_key = "tracker"
    button._context = None
    button._update_last_pressed = MagicMock()
    button.coordinator = SimpleNamespace(
        is_device_visible_in_subentry=lambda _key, _device_id: True,
        is_device_present=lambda _device_id: present,
        can_play_sound=lambda _device_id: capable,
        can_stop_sound=lambda _device_id: capable,
    )
    button.hass = SimpleNamespace(
        services=SimpleNamespace(async_call=AsyncMock(side_effect=error))
    )
    return button


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["play", "stop"])
async def test_sound_button_passes_a_service_error_on(kind: str) -> None:
    """The translated error of the service reaches the person pressing."""

    error = HomeAssistantError("translated user message")
    button = _sound_button(kind, error=error)

    with pytest.raises(HomeAssistantError) as excinfo:
        await button.async_press()

    assert excinfo.value is error
    button._update_last_pressed.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["play", "stop"])
async def test_sound_button_passes_an_unexpected_error_on(kind: str) -> None:
    """An error nobody planned for is not turned into a log line either."""

    error = RuntimeError("boom")
    button = _sound_button(kind, error=error)

    with pytest.raises(RuntimeError) as excinfo:
        await button.async_press()

    assert excinfo.value is error
    button._update_last_pressed.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["play", "stop"])
async def test_sound_press_on_an_absent_tracker_raises(kind: str) -> None:
    """A tracker that went absent while the press waited is named as the reason."""

    button = _sound_button(kind, present=False)

    with pytest.raises(HomeAssistantError) as excinfo:
        await button.async_press()

    assert not isinstance(excinfo.value, ServiceValidationError)
    assert excinfo.value.translation_key == "sound_device_absent"
    button.hass.services.async_call.assert_not_awaited()
    button._update_last_pressed.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["play", "stop"])
async def test_sound_press_leaves_the_capability_to_the_service(kind: str) -> None:
    """The button does not repeat the check of the send path.

    The service answers a tracker that cannot ring with its own message; a
    second check here could only end the press without one.
    """

    button = _sound_button(kind, capable=False)
    assert button.available is False

    await button.async_press()

    button.hass.services.async_call.assert_awaited_once()
    button._update_last_pressed.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["play", "stop"])
async def test_sound_press_survives_a_broken_presence_check(kind: str) -> None:
    """A presence check that cannot answer does not block the press."""

    button = _sound_button(kind)
    button.coordinator.is_device_present = None

    assert button.available is True
    await button.async_press()

    button.hass.services.async_call.assert_awaited_once()


# --- Sound actions -----------------------------------------------------------


def _sound_handler(
    monkeypatch: pytest.MonkeyPatch, kind: str, result: Any
) -> tuple[Any, AsyncMock]:
    """Return the registered sound handler and the coordinator call behind it."""

    call = (
        AsyncMock(side_effect=result)
        if isinstance(result, Exception)
        else AsyncMock(return_value=result)
    )
    coordinator = SimpleNamespace(
        async_play_sound=call,
        async_stop_sound=call,
        get_device_display_name=MagicMock(return_value="Tag"),
    )
    entry = SimpleNamespace(
        entry_id="e1",
        title="Account",
        runtime_data=SimpleNamespace(coordinator=coordinator),
    )
    registry = FakeServiceRegistry()
    hass = SimpleNamespace(
        services=registry,
        config_entries=SimpleNamespace(async_entries=lambda _domain: [entry]),
        data={},
    )
    monkeypatch.setattr(
        services.dr,
        "async_get",
        lambda _hass: SimpleNamespace(async_get=lambda _device_id: None),
    )
    ctx = {
        "domain": services.DOMAIN,
        "resolve_canonical": MagicMock(return_value=("CANON", "Friendly Name")),
        "is_active_entry": MagicMock(return_value=True),
        "primary_active_entry": MagicMock(return_value=None),
    }
    # Registration performs only synchronous work, so one step completes it.
    with pytest.raises(StopIteration):
        services.async_register_services(hass, ctx).send(None)
    name = (
        services.SERVICE_PLAY_SOUND if kind == "play" else services.SERVICE_STOP_SOUND
    )
    return registry.handlers[(services.DOMAIN, name)], call


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "result", "translation_key"),
    [
        ("play", PlaySoundOutcome.SUPPRESSED, "play_sound_suppressed"),
        ("play", PlaySoundOutcome.FAILED, "play_sound_rejected"),
        ("play", True, "play_sound_rejected"),
        ("play", RuntimeError("boom"), "play_sound_failed"),
        ("stop", StopSoundOutcome.SUPPRESSED, "stop_sound_suppressed"),
        ("stop", StopSoundOutcome.FAILED, "stop_sound_rejected"),
        ("stop", True, "stop_sound_unknown_outcome"),
        ("stop", RuntimeError("boom"), "stop_sound_failed"),
    ],
)
async def test_sound_runtime_failures_are_not_validation_errors(
    monkeypatch: pytest.MonkeyPatch, kind: str, result: Any, translation_key: str
) -> None:
    """The input was fine, so Home Assistant must not call it invalid."""

    handler, _call = _sound_handler(monkeypatch, kind, result)

    with pytest.raises(HomeAssistantError) as excinfo:
        await handler(FakeServiceCall({"device_id": "dev1"}))

    assert not isinstance(excinfo.value, ServiceValidationError)
    assert excinfo.value.translation_key == translation_key


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "result"),
    [
        ("play", PlaySoundOutcome.SUPPRESSED),
        ("stop", StopSoundOutcome.SUPPRESSED),
    ],
)
async def test_sound_failure_is_wrapped_once(
    monkeypatch: pytest.MonkeyPatch, kind: str, result: Any
) -> None:
    """The broad handler does not wrap the specific error in the general one."""

    handler, _call = _sound_handler(monkeypatch, kind, result)

    with pytest.raises(HomeAssistantError) as excinfo:
        await handler(FakeServiceCall({"device_id": "dev1"}))

    assert excinfo.value.translation_key == f"{kind}_sound_suppressed"
    assert excinfo.value.__cause__ is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "data", "translation_key"),
    [
        ("play", {"device_id": ""}, "device_not_found"),
        ("stop", {"device_id": ""}, "device_not_found"),
        ("stop", {"device_id": "dev1", "request_uuid": 7}, "stop_sound_invalid_uuid"),
    ],
)
async def test_sound_input_errors_stay_validation_errors(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    data: dict[str, Any],
    translation_key: str,
) -> None:
    """Wrong input keeps the class Home Assistant reserves for it."""

    handler, call = _sound_handler(monkeypatch, kind, None)

    with pytest.raises(ServiceValidationError) as excinfo:
        await handler(FakeServiceCall(data))

    assert excinfo.value.translation_key == translation_key
    call.assert_not_awaited()


# --- Token buttons -----------------------------------------------------------

TOKEN_BUTTONS = {
    "FCM": "GoogleFindMyRegenerateFcmTokenButton",
    "ADM": "GoogleFindMyRegenerateAdmTokenButton",
}
token_kinds = pytest.mark.parametrize("kind", ["FCM", "ADM"])


@pytest.fixture
def token_refresh() -> Iterator[ModuleType]:
    """Return the token refresh module without any recorded cooldown."""

    module = importlib.import_module(f"{PACKAGE}.Auth.token_refresh")
    module.clear_all_cooldowns()
    yield module
    module.clear_all_cooldowns()


def _token_button(kind: str) -> Any:
    """Return a pressable token button of an entry with a token cache."""

    base = getattr(_button_module(), TOKEN_BUTTONS[kind])

    class _Pressable(base):  # type: ignore[misc, valid-type]
        entry_id = ENTRY_ID

    button = _Pressable.__new__(_Pressable)
    button._context = None
    button._update_last_pressed = MagicMock()
    button.hass = SimpleNamespace(data={})
    button.coordinator = SimpleNamespace(
        config_entry=make_config_entry(
            entry_id=ENTRY_ID,
            runtime_data=SimpleNamespace(
                token_cache=SimpleNamespace(entry_id=ENTRY_ID)
            ),
        )
    )
    return button


def _renewal(
    monkeypatch: pytest.MonkeyPatch, module: ModuleType, kind: str, **result: Any
) -> AsyncMock:
    """Replace the renewal of ``kind`` with a spy."""

    spy = AsyncMock(**result)
    monkeypatch.setattr(module, f"async_regenerate_{kind.lower()}_token", spy)
    return spy


async def _press_error(button: Any) -> HomeAssistantError:
    """Press ``button`` and return the error; the press must not count."""

    with pytest.raises(HomeAssistantError) as excinfo:
        await button.async_press()
    assert not isinstance(excinfo.value, ServiceValidationError)
    button._update_last_pressed.assert_not_called()
    error: HomeAssistantError = excinfo.value
    return error


@token_kinds
def test_token_button_stays_available_in_the_cooldown(
    token_refresh: ModuleType, kind: str
) -> None:
    """Home Assistant would drop a press on a greyed-out button silently."""

    button = _token_button(kind)
    token_refresh._record_refresh(ENTRY_ID, kind)

    assert token_refresh.get_cooldown_remaining(ENTRY_ID, kind) > 0
    assert button.available is True


@pytest.mark.asyncio
@token_kinds
async def test_token_press_in_the_cooldown_names_the_rest(
    monkeypatch: pytest.MonkeyPatch, token_refresh: ModuleType, kind: str
) -> None:
    """The seconds are rounded up, so waiting that long is enough."""

    renew = _renewal(monkeypatch, token_refresh, kind, return_value=True)
    monkeypatch.setattr(
        token_refresh,
        "get_cooldown_remaining",
        lambda entry_id, token_type=None: (
            12.2 if (entry_id, token_type) == (ENTRY_ID, kind) else 0.0
        ),
    )

    error = await _press_error(_token_button(kind))

    assert error.translation_key == "token_refresh_cooldown"
    assert error.translation_placeholders == {"seconds": "13"}
    renew.assert_not_awaited()


@pytest.mark.asyncio
@token_kinds
async def test_token_press_reports_a_failure(
    monkeypatch: pytest.MonkeyPatch, token_refresh: ModuleType, kind: str
) -> None:
    """A renewal that answers ``False`` is a failed press."""

    renew = _renewal(monkeypatch, token_refresh, kind, return_value=False)

    error = await _press_error(_token_button(kind))

    assert error.translation_key == "token_refresh_failed"
    renew.assert_awaited_once()


@pytest.mark.asyncio
@token_kinds
async def test_token_press_that_lost_the_race_names_the_cooldown(
    monkeypatch: pytest.MonkeyPatch, token_refresh: ModuleType, kind: str
) -> None:
    """A renewal elsewhere that finished first is a cooldown, not a failure."""

    async def _refused(**_kwargs: Any) -> bool:
        token_refresh._record_refresh(ENTRY_ID, kind)
        return False

    renew = _renewal(monkeypatch, token_refresh, kind, side_effect=_refused)

    error = await _press_error(_token_button(kind))

    assert error.translation_key == "token_refresh_cooldown"
    renew.assert_awaited_once()


@pytest.mark.asyncio
@token_kinds
async def test_token_press_reports_an_unexpected_error(
    monkeypatch: pytest.MonkeyPatch,
    token_refresh: ModuleType,
    caplog: pytest.LogCaptureFixture,
    kind: str,
) -> None:
    """The message points at the log, so the log names the class, not the text."""

    boom = ValueError("rejected for someone@example.com")
    _renewal(monkeypatch, token_refresh, kind, side_effect=boom)
    caplog.set_level(logging.INFO)

    error = await _press_error(_token_button(kind))

    assert error.translation_key == "token_refresh_failed"
    assert error.__cause__ is boom
    assert "ValueError" in caplog.text
    assert "someone@example.com" not in caplog.text


@pytest.mark.asyncio
@token_kinds
async def test_token_press_passes_a_translated_error_on(
    monkeypatch: pytest.MonkeyPatch, token_refresh: ModuleType, kind: str
) -> None:
    """An error that already speaks to the user is not wrapped."""

    specific = HomeAssistantError("translated user message")
    _renewal(monkeypatch, token_refresh, kind, side_effect=specific)

    assert await _press_error(_token_button(kind)) is specific


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "source"), [("FCM", "no hass instance"), ("ADM", "no token cache")]
)
async def test_token_press_without_its_source_raises(
    monkeypatch: pytest.MonkeyPatch,
    token_refresh: ModuleType,
    caplog: pytest.LogCaptureFixture,
    kind: str,
    source: str,
) -> None:
    """A press that cannot even start ends with an error; the log says why."""

    renew = _renewal(monkeypatch, token_refresh, kind, return_value=True)
    button = _token_button(kind)
    if kind == "FCM":
        button.hass = None
    else:
        button.coordinator.config_entry.runtime_data = None

    error = await _press_error(button)

    assert error.translation_key == "token_refresh_failed"
    assert source in caplog.text
    renew.assert_not_awaited()


@pytest.mark.asyncio
@token_kinds
async def test_token_press_success_is_quiet(
    monkeypatch: pytest.MonkeyPatch, token_refresh: ModuleType, kind: str
) -> None:
    """A renewal that worked raises nothing and counts as a press."""

    renew = _renewal(monkeypatch, token_refresh, kind, return_value=True)
    button = _token_button(kind)

    await button.async_press()

    renew.assert_awaited_once()
    button._update_last_pressed.assert_called_once_with()


# --- Statistics button -------------------------------------------------------

ISSUES = ("issue-1", "issue-2")


class _StatsWorld:
    """The statistics button with a spy for every step of the reset."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        module = _button_module()
        self.delete_issue = MagicMock()
        registry = SimpleNamespace(
            issues={(services.DOMAIN, key): {} for key in ISSUES}
        )
        monkeypatch.setattr(
            module,
            "ir",
            SimpleNamespace(
                async_get=lambda _hass: registry, async_delete_issue=self.delete_issue
            ),
        )
        self.begin_epoch = MagicMock(return_value=True)
        self.persist = MagicMock()
        self.listeners = MagicMock()
        self.diag = SimpleNamespace(warnings={"w": 1}, errors={"e": 1})
        hass = SimpleNamespace(data={services.DOMAIN: {}})

        class _Pressable(module.GoogleFindMyStatsResetButton):  # type: ignore[misc, name-defined]
            entry_id = ENTRY_ID

        self.button: Any = _Pressable.__new__(_Pressable)
        self.button._context = None
        self.button._update_last_pressed = MagicMock()
        self.button.hass = hass
        self.button.coordinator = SimpleNamespace(
            hass=hass,
            begin_new_stats_epoch=self.begin_epoch,
            _diag=self.diag,
            _schedule_stats_persist=self.persist,
            async_update_listeners=self.listeners,
        )

    async def press_error(self) -> HomeAssistantError:
        """Press the button and return the error it raises."""

        with pytest.raises(HomeAssistantError) as excinfo:
            await self.button.async_press()
        assert not isinstance(excinfo.value, ServiceValidationError)
        error: HomeAssistantError = excinfo.value
        return error

    def assert_nothing_else_ran(self) -> None:
        """Check that a reset that did not start left everything alone."""

        assert self.diag.warnings == {"w": 1}
        assert self.diag.errors == {"e": 1}
        self.delete_issue.assert_not_called()
        self.persist.assert_not_called()
        self.listeners.assert_not_called()

    def assert_every_step_ran(self) -> None:
        """Check that no step was left out."""

        assert self.diag.warnings == {}
        assert self.diag.errors == {}
        assert [call.args[2] for call in self.delete_issue.call_args_list] == [*ISSUES]
        self.persist.assert_called_once_with()
        self.listeners.assert_called_once_with()


@pytest.mark.asyncio
async def test_stats_reset_raises_when_the_epoch_fails(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Counters that were not zeroed are not reported as reset."""

    world = _StatsWorld(monkeypatch)
    boom = RuntimeError("broken for someone@example.com")
    world.begin_epoch.side_effect = boom
    caplog.set_level(logging.INFO)

    error = await world.press_error()

    assert error.translation_key == "stats_reset_failed"
    assert error.__cause__ is boom
    assert "RuntimeError" in caplog.text
    assert "someone@example.com" not in caplog.text
    world.assert_nothing_else_ran()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["false", "missing"])
async def test_stats_reset_raises_when_nothing_was_zeroed(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A coordinator without usable statistics cannot reset them."""

    world = _StatsWorld(monkeypatch)
    if case == "false":
        world.begin_epoch.return_value = False
    else:
        del world.button.coordinator.begin_new_stats_epoch

    error = await world.press_error()

    assert error.translation_key == "stats_reset_failed"
    world.assert_nothing_else_ran()


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["issue", "persist", "listeners"])
async def test_stats_reset_reports_a_failed_step(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, step: str
) -> None:
    """One failed step is reported, and it does not stop the others."""

    world = _StatsWorld(monkeypatch)
    boom = RuntimeError("broken for someone@example.com")
    if step == "issue":
        world.delete_issue.side_effect = [boom, None]
    elif step == "persist":
        world.persist.side_effect = boom
    else:
        world.listeners.side_effect = boom
    caplog.set_level(logging.INFO)

    error = await world.press_error()

    assert error.translation_key == "stats_reset_incomplete"
    assert error.__cause__ is boom
    assert "RuntimeError" in caplog.text
    assert "someone@example.com" not in caplog.text
    world.assert_every_step_ran()


@pytest.mark.asyncio
async def test_stats_reset_reports_several_failures_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three failed steps end in one error that carries the first cause."""

    world = _StatsWorld(monkeypatch)
    first = RuntimeError("issue")
    world.delete_issue.side_effect = [first, None]
    world.persist.side_effect = RuntimeError("persist")
    world.listeners.side_effect = RuntimeError("listeners")

    error = await world.press_error()

    assert error.translation_key == "stats_reset_incomplete"
    assert error.__cause__ is first
    world.assert_every_step_ran()


@pytest.mark.asyncio
async def test_stats_reset_success_is_quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    """A complete reset raises nothing."""

    world = _StatsWorld(monkeypatch)

    await world.button.async_press()

    world.begin_epoch.assert_called_once_with()
    world.assert_every_step_ran()
