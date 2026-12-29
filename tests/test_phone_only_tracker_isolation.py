# tests/test_phone_only_tracker_isolation.py
"""Phone-only account: a tracker without a shared_key stays isolated.

A confirmed phone-only entry (``DATA_PHONE_ONLY_ACCOUNT``) intentionally has no
``shared_key``. When a Find Hub tracker appears on that account it needs the
key, but its failure must not mark the whole poll cycle failed, hide the phones'
entities, or trigger account-wide reauth. Instead a Repairs issue tells the user
to run the login tool again and import the new ``secrets.json``. Importing a
bundle with a ``shared_key`` clears the flag and resolves the issue.
"""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import MagicMock

import pytest

from custom_components.googlefindmy import const
from custom_components.googlefindmy._reauth_reason import ReauthReasonCode
from custom_components.googlefindmy.const import (
    DATA_PHONE_ONLY_ACCOUNT,
    DATA_SECRET_BUNDLE,
    ISSUE_SHARED_KEY_MISSING_TRACKER,
    shared_key_missing_issue_id,
)
from custom_components.googlefindmy.coordinator import polling as polling_mod
from custom_components.googlefindmy.NovaApi.ExecuteAction.LocateTracker.decrypt_locations import (
    SharedKeyMismatchError,
    SharedKeyMissingError,
)

from .helpers.polling_mixin_stub import PollingStub


class _Entry:
    def __init__(self, data: dict[str, Any]) -> None:
        self.entry_id = "entry-phone-only"
        self.data = data
        self.options: dict[str, Any] = {}


def _make_stub(*, phone_only: bool) -> tuple[PollingStub, MagicMock, MagicMock]:
    data: dict[str, Any] = {"google_email": "user@example.com"}
    if phone_only:
        data[DATA_PHONE_ONLY_ACCOUNT] = True
    stub = PollingStub(config_entry=_Entry(data))
    stub._consecutive_decrypt_failures = 0
    stub._last_decrypt_reauth_monotonic = None
    stub._last_decrypt_error = None
    stub._monotonic = lambda: 1_000_000.0
    stub._set_auth_state = MagicMock()
    create_issue = MagicMock()
    delete_issue = MagicMock()
    return stub, create_issue, delete_issue


def _patch_issues(
    monkeypatch: pytest.MonkeyPatch, create: MagicMock, delete: MagicMock
) -> None:
    monkeypatch.setattr(polling_mod.ir, "async_create_issue", create)
    monkeypatch.setattr(polling_mod.ir, "async_delete_issue", delete)


def test_phone_only_missing_key_does_not_escalate_and_raises_repair_issue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tracker missing key on a phone-only entry: no counter, no auth, one issue."""
    stub, create, delete = _make_stub(phone_only=True)
    _patch_issues(monkeypatch, create, delete)
    err = SharedKeyMissingError("Shared key is missing")

    for _ in range(polling_mod._MAX_DECRYPT_FAILURES + 2):
        assert stub.note_decrypt_failure(stale=False, error=err, device="tag") is False

    assert stub._consecutive_decrypt_failures == 0
    stub._set_auth_state.assert_not_called()
    create.assert_called()
    args = create.call_args.args
    assert args[1] == const.DOMAIN
    assert args[2] == shared_key_missing_issue_id("entry-phone-only")
    assert (
        create.call_args.kwargs["translation_key"] == ISSUE_SHARED_KEY_MISSING_TRACKER
    )
    delete.assert_not_called()


def test_same_missing_key_without_phone_only_flag_still_escalates() -> None:
    """Tracker owner without the flag keeps the account-wide reauth path."""
    stub, _create, _delete = _make_stub(phone_only=False)
    err = SharedKeyMissingError("Shared key is missing")

    results = [
        stub.note_decrypt_failure(stale=False, error=err, device="tag")
        for _ in range(polling_mod._MAX_DECRYPT_FAILURES)
    ]
    assert results[-1] is True
    stub._set_auth_state.assert_called_once()


def test_wrong_key_on_phone_only_still_escalates() -> None:
    """A mismatch is an account-wide wrong key, not the phone-only expected gap."""
    stub, _create, _delete = _make_stub(phone_only=True)
    err = SharedKeyMismatchError("stale shared key")

    results = [
        stub.note_decrypt_failure(stale=False, error=err, device="tag")
        for _ in range(polling_mod._MAX_DECRYPT_FAILURES)
    ]
    assert results[-1] is True


def test_phone_only_tracker_does_not_fail_cycle_when_phone_decrypted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One phone decrypted, one tracker lacks the key: cycle stays successful."""
    stub, create, delete = _make_stub(phone_only=True)
    _patch_issues(monkeypatch, create, delete)
    err = SharedKeyMissingError("Shared key is missing")

    assert not stub._decrypt_failure_is_account_wide(
        err, cycle_had_successful_decrypt=True
    )
    cycle_failed, last_exception, reauth_exc = stub._finalize_cycle_decrypt_state(
        cycle_decrypt_error=err,
        cycle_had_successful_decrypt=True,
        cycle_had_stale_key=False,
        cycle_failed=False,
        last_exception=None,
    )
    assert cycle_failed is False
    assert last_exception is None
    assert reauth_exc is None
    assert stub._consecutive_decrypt_failures == 0
    stub._set_auth_state.assert_not_called()
    create.assert_called_once()
    delete.assert_not_called()


def test_phone_only_tracker_isolated_even_without_sibling_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even when no sibling decrypted this cycle, the phone-only gap is local."""
    stub, create, delete = _make_stub(phone_only=True)
    _patch_issues(monkeypatch, create, delete)
    err = SharedKeyMissingError("Shared key is missing")

    assert stub._decrypt_failure_is_account_wide(err, False, False) is False
    cycle_failed, last_exception, reauth_exc = stub._finalize_cycle_decrypt_state(
        cycle_decrypt_error=err,
        cycle_had_successful_decrypt=False,
        cycle_had_stale_key=False,
        cycle_failed=False,
        last_exception=None,
    )
    assert cycle_failed is False
    assert last_exception is None
    assert reauth_exc is None
    create.assert_called_once()


def test_importing_shared_key_clears_phone_only_flag_and_repair_issue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bundle with shared_key clears the flag; the next success deletes issue."""
    stub, create, delete = _make_stub(phone_only=True)
    _patch_issues(monkeypatch, create, delete)
    merged = stub._is_phone_only_confirmed()
    assert merged is True

    # Simulate persisting a bundle that carries a shared_key: the flag is popped.
    from custom_components.googlefindmy import config_flow

    persisted = config_flow._persist_secrets_bundle(
        {"shared_key": "AA", "owner_key": "BB"}, "aas_et/token"
    )
    assert DATA_PHONE_ONLY_ACCOUNT not in persisted
    updated = {**stub.config_entry.data, **persisted}
    config_flow._clear_stale_phone_only_flag(updated, persisted)
    assert DATA_PHONE_ONLY_ACCOUNT not in updated
    assert DATA_SECRET_BUNDLE in updated
    assert updated[DATA_SECRET_BUNDLE]["shared_key"] == "AA"

    # The reloaded entry no longer has the flag: a successful decrypt clears it.
    stub.config_entry.data = updated
    assert stub._is_phone_only_confirmed() is False
    stub.note_background_decrypt_success()
    delete.assert_called_with(
        stub.hass,
        const.DOMAIN,
        shared_key_missing_issue_id("entry-phone-only"),
    )


def test_poll_reauth_passes_decrypt_code_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Poll-cycle reauth caused by a stale key carries the reauth_code context."""
    stub, _create, _delete = _make_stub(phone_only=False)
    entry = stub.config_entry
    entry.async_start_reauth = MagicMock()
    exc = Exception("decrypt stale")
    exc.reauth_code = ReauthReasonCode.DECRYPT_STALE_KEY  # type: ignore[attr-defined]
    stub.record_reauth_reason = MagicMock()

    stub._request_poll_reauth(exc)  # type: ignore[arg-type]

    entry.async_start_reauth.assert_called_once_with(
        stub.hass,
        context={"reauth_code": str(ReauthReasonCode.DECRYPT_STALE_KEY)},
    )


def test_poll_reauth_token_cause_has_no_decrypt_context() -> None:
    """An expired-token reauth keeps the plain call so key-less reauth is allowed."""
    stub, _create, _delete = _make_stub(phone_only=True)
    entry = stub.config_entry
    entry.async_start_reauth = MagicMock()
    exc = Exception("token expired")
    exc.reauth_code = ReauthReasonCode.UNKNOWN  # type: ignore[attr-defined]
    stub.record_reauth_reason = MagicMock()

    stub._request_poll_reauth(exc)  # type: ignore[arg-type]

    entry.async_start_reauth.assert_called_once_with(stub.hass)


def test_repair_issue_deleted_when_last_missing_key_tracker_is_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The issue stays until no tracker on the account still needs the key."""
    stub, create, delete = _make_stub(phone_only=True)
    _patch_issues(monkeypatch, create, delete)
    err = SharedKeyMissingError("missing")

    stub.note_decrypt_failure(
        stale=False, error=err, device="Tracker A", device_id="tracker-a"
    )
    stub.note_decrypt_failure(
        stale=False, error=err, device="Tracker B", device_id="tracker-b"
    )
    assert set(stub._shared_key_missing_tracker_ids) == {"tracker-a", "tracker-b"}

    stub._forget_owner_key_version_gaps("tracker-a")
    delete.assert_not_called()
    stub._forget_owner_key_version_gaps("tracker-b")
    delete.assert_called_once_with(
        stub.hass,
        const.DOMAIN,
        shared_key_missing_issue_id("entry-phone-only"),
    )
    assert stub._shared_key_missing_tracker_ids == set()


def test_repair_issue_deleted_when_fresh_list_drops_missing_key_tracker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A complete fresh device list without the tracker retires the issue."""
    stub, create, delete = _make_stub(phone_only=True)
    _patch_issues(monkeypatch, create, delete)
    err = SharedKeyMissingError("missing")

    stub.note_decrypt_failure(
        stale=False, error=err, device="Tracker A", device_id="tracker-a"
    )
    stub._retain_owner_key_version_gaps({"phone-1"})

    delete.assert_called_once_with(
        stub.hass,
        const.DOMAIN,
        shared_key_missing_issue_id("entry-phone-only"),
    )


def test_phone_only_missing_key_logs_one_nameless_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Only the first failure warns; repeats stay at debug and never name it."""
    stub, create, delete = _make_stub(phone_only=True)
    _patch_issues(monkeypatch, create, delete)
    err = SharedKeyMissingError("missing")

    with caplog.at_level(logging.DEBUG, logger=polling_mod.__name__):
        stub.note_decrypt_failure(
            stale=False, error=err, device="Secret Tracker Name", device_id="tracker-a"
        )
        stub.note_decrypt_failure(
            stale=False, error=err, device="Secret Tracker Name", device_id="tracker-a"
        )

    messages = [record.getMessage() for record in caplog.records]
    assert all("Secret Tracker Name" not in message for message in messages)
    warnings = [
        record for record in caplog.records if record.levelno >= logging.WARNING
    ]
    assert len(warnings) == 1
    assert "shared_key" in warnings[0].getMessage()
    assert create.call_count == 2


def test_unload_and_removal_helper_deletes_missing_key_issue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The entry cleanup deletes the per-entry missing-key issue."""
    import importlib

    integration_init = importlib.import_module("custom_components.googlefindmy")

    from types import SimpleNamespace

    delete = MagicMock()
    issue_id = shared_key_missing_issue_id("entry-phone-only")
    monkeypatch.setattr(
        integration_init.ir,
        "async_get",
        MagicMock(
            return_value=SimpleNamespace(
                issues={(const.DOMAIN, issue_id): {"issue_id": issue_id}}
            )
        ),
    )
    monkeypatch.setattr(integration_init.ir, "async_delete_issue", delete)
    hass = MagicMock()

    integration_init._async_delete_shared_key_missing_issue(
        hass, "entry-phone-only", "unload"
    )

    delete.assert_called_once_with(
        hass, const.DOMAIN, shared_key_missing_issue_id("entry-phone-only")
    )


@pytest.mark.asyncio
async def test_reconfigure_keeps_phone_only_flag() -> None:
    """Changing options through reconfigure must not drop phone_only_account."""
    from custom_components.googlefindmy import config_flow
    from custom_components.googlefindmy.const import CONF_GOOGLE_EMAIL

    class _ReconfigEntry:
        entry_id = "entry-phone-only"
        unique_id = None
        title = "phoneonly@example.com"
        data = {
            CONF_GOOGLE_EMAIL: "phoneonly@example.com",
            DATA_PHONE_ONLY_ACCOUNT: True,
        }
        options: dict[str, Any] = {}
        subentries: dict[str, Any] = {}

    entry = _ReconfigEntry()

    class _ConfigEntries:
        def async_get_entry(self, entry_id: str) -> Any:
            return entry if entry_id == entry.entry_id else None

    class _Hass:
        config_entries = _ConfigEntries()

    flow = config_flow.ConfigFlow()
    flow.hass = _Hass()  # type: ignore[assignment]
    flow.context = {
        "entry_id": entry.entry_id,
        "source": getattr(config_flow, "SOURCE_RECONFIGURE", "reconfigure"),
    }

    result = await flow.async_step_reconfigure()

    assert result["step_id"] == "reconfigure"
    assert flow._auth_data[DATA_PHONE_ONLY_ACCOUNT] is True
