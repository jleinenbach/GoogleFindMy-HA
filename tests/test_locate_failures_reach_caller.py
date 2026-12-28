# tests/test_locate_failures_reach_caller.py
"""A failed manual locate reaches the caller of the action."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from types import MethodType
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

import custom_components.googlefindmy.api as api_module
from custom_components.googlefindmy import services
from custom_components.googlefindmy.coordinator import locate, polling
from custom_components.googlefindmy.NovaApi import nova_request
from custom_components.googlefindmy.NovaApi.ExecuteAction.LocateTracker import (
    decrypt_locations,
    location_request,
)
from tests.helpers.config_entries_stub import make_config_entry
from tests.helpers.locate_mixin_stub import LocateStub
from tests.test_location_request_not_accepted import (
    _SenderTokenCache,
    _TokenFcmReceiver,
)
from tests.test_services_handler_contracts import (
    _FakeCall,
    _locate_handlers,
    full_ctx,  # noqa: F401 - fixture
)


def _version_gap() -> Exception:
    return decrypt_locations.OwnerKeyVersionUnavailableError(
        required_version=3, current_version=2, bundle_versions=(), remedy="vault"
    )


# How a case fails: "nova" at the request, "push" while decrypting the answer.
_ACCOUNT_CASES: dict[str, tuple[str, Callable[[], Exception], str]] = {
    "sign_in_expired": (
        "nova",
        lambda: nova_request.NovaAuthPermanentError(401, "x"),
        "locate_sign_in_rejected",
    ),
    "forbidden": (
        "nova",
        lambda: nova_request.NovaAuthError(403, "x"),
        "locate_sign_in_rejected",
    ),
    "device_removed": (
        "nova",
        lambda: nova_request.NovaAuthError(404, "x"),
        "locate_request_rejected",
    ),
    "key_version_gap": ("push", _version_gap, "locate_key_unavailable"),
    "key_outdated": (
        "push",
        lambda: decrypt_locations.StaleOwnerKeyError("x"),
        "locate_key_unavailable",
    ),
    "key_lookup_transient": (
        "push",
        lambda: decrypt_locations.OwnerKeyLookupTransientError("x"),
        "locate_not_readable",
    ),
    "key_derivation": (
        "push",
        lambda: decrypt_locations.DecryptionError("x"),
        "locate_key_unavailable",
    ),
    "shared_key_mismatch": (
        "push",
        lambda: decrypt_locations.SharedKeyMismatchError("x"),
        "locate_key_unavailable",
    ),
    "shared_key_missing": (
        "push",
        lambda: decrypt_locations.SharedKeyMissingError("x"),
        "locate_key_unavailable",
    ),
    "own_reports_unreadable": (
        "push",
        lambda: decrypt_locations.OwnReportIdentityMismatchError("x"),
        "locate_key_unavailable",
    ),
    "owner_key_sign_in": (
        "push",
        lambda: decrypt_locations.OwnerKeyInvalidError("x"),
        "locate_sign_in_rejected",
    ),
}


class _Receiver(_TokenFcmReceiver):
    """Hands the registered callback back, so a test can deliver a push."""

    callback: Any = None

    async def async_register_for_location_updates(
        self, _device_id: str, callback: Any
    ) -> str:
        self.callback = callback
        return "token"

    def get_entry_fcm_token(self, *_args: Any, **_kwargs: Any) -> str:
        return "token"


def _api(monkeypatch: pytest.MonkeyPatch, how: str, error: Exception | None) -> Any:
    """Return the real API above a transport that fails in the way ``how`` names."""
    receiver = _Receiver()
    api = api_module.GoogleFindMyAPI(cache=_SenderTokenCache())
    monkeypatch.setattr(location_request, "_FCM_ReceiverGetter", lambda *_a: receiver)
    monkeypatch.setattr(location_request, "create_location_request", lambda *a, **k: "")

    async def _send(*_args: Any, **_kwargs: Any) -> str:
        if how == "nova":
            assert error is not None
            raise error
        if how != "timeout":
            receiver.callback("OTHER" if how == "foreign" else "CANON", "00")
        return ""

    monkeypatch.setattr(location_request, "async_nova_request", _send)
    if how == "timeout":
        monkeypatch.setattr(location_request, "LOCATION_REQUEST_TIMEOUT_S", 0.01)
    monkeypatch.setattr(location_request, "_import_decoder_module", Mock)
    monkeypatch.setattr(
        decrypt_locations,
        "async_decrypt_location_response_locations",
        AsyncMock(side_effect=error if how == "push" else None, return_value=[]),
    )
    return api


def _coordinator(api: Any) -> LocateStub:
    coordinator = LocateStub(config_entry=make_config_entry(entry_id="entry"))
    coordinator.api = api
    coordinator.note_decrypt_failure = MagicMock(return_value=False)
    return coordinator


async def _call(
    ctx: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    coordinator: LocateStub,
    service: str = services.SERVICE_LOCATE_DEVICE,
    **data: Any,
) -> None:
    handlers = _locate_handlers(
        ctx, monkeypatch, AsyncMock(side_effect=coordinator.async_locate_device)
    )
    await handlers[service](_FakeCall({"device_id": "dev1", **data}))


def _assert_error(err: HomeAssistantError, key: str) -> None:
    assert not isinstance(err, ServiceValidationError)
    assert err.translation_domain == services.DOMAIN
    assert err.translation_key == key
    assert err.translation_placeholders is not None
    assert err.translation_placeholders["device_id"] == "dev1"
    strings = json.loads(
        (Path(services.__file__).parent / "strings.json").read_text(encoding="utf-8")
    )
    template = strings["exceptions"][key]["message"]
    assert str(err) == template.format(**err.translation_placeholders)


@pytest.mark.parametrize(
    "service", [services.SERVICE_LOCATE_DEVICE, services.SERVICE_LOCATE_EXTERNAL]
)
@pytest.mark.parametrize("case", _ACCOUNT_CASES)
@pytest.mark.asyncio
async def test_failed_locate_reaches_the_service_caller(
    monkeypatch: pytest.MonkeyPatch,
    full_ctx: dict[str, Any],  # noqa: F811
    case: str,
    service: str,
) -> None:
    """Each failure the coordinator classifies ends the action with its text."""
    how, make, key = _ACCOUNT_CASES[case]
    coordinator = _coordinator(_api(monkeypatch, how, make()))
    with pytest.raises(HomeAssistantError) as excinfo:
        await _call(full_ctx, monkeypatch, coordinator, service)
    _assert_error(excinfo.value, key)
    assert coordinator._locate_inflight == set()
    assert not coordinator._get_device_lock("CANON").locked()


def _subclasses(cls: type[Exception]) -> set[type[Exception]]:
    found = {cls}
    for sub in cls.__subclasses__():
        found |= _subclasses(sub)
    return {c for c in found if c.__module__.startswith(services.__package__ or "")}


def test_every_decryption_failure_has_a_reason() -> None:
    """A new subclass of ``DecryptionError`` needs a deliberate line of its own."""
    assert set(locate._DECRYPTION_FAILURE_REASONS) == _subclasses(
        locate.DecryptionError
    )


@pytest.mark.asyncio
async def test_decryption_advice_ignores_the_escalation_cooldown(
    monkeypatch: pytest.MonkeyPatch,
    full_ctx: dict[str, Any],  # noqa: F811
) -> None:
    """A wrong shared key gets the same advice before and after the escalation."""
    error = decrypt_locations.SharedKeyMismatchError("x")
    coordinator = _coordinator(_api(monkeypatch, "push", error))
    coordinator._consecutive_decrypt_failures = 0
    coordinator._last_decrypt_reauth_monotonic = None
    coordinator._monotonic = lambda: 100.0
    coordinator._set_crypto_status = MagicMock()
    coordinator._delete_resolved_owner_key_version_issues = MagicMock()
    coordinator.note_decrypt_failure = MethodType(
        polling.PollingOperations.note_decrypt_failure, coordinator
    )
    keys = []
    for _attempt in range(6):
        coordinator._locate_requested_mono = None
        with pytest.raises(HomeAssistantError) as excinfo:
            await _call(full_ctx, monkeypatch, coordinator)
        keys.append(excinfo.value.translation_key)
    # The third failure escalates and keeps its own error.
    assert keys == [
        "locate_key_unavailable",
        "locate_key_unavailable",
        "locate_failed",
        "locate_key_unavailable",
        "locate_key_unavailable",
        # Threshold reached again, but inside the escalation cooldown.
        "locate_key_unavailable",
    ]


@pytest.mark.asyncio
async def test_push_pause_reaches_the_service_caller(
    monkeypatch: pytest.MonkeyPatch,
    full_ctx: dict[str, Any],  # noqa: F811
) -> None:
    """A locate during the pause after a push failure is an error, unsent."""
    api = Mock(async_get_device_location=AsyncMock())
    coordinator = _coordinator(api)
    coordinator._api_push_ready = MagicMock(return_value=False)
    coordinator._push_cooldown_until = float("inf")
    with pytest.raises(HomeAssistantError) as excinfo:
        await _call(full_ctx, monkeypatch, coordinator)
    _assert_error(excinfo.value, "locate_request_not_accepted")
    api.async_get_device_location.assert_not_awaited()


@pytest.mark.parametrize("case", _ACCOUNT_CASES)
@pytest.mark.asyncio
async def test_failed_locate_from_the_button_ends_quietly(
    monkeypatch: pytest.MonkeyPatch,
    full_ctx: dict[str, Any],  # noqa: F811
    case: str,
) -> None:
    """The button does not wait, so an error would only log a traceback."""
    how, make, _key = _ACCOUNT_CASES[case]
    coordinator = _coordinator(_api(monkeypatch, how, make()))
    await _call(full_ctx, monkeypatch, coordinator, origin="button")


@pytest.mark.parametrize(
    ("case", "auth_failed", "noted", "refreshed", "decrypt"),
    [
        ("sign_in_expired", True, 0, 1, []),
        ("forbidden", True, 1, 0, []),
        ("device_removed", False, 1, 0, []),
        ("key_version_gap", False, 1, 0, [False]),
        ("key_outdated", False, 1, 0, [True]),
        ("key_lookup_transient", False, 1, 0, []),
        ("key_derivation", False, 1, 0, [False]),
        ("owner_key_sign_in", False, 1, 0, [False]),
    ],
)
@pytest.mark.asyncio
async def test_failed_locate_changes_no_account_state(  # noqa: PLR0913
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    auth_failed: bool,
    noted: int,
    refreshed: int,
    decrypt: list[bool],
) -> None:
    """Auth state, counters and refresh stay as they were with an empty result."""
    how, make, _key = _ACCOUNT_CASES[case]
    coordinator = _coordinator(_api(monkeypatch, how, make()))
    try:
        await coordinator.async_locate_device("CANON")
    except Exception:  # noqa: BLE001 - the outcome is the subject of other tests
        pass
    states = [c.kwargs["failed"] for c in coordinator._set_auth_state.call_args_list]
    assert states == ([True] if auth_failed else [])
    assert coordinator.note_error.call_count == noted
    assert coordinator.async_request_refresh.await_count == refreshed
    stale = [c.kwargs["stale"] for c in coordinator.note_decrypt_failure.call_args_list]
    assert stale == decrypt
    assert coordinator.record_reauth_reason.call_args_list == []


@pytest.mark.parametrize("how", ["timeout", "foreign", "nothing"])
@pytest.mark.asyncio
async def test_a_quiet_tracker_raises_nothing(
    monkeypatch: pytest.MonkeyPatch,
    full_ctx: dict[str, Any],  # noqa: F811
    how: str,
) -> None:
    """No answer, an answer for another device and an empty answer stay quiet."""
    coordinator = _coordinator(_api(monkeypatch, how, None))
    await _call(full_ctx, monkeypatch, coordinator)
    assert coordinator._locate_requested_mono is not None
