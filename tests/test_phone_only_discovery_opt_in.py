# tests/test_phone_only_discovery_opt_in.py
"""Discovery dialogs require the phone-only opt-in for key-less bundles."""

from __future__ import annotations

import inspect
from typing import Any

import pytest
from homeassistant.helpers import frame

from custom_components.googlefindmy import config_flow
from custom_components.googlefindmy.const import (
    CONF_GOOGLE_EMAIL,
    DATA_PHONE_ONLY_ACCOUNT,
    DATA_SECRET_BUNDLE,
)
from tests.helpers.config_flow import (
    ConfigEntriesDomainUniqueIdLookupMixin,
    attach_config_entries_flow_manager,
    prepare_flow_hass_config_entries,
)


def _payload(*, with_key: bool) -> dict[str, Any]:
    secrets: dict[str, Any] = {
        "google_email": "discovery@example.com",
        "aas_token": "aas_et/DISCOVERY",
    }
    if with_key:
        secrets["shared_key"] = "AA"
    return {"secrets_json": secrets}


def _make_flow(monkeypatch: pytest.MonkeyPatch) -> Any:
    async def _fake_pick(*_args: Any, **_kwargs: Any) -> str:
        return "aas_et/DISCOVERY"

    monkeypatch.setattr(config_flow, "async_pick_working_token", _fake_pick)

    class _ConfigEntries(ConfigEntriesDomainUniqueIdLookupMixin):
        def __init__(self) -> None:
            attach_config_entries_flow_manager(self)

        def async_entries(self, domain: str) -> list[Any]:
            return []

        def async_get_subentries(self, _entry_id: str) -> list[Any]:
            return []

    class _FlowHass:
        def __init__(self) -> None:
            prepare_flow_hass_config_entries(self, _ConfigEntries, frame_module=frame)

    flow = config_flow.ConfigFlow()
    flow.hass = _FlowHass()  # type: ignore[assignment]
    flow.context = {}
    return flow


async def _await(result: Any) -> Any:
    if inspect.isawaitable(result):
        result = await result
    assert isinstance(result, dict)
    return result


@pytest.mark.asyncio
async def test_ingest_rejects_keyless_without_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shared ingest helper refuses an unconfirmed key-less bundle."""
    flow = _make_flow(monkeypatch)
    payload = config_flow._normalize_and_validate_discovery_payload(
        _payload(with_key=False)
    )
    with pytest.raises(config_flow.DiscoveryFlowError) as exc_info:
        await config_flow._ingest_discovery_credentials(
            flow, payload, phone_only_confirmed=False
        )
    assert exc_info.value.reason == "keys_missing"

    auth_data, _updates = await config_flow._ingest_discovery_credentials(
        flow, payload, phone_only_confirmed=True
    )
    assert auth_data[DATA_PHONE_ONLY_ACCOUNT] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [False, True])
async def test_discovery_card_requires_tick_and_sets_flag(
    monkeypatch: pytest.MonkeyPatch, confirmed: bool
) -> None:
    """The card re-asks with keys_missing until ticked; a tick sets the flag."""
    flow = _make_flow(monkeypatch)
    card = await flow.async_step_discovery(_payload(with_key=False))
    card = await _await(card)
    assert card["step_id"] == "discovery_confirm"

    result = await _await(
        flow.async_step_discovery_confirm(
            {config_flow._FIELD_CONFIRM_PHONE_ONLY: True} if confirmed else {}
        )
    )
    if not confirmed:
        assert result["type"] == "form"
        assert result["step_id"] == "discovery_confirm"
        assert result.get("errors") == {"base": "keys_missing"}
        assert flow._pending_discovery_payload is not None
        return

    assert result["type"] == "form"
    assert result["step_id"] == "device_selection"
    assert flow._auth_data[DATA_PHONE_ONLY_ACCOUNT] is True
    assert "shared_key" not in flow._auth_data[DATA_SECRET_BUNDLE]


@pytest.mark.asyncio
async def test_discovery_card_with_shared_key_does_not_set_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bundle that carries shared_key imports without the phone-only flag."""
    flow = _make_flow(monkeypatch)
    card = await flow.async_step_discovery(_payload(with_key=True))
    card = await _await(card)
    result = await _await(
        flow.async_step_discovery_confirm({config_flow._FIELD_CONFIRM_PHONE_ONLY: True})
    )
    assert result["type"] == "form"
    assert flow._auth_data.get(DATA_PHONE_ONLY_ACCOUNT) is None


@pytest.mark.asyncio
async def test_discovery_overwrite_requires_tick_for_keyless_bundle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The overwrite dialog re-asks until the phone-only opt-in is ticked."""
    flow = _make_flow(monkeypatch)
    payload = config_flow._normalize_and_validate_discovery_payload(
        _payload(with_key=False)
    )
    flow._pending_overwrite_payload = payload
    flow._pending_overwrite_auth = {
        CONF_GOOGLE_EMAIL: "discovery@example.com",
        DATA_SECRET_BUNDLE: dict(payload.secrets_bundle or {}),
    }

    result = await _await(
        flow.async_step_discovery_overwrite(
            {config_flow._FIELD_OVERWRITE_CREDENTIALS: True}
        )
    )
    assert result["type"] == "form"
    assert result["step_id"] == "discovery_overwrite"
    assert result.get("errors") == {"base": "keys_missing"}
    assert flow._pending_overwrite_payload is not None

    declined = await _await(
        flow.async_step_discovery_overwrite(
            {config_flow._FIELD_OVERWRITE_CREDENTIALS: False}
        )
    )
    assert declined["type"] == "abort"
    assert declined["reason"] == "credentials_kept"
    assert flow._pending_overwrite_payload is None


def _schema_keys(result: dict[str, Any]) -> set[Any]:
    schema = result.get("data_schema")
    if schema is None:
        return set()
    return {getattr(marker, "schema", marker) for marker in schema.schema}


@pytest.mark.asyncio
async def test_discovery_card_shows_phone_only_checkbox_only_without_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The checkbox appears on the card only when the bundle lacks the key."""
    flow = _make_flow(monkeypatch)
    keyless = await _await(flow.async_step_discovery(_payload(with_key=False)))
    keyed = await _await(flow.async_step_discovery(_payload(with_key=True)))
    assert config_flow._FIELD_CONFIRM_PHONE_ONLY in _schema_keys(keyless)
    assert config_flow._FIELD_CONFIRM_PHONE_ONLY not in _schema_keys(keyed)


@pytest.mark.asyncio
async def test_confirm_imports_when_newer_bundle_carries_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A card without a key continues when the newer file has the key."""
    flow = _make_flow(monkeypatch)
    await _await(flow.async_step_discovery(_payload(with_key=False)))
    fresh = config_flow._normalize_and_validate_discovery_payload(
        _payload(with_key=True)
    )
    calls: list[bool | None] = []

    async def _fake_freshest(
        payload: Any, auth_data: dict[str, Any], *, phone_only_confirmed: Any = None
    ) -> tuple[Any, dict[str, Any]]:
        calls.append(phone_only_confirmed)
        return fresh, {
            CONF_GOOGLE_EMAIL: fresh.email,
            DATA_SECRET_BUNDLE: dict(fresh.secrets_bundle or {}),
        }

    monkeypatch.setattr(flow, "_async_take_freshest_bundle", _fake_freshest)
    result = await _await(flow.async_step_discovery_confirm({}))
    assert calls == [None]
    assert result["type"] == "form"
    assert result["step_id"] == "device_selection"
    assert flow._auth_data.get(DATA_PHONE_ONLY_ACCOUNT) is None
    assert flow._auth_data[DATA_SECRET_BUNDLE]["shared_key"] == "AA"


@pytest.mark.asyncio
async def test_confirm_reshows_form_when_newer_bundle_is_still_keyless(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A newer file that still has no key re-shows the card with keys_missing."""
    flow = _make_flow(monkeypatch)
    await _await(flow.async_step_discovery(_payload(with_key=False)))
    fresh = config_flow._normalize_and_validate_discovery_payload(
        _payload(with_key=False)
    )
    calls: list[bool | None] = []

    async def _fake_freshest(
        payload: Any, auth_data: dict[str, Any], *, phone_only_confirmed: Any = None
    ) -> tuple[Any, dict[str, Any]]:
        calls.append(phone_only_confirmed)
        return fresh, {
            CONF_GOOGLE_EMAIL: fresh.email,
            DATA_SECRET_BUNDLE: dict(fresh.secrets_bundle or {}),
        }

    monkeypatch.setattr(flow, "_async_take_freshest_bundle", _fake_freshest)
    result = await _await(flow.async_step_discovery_confirm({}))
    assert calls == [None]
    assert result["type"] == "form"
    assert result["step_id"] == "discovery_confirm"
    assert result.get("errors") == {"base": "keys_missing"}
    assert config_flow._FIELD_CONFIRM_PHONE_ONLY in _schema_keys(result)
    assert flow.context["dismiss_protected"] is False
    assert flow._pending_discovery_payload is not None


@pytest.mark.asyncio
async def test_confirm_clears_dismiss_protection_on_rejected_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rejected card answer is not protected from being superseded."""
    flow = _make_flow(monkeypatch)
    await _await(flow.async_step_discovery(_payload(with_key=False)))
    result = await _await(flow.async_step_discovery_confirm({}))
    assert result.get("errors") == {"base": "keys_missing"}
    assert flow.context["dismiss_protected"] is False


@pytest.mark.asyncio
async def test_overwrite_card_hides_checkbox_when_key_present_or_tick_carried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Overwrite shows the phone-only box only for an unconfirmed key-less file."""
    flow = _make_flow(monkeypatch)
    keyed = config_flow._normalize_and_validate_discovery_payload(
        _payload(with_key=True)
    )
    flow._pending_overwrite_payload = keyed
    flow._pending_overwrite_auth = {
        CONF_GOOGLE_EMAIL: keyed.email,
        DATA_SECRET_BUNDLE: dict(keyed.secrets_bundle or {}),
    }
    keyed_form = await _await(flow.async_step_discovery_overwrite())
    assert config_flow._FIELD_CONFIRM_PHONE_ONLY not in _schema_keys(keyed_form)

    keyless = config_flow._normalize_and_validate_discovery_payload(
        _payload(with_key=False)
    )
    flow._pending_overwrite_payload = keyless
    flow._pending_overwrite_auth = {
        CONF_GOOGLE_EMAIL: keyless.email,
        DATA_SECRET_BUNDLE: dict(keyless.secrets_bundle or {}),
        DATA_PHONE_ONLY_ACCOUNT: True,
    }
    carried_form = await _await(flow.async_step_discovery_overwrite())
    assert config_flow._FIELD_CONFIRM_PHONE_ONLY not in _schema_keys(carried_form)


@pytest.mark.asyncio
async def test_overwrite_carries_phone_only_tick_from_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tick given on the card is enough for the overwrite dialog."""
    flow = _make_flow(monkeypatch)
    keyless = config_flow._normalize_and_validate_discovery_payload(
        _payload(with_key=False)
    )
    carried_auth = {
        CONF_GOOGLE_EMAIL: keyless.email,
        DATA_SECRET_BUNDLE: dict(keyless.secrets_bundle or {}),
        DATA_PHONE_ONLY_ACCOUNT: True,
    }
    flow._pending_overwrite_payload = keyless
    flow._pending_overwrite_auth = dict(carried_auth)
    calls: list[bool | None] = []

    async def _fake_freshest(
        payload: Any, auth_data: dict[str, Any], *, phone_only_confirmed: Any = None
    ) -> tuple[Any, dict[str, Any]]:
        calls.append(phone_only_confirmed)
        return payload, dict(auth_data)

    monkeypatch.setattr(flow, "_async_take_freshest_bundle", _fake_freshest)
    result = await _await(
        flow.async_step_discovery_overwrite(
            {config_flow._FIELD_OVERWRITE_CREDENTIALS: True}
        )
    )
    assert calls == [True]
    assert result["type"] == "form"
    assert result["step_id"] == "device_selection"
    assert flow._auth_data[DATA_PHONE_ONLY_ACCOUNT] is True
