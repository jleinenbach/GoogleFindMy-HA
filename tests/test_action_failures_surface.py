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
from tests.helpers import (
    FakeConfigEntriesManager,
    FakeConfigEntry,
    FakeDeviceEntry,
    FakeDeviceRegistry,
    FakeHass,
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
    visible: bool = True,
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
        is_device_visible_in_subentry=lambda _key, _device_id: visible,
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
@pytest.mark.parametrize("gone", ["present", "visible"])
@pytest.mark.parametrize("kind", ["play", "stop"])
async def test_sound_press_on_an_absent_tracker_raises(kind: str, gone: str) -> None:
    """A tracker that went absent while the press waited is named as the reason."""

    button = _sound_button(kind, **{gone: False})
    assert button.available is False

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
    entry = make_config_entry(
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
@pytest.mark.parametrize("step", ["button", "issue", "persist", "listeners"])
async def test_stats_reset_reports_a_failed_step(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, step: str
) -> None:
    """One failed step is reported, and it does not stop the others."""

    world = _StatsWorld(monkeypatch)
    boom = RuntimeError("broken for someone@example.com")
    if step == "button":
        world.button._update_last_pressed.side_effect = boom
    elif step == "issue":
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


# --- rebuild_registry --------------------------------------------------------


class _RebuildEntry(FakeConfigEntry):
    """A config entry that can be disabled."""

    disabled_by: str | None = None


class _RebuildWorld:
    """The rebuild_registry handler over two entries, with a spy per effect."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        entry_ids: tuple[str, ...] = ("first", "second"),
        disabled: tuple[str, ...] = (),
    ) -> None:
        entries = [_RebuildEntry(entry_id=entry_id) for entry_id in entry_ids]
        for entry in entries:
            entry.disabled_by = "user" if entry.entry_id in disabled else None
        manager = FakeConfigEntriesManager(entries)
        self.unload = AsyncMock(return_value=True)
        self.setup = AsyncMock(return_value=True)
        self.reload = AsyncMock(return_value=True)
        self.purge = AsyncMock(return_value=(0, 0))
        self.migrate = AsyncMock()
        for name, spy in (
            ("async_unload", self.unload),
            ("async_setup", self.setup),
            ("async_reload", self.reload),
        ):
            monkeypatch.setattr(manager, name, spy, raising=False)
        registry = FakeDeviceRegistry(
            [
                FakeDeviceEntry(id="dev-second", config_entries={"second"}),
                FakeDeviceEntry(id="dev-foreign", config_entries={"other"}),
            ]
        )
        monkeypatch.setattr(services.dr, "async_get", lambda _hass: registry)
        self.hass = FakeHass(manager)

    async def call(self, **data: Any) -> None:
        """Run the action with ``data``."""

        await services.async_register_services(
            self.hass,
            {
                "purge_entry_registrations": self.purge,
                "soft_migrate_entry": self.migrate,
            },
        )
        handler = self.hass.services.handlers[
            (services.DOMAIN, services.SERVICE_REBUILD_REGISTRY)
        ]
        await handler(FakeServiceCall(data))

    async def rejected(self, **data: Any) -> ServiceValidationError:
        """Run the action, expect wrong input, and check that nothing ran."""

        with pytest.raises(ServiceValidationError) as excinfo:
            await self.call(**data)
        for spy in (self.unload, self.setup, self.reload, self.purge, self.migrate):
            spy.assert_not_awaited()
        error: ServiceValidationError = excinfo.value
        return error

    async def failed(self, **data: Any) -> HomeAssistantError:
        """Run the action and return the error for entries that failed."""

        with pytest.raises(HomeAssistantError) as excinfo:
            await self.call(**data)
        assert not isinstance(excinfo.value, ServiceValidationError)
        assert excinfo.value.translation_key == "rebuild_registry_failed"
        error: HomeAssistantError = excinfo.value
        return error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "shown"), [("rebuidl", "rebuidl"), ("", ""), (False, "false")]
)
async def test_rebuild_rejects_an_unknown_mode(
    monkeypatch: pytest.MonkeyPatch, mode: Any, shown: str
) -> None:
    """A typing error or an empty value must not start the removing mode."""

    error = await _RebuildWorld(monkeypatch).rejected(mode=mode)

    assert error.translation_key == "rebuild_registry_invalid_mode"
    assert error.translation_placeholders == {"mode": shown}


@pytest.mark.asyncio
@pytest.mark.parametrize("data", [{}, {"mode": None}])
async def test_rebuild_without_a_mode_uses_the_default(
    monkeypatch: pytest.MonkeyPatch, data: dict[str, Any]
) -> None:
    """A missing mode is the documented default, not wrong input."""

    world = _RebuildWorld(monkeypatch)

    await world.call(entry_id="first", **data)

    world.purge.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("data", "ids"),
    [
        ({"entry_id": "gone"}, "gone"),
        ({"entry_id": ["first", "gone"]}, "gone"),
        ({"entry_id": 7}, "7"),
        ({"device_ids": "gone"}, "gone"),
        ({"device_ids": ["dev-second", "gone"]}, "gone"),
        ({"device_ids": 7}, "7"),
        ({"device_ids": ["dev-foreign"]}, "dev-foreign"),
        ({"entry_id": ["gone", "gone"], "device_ids": ["dev-gone"]}, "gone, dev-gone"),
    ],
)
async def test_rebuild_rejects_unknown_targets(
    monkeypatch: pytest.MonkeyPatch, data: dict[str, Any], ids: str
) -> None:
    """One unknown target stops the whole call, and the error names only it."""

    error = await _RebuildWorld(monkeypatch).rejected(**data)

    assert error.translation_key == "rebuild_registry_unknown_target"
    assert error.translation_placeholders == {"ids": ids}


@pytest.mark.asyncio
async def test_rebuild_without_entries_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without an entry there is nothing to rebuild, and the user is told."""

    error = await _RebuildWorld(monkeypatch, entry_ids=()).rejected()

    assert error.translation_key == "no_active_entry"
    assert error.translation_placeholders == {"active_count": "0", "total_count": "0"}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["rebuild", "migrate"])
async def test_rebuild_success_is_quiet(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """Known targets of both kinds are worked off once each, without an error."""

    world = _RebuildWorld(monkeypatch)

    await world.call(mode=mode, entry_id=["second", "first"], device_ids=["dev-second"])

    effect = world.setup if mode == "rebuild" else world.reload
    assert [call.args for call in effect.await_args_list] == [("second",), ("first",)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "disabled"), [("rebuild", ()), ("migrate", ()), ("migrate", ("first",))]
)
async def test_rebuild_reports_an_entry_that_did_not_load(
    monkeypatch: pytest.MonkeyPatch, mode: str, disabled: tuple[str, ...]
) -> None:
    """``False`` from Home Assistant is a failure.

    For a disabled entry it means that the entry could not be unloaded.
    """

    world = _RebuildWorld(monkeypatch, disabled=disabled)
    world.setup.return_value = False
    world.reload.return_value = False

    error = await world.failed(mode=mode, entry_id="first")

    assert error.translation_placeholders == {"entry_ids": "first"}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["rebuild", "migrate"])
async def test_rebuild_works_off_every_entry_before_it_raises(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """The failure of one account does not keep the other from being rebuilt."""

    world = _RebuildWorld(monkeypatch)
    effect = world.setup if mode == "rebuild" else world.reload
    effect.side_effect = [False, True]

    error = await world.failed(mode=mode, entry_id=["first", "second"])

    assert error.translation_placeholders == {"entry_ids": "first"}
    assert [call.args for call in effect.await_args_list] == [("first",), ("second",)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "step", ["unload_false", "unload_raises", "purge", "migration", "setup_raises"]
)
async def test_rebuild_reports_each_failing_step(
    monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """Every step that can fail ends in the error of the action."""

    world = _RebuildWorld(monkeypatch)
    boom = RuntimeError("boom")
    if step == "unload_false":
        world.unload.return_value = False
    elif step == "unload_raises":
        world.unload.side_effect = boom
    elif step == "purge":
        world.purge.side_effect = boom
    elif step == "migration":
        world.migrate.side_effect = boom
    else:
        world.setup.side_effect = boom

    mode = "migrate" if step == "migration" else "rebuild"
    error = await world.failed(mode=mode, entry_id="first")

    assert error.translation_placeholders == {"entry_ids": "first"}
    if step == "migration":
        world.reload.assert_awaited_once_with("first")
    elif step == "purge":
        world.setup.assert_awaited_once_with("first")
    elif step.startswith("unload"):
        world.purge.assert_not_awaited()
        world.setup.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["rebuild", "migrate"])
async def test_rebuild_skips_an_entry_that_vanished_before_its_turn(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, mode: str
) -> None:
    """An entry removed while the call ran is no failure of the call."""

    world = _RebuildWorld(monkeypatch)
    first_step = world.unload if mode == "rebuild" else world.reload
    first_step.side_effect = [services.UnknownEntry("first"), True]

    await world.call(mode=mode, entry_id=["first", "second"])

    assert [call.args for call in first_step.await_args_list] == [
        ("first",),
        ("second",),
    ]
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.asyncio
async def test_migrate_skips_an_entry_that_vanished_during_its_migration(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An entry removed while its migration ran is no failure either."""

    world = _RebuildWorld(monkeypatch)
    world.migrate.side_effect = [services.UnknownEntry("first"), None]
    world.reload.side_effect = [services.UnknownEntry("first"), True]

    await world.call(mode="migrate", entry_id=["first", "second"])

    assert [call.args for call in world.reload.await_args_list] == [
        ("first",),
        ("second",),
    ]
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["rebuild", "migrate"])
async def test_rebuild_failure_names_no_account(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, mode: str
) -> None:
    """Home Assistant puts the entry title, often the account, in its errors."""

    world = _RebuildWorld(monkeypatch)
    boom = RuntimeError("entry 'someone@example.com' cannot be unloaded")
    world.unload.side_effect = boom
    world.reload.side_effect = boom
    world.migrate.side_effect = boom
    caplog.set_level(logging.INFO)

    error = await world.failed(mode=mode, entry_id="first")

    assert "someone@example.com" not in str(error)
    assert "RuntimeError" in caplog.text
    assert "someone@example.com" not in caplog.text
