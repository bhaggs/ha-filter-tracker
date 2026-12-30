"""Base classes for Filter Tracker entities.

Provides shared functionality for device info, install datetime tracking, and
usage-time accounting across the sensor, binary_sensor, and button platforms.

Config changes are deliberately not handled here: an options edit reloads the
config entry, which rebuilds every entity from the new configuration.
"""

from dataclasses import dataclass
from datetime import date, timedelta, datetime
import logging

from homeassistant.const import (
    EVENT_HOMEASSISTANT_STOP,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant, Event, State, callback
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.event import (
    async_track_entity_registry_updated_event,
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.helpers.device_registry import DeviceInfo

from .const import (
    DOMAIN,
    CONF_NAME,
    CONF_LIFESPAN_DAYS,
    CONF_FILTER_TYPE,
    CONF_FILTER_SIZE,
    CONF_MANUFACTURER,
    CONF_USAGE_SENSOR,
    ATTR_HVAC_ACTION,
    CLIMATE_ACTIVE_ACTIONS,
    CLIMATE_ACTIVE_STATES,
    ISSUE_MISSING_USAGE_SENSOR,
    get_install_update_signal,
    get_missing_usage_sensor_issue_id,
    get_usage_update_signal,
)
from .tracker_data import (
    USAGE_SAVE_DELAY_SECONDS,
    async_load_usage_data,
    async_save_usage_data,
)

_LOGGER = logging.getLogger(__name__)

# How often the usage sensor refreshes while its tracked entity is running. Its
# value grows continuously rather than changing on an event, so it needs a tick
# of its own once polling is off. Nothing is written while the entity is idle.
USAGE_REFRESH_INTERVAL = timedelta(minutes=1)

# How often a run still in progress is committed to storage. Clean shutdowns and
# reloads commit it themselves, so this only bounds what a crash or power cut
# can lose. Nothing is written while the entity is idle.
USAGE_CHECKPOINT_INTERVAL = timedelta(minutes=15)


@dataclass
class FilterEntityMeta:
    """Metadata describing one filter entity.

    One type covers every platform; the per-platform subclasses it replaced were
    all empty.
    """
    key: str
    name: str
    device_class: str | None = None
    category: EntityCategory | None = EntityCategory.DIAGNOSTIC
    icon: str | None = None
    unit: str | None = None
    # Long-term statistics are opt-in: without a state_class the recorder keeps
    # only short-term history, so a filter's usage or remaining life cannot be
    # graphed across its lifetime.
    state_class: str | None = None


class BaseFilterEntity:
    """Base class with shared setup and device info for filter entities.

    Provides:
    - Device info management for unified device grouping
    - Install datetime tracking via dispatcher signals
    - Usage time tracking against a nominated entity
    - Shared properties (install_datetime, due_date)

    Everything an entity needs comes from the config entry, so subclasses
    normally declare only their value:

        class MySensor(BaseFilterEntity, SensorEntity):
            @property
            def native_value(self):
                ...
    """

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        meta: FilterEntityMeta,
        *,
        use_install_tracking: bool = True,
        usage_sensor_entity_id: str | None = None,
    ) -> None:
        """Initialize base filter entity.

        Args:
            hass: Home Assistant instance
            config_entry: The filter's config entry, the source of every
                configured value and of the install datetime resolved at setup
            meta: Entity metadata (key, name, device class, units, ...)
            use_install_tracking: Whether to subscribe to install datetime
                updates (False for the button, which produces them)
            usage_sensor_entity_id: Entity whose runtime is tracked (optional)
        """
        super().__init__()
        data = config_entry.data

        self.hass = hass
        self._entry_id = config_entry.entry_id
        self._install_datetime = config_entry.runtime_data.install_datetime
        self._name = data[CONF_NAME]
        self._lifespan_days = data.get(CONF_LIFESPAN_DAYS, 0)
        self._filter_type = data.get(CONF_FILTER_TYPE) or "Generic Filter"
        self._filter_size = data.get(CONF_FILTER_SIZE)
        self._manufacturer = data.get(CONF_MANUFACTURER) or "Unknown"
        self._use_install_tracking = use_install_tracking
        self._usage_sensor_entity_id = usage_sensor_entity_id

        # Usage tracking state
        self._accumulated_usage_seconds: float = 0.0
        self._last_usage_changed: datetime | None = None
        # Start of the running time not yet in _accumulated_usage_seconds.
        # Separate from _last_usage_changed, which is shown to users as the last
        # real change: a checkpoint moves this one and must not move that one.
        self._usage_counted_from: datetime | None = None
        self._last_usage_sensor_state: str = "off"
        self._last_usage_active: bool = False
        self._usage_sensor_available: bool = True
        # None until the first check: a repair issue left over from a previous
        # run must be cleared even when the sensor turns out to be fine.
        self._usage_sensor_missing: bool | None = None

        # Only the usage-time sensor is constructed with a tracked entity, and
        # only it may subscribe to one or write the usage store -- one writer
        # per store, never several racing read-modify-write on one file.
        self._tracks_usage: bool = usage_sensor_entity_id is not None

        # Set common entity attributes
        # Nothing here needs polling. The date-based values change only at
        # midnight and get an explicit refresh; the usage sensor has its own
        # tick. Polling re-derived the same arithmetic for every entity on every
        # scan interval and wrote nothing new.
        self._attr_should_poll = False

        # meta.key is frozen: it forms the unique_id, so renaming one orphans
        # the user's existing entity and drops its recorder history.
        self._attr_unique_id = f"{config_entry.entry_id}_{meta.key}"
        self._attr_has_entity_name = True
        self._attr_name = meta.name
        self._attr_device_class = meta.device_class
        self._attr_entity_category = meta.category

        if meta.icon:
            self._attr_icon = meta.icon
        if meta.unit:
            self._attr_native_unit_of_measurement = meta.unit
        if meta.state_class:
            self._attr_state_class = meta.state_class

    async def async_added_to_hass(self) -> None:
        """Subscribe to dispatcher signals when added to hass.

        Config changes are not handled here: an options edit reloads the entry,
        which rebuilds every entity from the new config. Only the button and the
        set_filter_replaced/set_usage_time services push updates into live
        entities, and those are what the signals below carry.
        """
        await super().async_added_to_hass()

        # Subscribe to install datetime updates (if enabled)
        if self._use_install_tracking:
            self.async_on_remove(
                async_dispatcher_connect(
                    self.hass,
                    get_install_update_signal(self._entry_id),
                    self._handle_install_update,
                )
            )

        # Subscribe to usage updates
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                get_usage_update_signal(self._entry_id),
                self._handle_usage_update,
            )
        )

        # Load usage tracking data and subscribe to sensor state changes
        if self._tracks_usage and self._usage_sensor_entity_id:
            await self._async_load_usage_data()
            self.async_on_remove(
                async_track_state_change_event(
                    self.hass,
                    [self._usage_sensor_entity_id],
                    self._async_usage_sensor_state_changed,
                )
            )

            # Always reconcile against the live state, not just for new filters:
            # nothing else corrects a stale stored timestamp after a restart.
            await self._async_reconcile_usage_state()

            # Whether the tracked entity still exists is decided by the entity
            # registry, plus the state machine for entities it doesn't know.
            # Only check once HA has started: at boot the tracked entity's own
            # integration may simply not have loaded yet.
            self.async_on_remove(
                async_track_entity_registry_updated_event(
                    self.hass,
                    self._usage_sensor_entity_id,
                    self._handle_usage_sensor_registry_update,
                )
            )
            self.async_on_remove(
                async_at_started(self.hass, self._async_check_usage_sensor_exists)
            )

            self.async_on_remove(
                async_track_time_interval(
                    self.hass, self._handle_usage_tick, USAGE_REFRESH_INTERVAL
                )
            )
            self.async_on_remove(
                async_track_time_interval(
                    self.hass, self._async_checkpoint_usage, USAGE_CHECKPOINT_INTERVAL
                )
            )
            # Entities are not removed on shutdown, so async_will_remove_from_hass
            # does not run. The save made here is flushed by Store's final write.
            self.async_on_remove(
                self.hass.bus.async_listen(
                    EVENT_HOMEASSISTANT_STOP, self._async_checkpoint_usage
                )
            )

        # Day-based values (days remaining, life remaining, expired, the due
        # date icon) change only when the local date does.
        self.async_on_remove(
            async_track_time_change(
                self.hass, self._handle_day_rollover, hour=0, minute=0, second=0
            )
        )

    async def async_will_remove_from_hass(self) -> None:
        """Commit all usage so far before going away.

        That covers both a debounced write still pending and a run still in
        progress -- otherwise a reload would quietly discard the most recent
        usage.
        """
        await super().async_will_remove_from_hass()
        if self._tracks_usage:
            self._credit_running_time(dt_util.utcnow())
            await self._async_save_usage_data(immediate=True)
            # The issue describes this entity's view of the tracked sensor, so it
            # goes with the entity: on deletion, on a reload that drops the usage
            # sensor, and on shutdown. If it still applies, the check after the
            # next start raises it again.
            ir.async_delete_issue(
                self.hass, DOMAIN, get_missing_usage_sensor_issue_id(self._entry_id)
            )

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Keep running through an entity ID rename (Home Assistant 2026.11+).

        Overriding this opts in to renaming in place. Without it, overriding
        the lifecycle hooks above makes HA remove and re-add the entity on every
        rename, and that fallback goes away in 2027.11. Nothing here is keyed on
        this entity's own entity_id -- stores and signals use the entry ID -- so
        there is nothing to move. Older HA versions never call this.
        """
        super().async_entity_id_changed(old_entity_id)

    @callback
    def _handle_usage_sensor_registry_update(self, event: Event) -> None:
        """React to the tracked entity being renamed, removed, or disabled."""
        data = event.data
        if data["action"] == "update" and "old_entity_id" in data:
            # Renamed: follow it rather than report it missing. Updating the
            # entry reloads it, which rebuilds this entity tracking the new ID;
            # the accumulated hours are keyed on the entry, so they carry over.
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
            self._async_set_usage_sensor_missing(True)
            return

        self._async_check_usage_sensor_exists()

    @callback
    def _async_check_usage_sensor_exists(self, _hass: HomeAssistant | None = None) -> None:
        """Raise or clear the repair issue from where the tracked entity stands.

        A registered entity counts as present unless it is disabled, even with
        no state: that is its integration reloading or still starting, which
        the usage sensor already treats as unavailable. Entities the registry
        doesn't know about exist only as states.
        """
        entity_id = self._usage_sensor_entity_id
        registry_entry = er.async_get(self.hass).async_get(entity_id)
        if registry_entry is not None:
            missing = registry_entry.disabled_by is not None
        else:
            missing = self.hass.states.get(entity_id) is None
        self._async_set_usage_sensor_missing(missing)

    @callback
    def _async_set_usage_sensor_missing(self, missing: bool) -> None:
        if missing == self._usage_sensor_missing:
            return
        self._usage_sensor_missing = missing

        issue_id = get_missing_usage_sensor_issue_id(self._entry_id)
        if not missing:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return

        _LOGGER.warning(
            "Usage sensor %s for filter %s no longer exists or is disabled; "
            "usage hours are not being counted",
            self._usage_sensor_entity_id,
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
                "entity_id": self._usage_sensor_entity_id or "",
            },
        )

    @callback
    def _handle_day_rollover(self, now: datetime) -> None:
        """Re-render at local midnight, when the date-based values change."""
        self.async_write_ha_state()

    @callback
    def _handle_usage_tick(self, now: datetime) -> None:
        """Refresh the usage sensor while its tracked entity is running."""
        if self._last_usage_active:
            self.async_write_ha_state()

    def _credit_running_time(self, now: datetime) -> None:
        """Move running time up to ``now`` into the accumulated total."""
        if self._last_usage_active and self._usage_counted_from:
            time_delta = (now - self._usage_counted_from).total_seconds()
            self._accumulated_usage_seconds += time_delta
            _LOGGER.debug(
                "Filter %s accumulated %.2f seconds (total: %.2f hours)",
                self._name,
                time_delta,
                self._accumulated_usage_seconds / 3600,
            )
        self._usage_counted_from = now

    async def _async_checkpoint_usage(self, _: datetime | Event) -> None:
        """Save a run that is still in progress.

        Usage is otherwise credited only when the entity stops running, and
        startup discards whatever was not credited. An air conditioner left on
        for days would lose all of it to a single restart.
        """
        if not self._last_usage_active:
            return
        self._credit_running_time(dt_util.utcnow())
        await self._async_save_usage_data()

    @callback
    def _handle_install_update(self, install_datetime: datetime) -> None:
        """Handle install datetime updates from dispatcher signal.

        Marked as a callback so the dispatcher runs it on the event loop.
        Without it HA treats a plain function as blocking and hands it to an
        executor thread, which is why this used to need the thread-safe
        schedule_update_ha_state.
        """
        self._install_datetime = install_datetime
        self.async_write_ha_state()

    @callback
    def _handle_usage_update(self, usage_data: dict) -> None:
        """Handle usage data updates from dispatcher signal."""
        self._accumulated_usage_seconds = usage_data.get("accumulated_seconds", 0.0)
        self._last_usage_changed = usage_data.get("usage_sensor_last_changed")
        self._usage_counted_from = self._last_usage_changed
        self._last_usage_sensor_state = usage_data.get("last_sensor_state", "off")
        self._last_usage_active = usage_data.get("last_active", False)
        self.async_write_ha_state()

    async def _async_load_usage_data(self) -> None:
        """Load usage tracking data from storage."""
        usage_data = await async_load_usage_data(self.hass, self._entry_id)
        if not usage_data:
            return

        self._accumulated_usage_seconds = usage_data.get("accumulated_seconds", 0.0)
        self._last_usage_changed = usage_data.get("usage_sensor_last_changed")
        self._last_usage_sensor_state = usage_data.get("last_sensor_state", "off")

        # None means the store predates the persisted flag; derive it the way
        # v0.5.0 did so the loaded state is self-consistent. At startup this is
        # superseded moments later by reconciliation against the live state --
        # what protects upgraded installs is accumulated_seconds, which is read
        # unchanged. This matters if the loaded state is ever used before
        # reconciliation runs.
        last_active = usage_data.get("last_active")
        if last_active is None:
            last_active = self._legacy_state_is_active(self._last_usage_sensor_state)
        self._last_usage_active = last_active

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

    def _legacy_state_is_active(self, state_value: str) -> bool:
        """Derive the active flag the way v0.5.0 did.

        Used only for usage stores written before the flag was persisted, so
        existing installs keep their accumulated hours on upgrade.
        """
        if state_value in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return False
        if self._usage_sensor_entity_id and self._usage_sensor_entity_id.startswith(
            "climate."
        ):
            return state_value in CLIMATE_ACTIVE_STATES
        return state_value == STATE_ON

    async def _async_reconcile_usage_state(self) -> None:
        """Align tracking state with the tracked entity's live state.

        State changes that happen while HA is down raise no events, and
        async_track_state_change_event does not fire for states that already
        exist when the listener attaches. So a stored "active since T" can be
        arbitrarily stale on startup.

        The elapsed interval is discarded rather than credited: there is no
        evidence about what the entity did while nothing was watching. The
        alternative counted the entire downtime as runtime and kept counting
        until the entity's next real state change, at which point the bogus
        total was committed to storage permanently.
        """
        state = self.hass.states.get(self._usage_sensor_entity_id)

        self._usage_sensor_available = state is not None and state.state not in (
            STATE_UNAVAILABLE,
            STATE_UNKNOWN,
        )
        self._last_usage_active = self._state_is_active(state)
        self._last_usage_sensor_state = state.state if state else STATE_UNAVAILABLE
        self._last_usage_changed = dt_util.utcnow()
        self._usage_counted_from = self._last_usage_changed

        await self._async_save_usage_data()

        _LOGGER.debug(
            "Reconciled usage tracking for filter %s: %s is %s (%.2f hours accrued)",
            self._name,
            self._usage_sensor_entity_id,
            "active" if self._last_usage_active else "inactive",
            self._accumulated_usage_seconds / 3600,
        )

    async def _async_usage_sensor_state_changed(self, event: Event) -> None:
        """Handle state changes of the tracked usage sensor."""
        new_state = event.data.get("new_state")
        if new_state is None:
            return

        # A state appearing settles it for entities the registry doesn't know;
        # for registered ones the check consults the registry as usual.
        if self._usage_sensor_missing:
            self._async_check_usage_sensor_exists()

        now = dt_util.utcnow()
        is_active = self._state_is_active(new_state)
        is_available = new_state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)

        # Climate entities fire a state-change event for every attribute update
        # -- current temperature, humidity, preset. Only a change in whether the
        # entity is *running* affects the accounting, so ignore the rest instead
        # of writing storage dozens of times an hour.
        if (
            is_active == self._last_usage_active
            and is_available == self._usage_sensor_available
        ):
            self._last_usage_sensor_state = new_state.state
            return

        if not is_available:
            _LOGGER.warning(
                "Usage sensor %s for filter %s is unavailable, pausing usage tracking",
                self._usage_sensor_entity_id,
                self._name,
            )
        elif not self._usage_sensor_available:
            _LOGGER.info(
                "Usage sensor %s for filter %s is available again",
                self._usage_sensor_entity_id,
                self._name,
            )

        # Credit the interval that just ended, if it was an active one.
        self._credit_running_time(now)

        self._usage_sensor_available = is_available
        self._last_usage_active = is_active
        self._last_usage_sensor_state = new_state.state
        self._last_usage_changed = now

        await self._async_save_usage_data()
        self.async_write_ha_state()

    async def _async_save_usage_data(self, *, immediate: bool = False) -> None:
        """Save usage tracking data to storage.

        Debounced by default so a cycling fan does not cause a disk write per
        flip; pass immediate=True where the data must be committed now.
        """
        await async_save_usage_data(
            self.hass,
            self._entry_id,
            self._accumulated_usage_seconds,
            self._last_usage_changed,
            self._last_usage_sensor_state,
            self._last_usage_active,
            delay=0 if immediate else USAGE_SAVE_DELAY_SECONDS,
        )

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info to group entities under one device."""
        # Build model string with optional size
        model = self._filter_type
        if self._filter_size:
            model = f"{self._filter_type} ({self._filter_size})"

        return DeviceInfo(
            identifiers={(DOMAIN, self._entry_id)},
            name=self._name,
            model=model,
            manufacturer=self._manufacturer,
        )

    @property
    def install_datetime(self) -> datetime:
        """Return the filter installation datetime."""
        return self._install_datetime

    @property
    def due_date(self) -> date:
        """Calculate and return the filter replacement due date."""
        return self._install_datetime.date() + timedelta(days=self._lifespan_days)

    @property
    def usage_sensor_entity_id(self) -> str | None:
        """Return the usage sensor entity ID."""
        return self._usage_sensor_entity_id

    @property
    def accumulated_usage_seconds(self) -> float:
        """Return accumulated usage time in seconds."""
        # If sensor is currently active, include time not yet credited
        if (
            self._usage_sensor_entity_id
            and self._usage_counted_from
            and self._usage_sensor_available
            and self._last_usage_active
        ):
            time_delta = (dt_util.utcnow() - self._usage_counted_from).total_seconds()
            return self._accumulated_usage_seconds + time_delta
        return self._accumulated_usage_seconds

    @property
    def accumulated_usage_hours(self) -> float:
        """Return accumulated usage time in hours."""
        return self.accumulated_usage_seconds / 3600

    @property
    def usage_sensor_available(self) -> bool:
        """Return whether the usage sensor is available."""
        return self._usage_sensor_available
