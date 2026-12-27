# custom_components/googlefindmy/number.py
"""Number entities for Google Find My tracker subentries.

One configuration number per tracker: **Location poll interval**, in minutes.
It shows the interval the schedule of the tracker runs on
(``effective_tracker_poll_interval``), so a value raised to the account floor
``min_poll_interval`` is visible as such. Setting it stores the tracker's own
interval in the entry options and moves the wake-up time of the account.

Design notes
------------
* The state lives in the entry options (``tracker_poll_intervals``); the
  coordinator owns reading and writing them. The entity holds no state of its
  own, so a restart needs no ``RestoreNumber``.
* Writing the options never reloads the entry: the options update listener
  only reloads on changed credentials.
* The lower bound is the larger of the per-tracker minimum and the account's
  ``min_poll_interval``, rounded up to whole minutes; both tracker classes
  share it, because the phone route answers within a second of its request.
  Home Assistant checks the bounds before ``async_set_native_value`` runs.
* ``next_automatic_poll`` and ``last_automatic_interval_s`` change with every
  request and stay out of the recorder. Excluding an attribute does not save
  the recorder row of a changed state, so ``next_automatic_poll`` keeps its
  value while it means the same request (``_steady_next_poll``).
"""

from __future__ import annotations

import logging
import math
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from homeassistant.components.number import NumberEntityDescription, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    DEFAULT_MIN_POLL_INTERVAL,
    DOMAIN,
    TRACKER_POLL_INTERVAL_MAX_S,
    TRACKER_POLL_INTERVAL_MIN_S,
    poll_interval_min_to_s,
    poll_interval_s_to_min,
)
from .entity import GoogleFindMyDeviceEntity
from .ha_typing import NumberEntity, callback
from .tracker_config_entities import async_setup_tracker_config_entities

if TYPE_CHECKING:
    # Annotation only: a module-level binding would make this module one more
    # holder of the coordinator class (tests/test_guard_coordinator_identity.py).
    from .coordinator import GoogleFindMyCoordinator

_LOGGER = logging.getLogger(__name__)

# Setting a value writes the entry options; serialize writes per platform.
PARALLEL_UPDATES = 1

_FEATURE = "number"
POLL_INTERVAL_KEY = "location_poll_interval"

# Two readings of the next request closer than this mean the same moment: the
# conversion from the monotonic to the wall clock varies by microseconds.
_SAME_POLL_TOLERANCE_S = 1.0

POLL_INTERVAL_DESCRIPTION = NumberEntityDescription(
    key=POLL_INTERVAL_KEY,
    translation_key=POLL_INTERVAL_KEY,
    entity_category=EntityCategory.CONFIG,
    native_max_value=TRACKER_POLL_INTERVAL_MAX_S // 60,
    native_step=1,
    mode=NumberMode.BOX,
    native_unit_of_measurement=UnitOfTime.MINUTES,
)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
    *,
    config_subentry_id: str | None = None,
) -> None:
    """Set up the per-tracker poll interval numbers."""
    await async_setup_tracker_config_entities(
        hass,
        config_entry,
        async_add_entities,
        config_subentry_id=config_subentry_id,
        feature=_FEATURE,
        unique_id_suffix=POLL_INTERVAL_KEY,
        entity_factory=GoogleFindMyPollIntervalNumber,
        register_recovery=lambda manager: manager.register_number_platform,
        logger=_LOGGER,
        log_owner="Number setup",
    )


class GoogleFindMyPollIntervalNumber(GoogleFindMyDeviceEntity, NumberEntity):
    """Set the automatic poll interval of one tracker, in minutes."""

    entity_description = POLL_INTERVAL_DESCRIPTION
    _attr_entity_registry_enabled_default = True
    _attr_has_entity_name = True
    _attr_should_poll = False
    _unrecorded_attributes = frozenset(
        {"next_automatic_poll", "last_automatic_interval_s"}
    )
    _shown_next_poll: datetime | None = None

    def __init__(
        self,
        coordinator: GoogleFindMyCoordinator,
        device: dict[str, Any],
        fallback_label: str | None,
        *,
        subentry_key: str,
        subentry_identifier: str,
    ) -> None:
        super().__init__(
            coordinator,
            device,
            subentry_key=subentry_key,
            subentry_identifier=subentry_identifier,
            fallback_label=fallback_label,
        )
        self._attr_unique_id = self.build_unique_id(
            DOMAIN,
            self.entry_id,
            subentry_identifier,
            self.device_id,
            POLL_INTERVAL_KEY,
            separator="_",
        )

    @property
    def available(self) -> bool:
        """Available while the tracker is known, present or not."""
        return self.coordinator_has_device()

    @property
    def native_min_value(self) -> float:
        """Return the smallest interval in minutes the schedule can run on."""
        floor = getattr(
            self.coordinator, "min_poll_interval", DEFAULT_MIN_POLL_INTERVAL
        )
        return float(
            poll_interval_s_to_min(max(TRACKER_POLL_INTERVAL_MIN_S, int(floor)))
        )

    @property
    def native_value(self) -> float:
        """Return the interval the schedule of the tracker runs on, in minutes."""
        seconds = self.coordinator.effective_tracker_poll_interval(self.device_id)
        return float(poll_interval_s_to_min(seconds))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the next automatic request and the last measured interval."""
        next_poll = self._steady_next_poll(
            self.coordinator.next_automatic_poll_utc(self.device_id)
        )
        return {
            "next_automatic_poll": None if next_poll is None else next_poll.isoformat(),
            "last_automatic_interval_s": self.coordinator.last_automatic_poll_gap_s(
                self.device_id
            ),
        }

    def _steady_next_poll(self, next_poll: datetime | None) -> datetime | None:
        """Return the shown time while ``next_poll`` means the same request.

        That is the case within ``_SAME_POLL_TOLERANCE_S``, and while the tracker
        is due and waits: the coordinator then answers "now" on every call, but
        the tracker may be asked since the shown time; a wall clock set forward
        does not change that, nor does a new interval under which the tracker is
        still due. Any other time is shown at once, also when a clock
        set back would leave the shown time in the future. The comparison is
        always with the shown time, so small differences cannot add up.
        """
        shown = self._shown_next_poll
        if shown is not None and next_poll is not None:
            now = datetime.fromtimestamp(time.time(), tz=UTC)
            if (
                abs((next_poll - shown).total_seconds()) <= _SAME_POLL_TOLERANCE_S
                or max(next_poll, shown) <= now
            ):
                return shown
        self._shown_next_poll = next_poll
        return next_poll

    async def async_set_native_value(self, value: float) -> None:
        """Store ``value`` minutes as the tracker's own poll interval.

        Home Assistant checks only the bounds, not ``native_step``: a service
        call may send 7.9 or ``nan``. Such a value is rejected instead of cut
        to whole minutes, so the stored interval is always the one asked for.
        """
        if not math.isfinite(value) or not float(value).is_integer():
            raise ServiceValidationError(
                f"The location poll interval must be a whole number of minutes; "
                f"{value} is not.",
                translation_domain=DOMAIN,
                translation_key="poll_interval_not_whole_minutes",
                translation_placeholders={"value": str(value)},
            )
        self.coordinator.async_set_tracker_poll_interval(
            self.device_id, poll_interval_min_to_s(int(value))
        )
        self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Refresh device metadata and propagate state updates."""
        if not self.available:
            # Core reads no attributes now; a request may pass unseen meanwhile.
            self._shown_next_poll = None
        self.refresh_device_label_from_coordinator(log_prefix="PollInterval")
        self.async_write_ha_state()
