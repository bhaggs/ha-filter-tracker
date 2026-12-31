"""Counts how long a filter's tracked entity has been running.

One tracker exists per filter with a usage sensor. It belongs to the config
entry rather than to an entity, so counting does not depend on any entity being
enabled, and the hours are known before the first entity is created.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    EVENT_HOMEASSISTANT_STOP,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, State, callback
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_track_entity_registry_updated_event,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from .const import (
    ATTR_HVAC_ACTION,
    CLIMATE_ACTIVE_ACTIONS,
    CLIMATE_ACTIVE_STATES,
    CONF_NAME,
    CONF_USAGE_LIMIT,
    CONF_USAGE_SENSOR,
    DOMAIN,
    ISSUE_MISSING_USAGE_SENSOR,
    get_missing_usage_sensor_issue_id,
    get_usage_update_signal,
)
from .tracker_data import (
    USAGE_SAVE_DELAY_SECONDS,
    async_load_usage_data,
    async_save_usage_data,
)

_LOGGER = logging.getLogger(__name__)

# How often entities refresh while the tracked entity is running. Usage grows
# continuously rather than changing on an event, so it needs a tick of its own.
# Nothing is written while the entity is idle.
USAGE_REFRESH_INTERVAL = timedelta(minutes=1)

# How often a run still in progress is committed to storage. Clean shutdowns and
# reloads commit it themselves, so this only bounds what a crash or power cut
# can lose. Nothing is written while the entity is idle.
USAGE_CHECKPOINT_INTERVAL = timedelta(minutes=15)


class UsageDataUnavailable(Exception):
    """Stored usage hours exist but could not be read."""


class UsageTracker:
    """Accumulates the running time of one filter's tracked entity.

    The only writer of the filter's usage store. Entities read from it, and
    refresh when it sends the filter's usage signal.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self._entry_id = entry.entry_id
        self._name: str = entry.data[CONF_NAME]
        self.entity_id: str = entry.data[CONF_USAGE_SENSOR]

        # Running hours after which the filter is due; None for no limit.
        self.limit_hours: float | None = entry.data.get(CONF_USAGE_LIMIT)
        # When the hours reached the limit, or None while they are below it.
        self.limit_reached_at: datetime | None = None

        self._accumulated_seconds: float = 0.0
        # Start of the running time not yet in _accumulated_seconds. Separate
        # from last_changed, which is shown to users as the last real change: a
        # checkpoint moves this one and must not move that one.
        self._counted_from: datetime | None = None

        self.last_changed: datetime | None = None
        self.sensor_state: str = STATE_UNAVAILABLE
        self.active: bool = False
        self.available: bool = False
        # None until the first check: a repair issue left over from a previous
        # run must be cleared even when the sensor turns out to be fine.
        self._missing: bool | None = None

        self._unsubscribe: list[CALLBACK_TYPE] = []

    @property
    def seconds(self) -> float:
        """Running time so far, including a run still in progress."""
        if self.active and self._counted_from:
            elapsed = (dt_util.utcnow() - self._counted_from).total_seconds()
            return self._accumulated_seconds + elapsed
        return self._accumulated_seconds

    @property
    def hours(self) -> float:
        """Running time so far in hours."""
        return self.seconds / 3600

    @property
    def hours_remaining(self) -> float | None:
        """Running time left before the limit, or None without one."""
        if self.limit_hours is None:
            return None
        return max(0.0, self.limit_hours - self.hours)

    async def async_start(self) -> None:
        """Load the stored hours and start following the tracked entity."""
        usage_data = await async_load_usage_data(self.hass, self._entry_id)
        if usage_data is None:
            # Carrying on would count from zero and save that over the real total.
            raise UsageDataUnavailable(
                f"Could not read stored usage hours for {self._entry_id}"
            )
        self._accumulated_seconds = usage_data["accumulated_seconds"]
        self.limit_reached_at = usage_data["limit_reached_at"]

        self._unsubscribe.append(
            async_track_state_change_event(
                self.hass, [self.entity_id], self._async_sensor_state_changed
            )
        )
        await self._async_reconcile()

        # Whether the tracked entity still exists is decided by the entity
        # registry, plus the state machine for entities it doesn't know. Only
        # check once HA has started: at boot the tracked entity's own
        # integration may simply not have loaded yet.
        self._unsubscribe += [
            async_track_entity_registry_updated_event(
                self.hass, self.entity_id, self._handle_registry_update
            ),
            async_at_started(self.hass, self._async_check_sensor_exists),
            async_track_time_interval(
                self.hass, self._async_handle_tick, USAGE_REFRESH_INTERVAL
            ),
            async_track_time_interval(
                self.hass, self._async_checkpoint, USAGE_CHECKPOINT_INTERVAL
            ),
            # Entries are not unloaded on shutdown, so async_stop does not run.
            # The save made here is flushed by Store's final write.
            self.hass.bus.async_listen(
                EVENT_HOMEASSISTANT_STOP, self._async_checkpoint
            ),
        ]

    async def async_stop(self) -> None:
        """Stop following the entity and commit all usage so far.

        That covers both a debounced write still pending and a run still in
        progress -- otherwise a reload would quietly discard the most recent
        usage.
        """
        while self._unsubscribe:
            self._unsubscribe.pop()()

        self._credit_running_time(dt_util.utcnow())
        await self._async_save(immediate=True)
        # On deletion, or a reload that drops the usage sensor, the issue no
        # longer applies. If it still does, the next start raises it again.
        ir.async_delete_issue(
            self.hass, DOMAIN, get_missing_usage_sensor_issue_id(self._entry_id)
        )

    async def async_set_seconds(self, seconds: float) -> None:
        """Replace the total. A run in progress keeps counting on top of it."""
        self._accumulated_seconds = seconds
        self._counted_from = dt_util.utcnow()
        self._update_limit_reached()
        await self._async_save(immediate=True)
        self._notify()

    @callback
    def _notify(self) -> None:
        """Refresh the filter's entities."""
        async_dispatcher_send(self.hass, get_usage_update_signal(self._entry_id))

    def _state_is_active(self, state: State | None) -> bool:
        """Whether the tracked entity counts as running right now.

        For climate entities the mode is a poor proxy: a thermostat set to
        "heat" sits in hvac_action "idle" most of the time, so counting the mode
        accrues 24/7 for a furnace that ran for an hour. Prefer hvac_action when
        the entity reports it, and fall back to the mode when it does not.
        """
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return False

        if state.entity_id.startswith("climate."):
            hvac_action = state.attributes.get(ATTR_HVAC_ACTION)
            if hvac_action is not None:
                return hvac_action in CLIMATE_ACTIVE_ACTIONS
            return state.state in CLIMATE_ACTIVE_STATES

        # binary_sensor, switch, fan, input_boolean
        return state.state == STATE_ON

    def _update_limit_reached(self) -> bool:
        """Record or clear reaching the limit. Returns whether that changed."""
        reached = self.limit_hours is not None and self.hours >= self.limit_hours
        if reached == (self.limit_reached_at is not None):
            return False
        self.limit_reached_at = dt_util.utcnow() if reached else None
        return True

    def _credit_running_time(self, now: datetime) -> None:
        """Move running time up to ``now`` into the accumulated total."""
        if self.active and self._counted_from:
            elapsed = (now - self._counted_from).total_seconds()
            self._accumulated_seconds += elapsed
            _LOGGER.debug(
                "Filter %s accumulated %.2f seconds (total: %.2f hours)",
                self._name,
                elapsed,
                self._accumulated_seconds / 3600,
            )
        self._counted_from = now

    async def _async_reconcile(self) -> None:
        """Align with the tracked entity's live state at startup.

        State changes that happen while HA is down raise no events, and
        async_track_state_change_event does not fire for states that already
        exist when the listener attaches. So whatever was stored about the
        entity can be arbitrarily stale, and only the total is kept from it.

        The time since is discarded rather than credited: there is no evidence
        about what the entity did while nothing was watching.
        """
        state = self.hass.states.get(self.entity_id)

        self.available = state is not None and state.state not in (
            STATE_UNAVAILABLE,
            STATE_UNKNOWN,
        )
        self.active = self._state_is_active(state)
        self.sensor_state = state.state if state else STATE_UNAVAILABLE
        self.last_changed = self._counted_from = dt_util.utcnow()
        # The limit may have been added, changed or removed since the last run.
        self._update_limit_reached()

        await self._async_save()

        _LOGGER.debug(
            "Reconciled usage tracking for filter %s: %s is %s (%.2f hours accrued)",
            self._name,
            self.entity_id,
            "active" if self.active else "inactive",
            self._accumulated_seconds / 3600,
        )

    async def _async_sensor_state_changed(self, event: Event) -> None:
        """Handle state changes of the tracked entity."""
        new_state = event.data.get("new_state")
        if new_state is None:
            return

        # A state appearing settles it for entities the registry doesn't know;
        # for registered ones the check consults the registry as usual.
        if self._missing:
            self._async_check_sensor_exists()

        now = dt_util.utcnow()
        is_active = self._state_is_active(new_state)
        is_available = new_state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)

        # Climate entities fire a state-change event for every attribute update
        # -- current temperature, humidity, preset. Only a change in whether the
        # entity is *running* affects the accounting, so ignore the rest instead
        # of writing storage dozens of times an hour.
        if is_active == self.active and is_available == self.available:
            self.sensor_state = new_state.state
            return

        if not is_available:
            _LOGGER.warning(
                "Usage sensor %s for filter %s is unavailable, pausing usage tracking",
                self.entity_id,
                self._name,
            )
        elif not self.available:
            _LOGGER.info(
                "Usage sensor %s for filter %s is available again",
                self.entity_id,
                self._name,
            )

        # Credit the interval that just ended, if it was an active one.
        self._credit_running_time(now)

        self.available = is_available
        self.active = is_active
        self.sensor_state = new_state.state
        self.last_changed = now
        self._update_limit_reached()

        await self._async_save()
        self._notify()

    async def _async_handle_tick(self, _: datetime) -> None:
        """Refresh the entities while the tracked entity is running."""
        if not self.active:
            return
        if self._update_limit_reached():
            self._credit_running_time(dt_util.utcnow())
            await self._async_save()
        self._notify()

    async def _async_checkpoint(self, _: datetime | Event) -> None:
        """Save a run that is still in progress.

        Usage is otherwise credited only when the entity stops running, and
        startup discards whatever was not credited. An air conditioner left on
        for days would lose all of it to a single restart.
        """
        if not self.active:
            return
        self._credit_running_time(dt_util.utcnow())
        await self._async_save()

    async def _async_save(self, *, immediate: bool = False) -> None:
        """Save usage tracking data to storage.

        Debounced by default so a cycling fan does not cause a disk write per
        flip; pass immediate=True where the data must be committed now.
        """
        await async_save_usage_data(
            self.hass,
            self._entry_id,
            self._accumulated_seconds,
            self.last_changed,
            self.sensor_state,
            self.active,
            delay=0 if immediate else USAGE_SAVE_DELAY_SECONDS,
            limit_reached_at=self.limit_reached_at,
        )

    @callback
    def _handle_registry_update(self, event: Event) -> None:
        """React to the tracked entity being renamed, removed, or disabled."""
        data = event.data
        if data["action"] == "update" and "old_entity_id" in data:
            # Renamed: follow it rather than report it missing. Updating the
            # entry reloads it, which rebuilds this tracker on the new ID; the
            # accumulated hours are keyed on the entry, so they carry over.
            entry = self.hass.config_entries.async_get_entry(self._entry_id)
            if entry is not None:
                _LOGGER.info(
                    "Usage sensor for filter %s was renamed from %s to %s, following it",
                    self._name,
                    data["old_entity_id"],
                    data["entity_id"],
                )
                self.hass.config_entries.async_update_entry(
                    entry, data={**entry.data, CONF_USAGE_SENSOR: data["entity_id"]}
                )
            return

        if data["action"] == "remove":
            # The state may outlive the registry entry by a moment; the registry
            # is what says the entity is gone.
            self._async_set_missing(True)
            return

        self._async_check_sensor_exists()

    @callback
    def _async_check_sensor_exists(self, _hass: HomeAssistant | None = None) -> None:
        """Raise or clear the repair issue from where the tracked entity stands.

        A registered entity counts as present unless it is disabled, even with
        no state: that is its integration reloading or still starting, which
        already counts as unavailable. Entities the registry doesn't know about
        exist only as states.
        """
        registry_entry = er.async_get(self.hass).async_get(self.entity_id)
        if registry_entry is not None:
            missing = registry_entry.disabled_by is not None
        else:
            missing = self.hass.states.get(self.entity_id) is None
        self._async_set_missing(missing)

    @callback
    def _async_set_missing(self, missing: bool) -> None:
        if missing == self._missing:
            return
        self._missing = missing

        issue_id = get_missing_usage_sensor_issue_id(self._entry_id)
        if not missing:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return

        _LOGGER.warning(
            "Usage sensor %s for filter %s no longer exists or is disabled; "
            "usage hours are not being counted",
            self.entity_id,
            self._name,
        )
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_MISSING_USAGE_SENSOR,
            translation_placeholders={
                "filter": self._name,
                "entity_id": self.entity_id,
            },
        )
