"""Base classes for Filter Tracker entities.

Provides shared functionality for device info, install datetime tracking, and
refreshing on usage changes across the sensor, binary_sensor, and button
platforms. The usage hours themselves are counted in usage.py.

Config changes are deliberately not handled here: an options edit reloads the
config entry, which rebuilds every entity from the new configuration.
"""

from dataclasses import dataclass
from datetime import date, datetime

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_change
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
    get_install_update_signal,
    get_usage_update_signal,
)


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
    - Refreshing when the filter's usage hours change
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
    ) -> None:
        """Initialize base filter entity.

        Args:
            hass: Home Assistant instance
            config_entry: The filter's config entry, the source of every
                configured value and of the install datetime resolved at setup
            meta: Entity metadata (key, name, device class, units, ...)
            use_install_tracking: Whether to subscribe to install datetime
                updates (False for the button, which produces them)
        """
        super().__init__()
        data = config_entry.data

        self.hass = hass
        self._entry_id = config_entry.entry_id
        self._runtime_data = config_entry.runtime_data
        self._install_datetime = config_entry.runtime_data.install_datetime
        self._name = data[CONF_NAME]
        self._lifespan_days = data.get(CONF_LIFESPAN_DAYS, 0)
        self._filter_type = data.get(CONF_FILTER_TYPE) or "Generic Filter"
        self._filter_size = data.get(CONF_FILTER_SIZE)
        self._manufacturer = data.get(CONF_MANUFACTURER) or "Unknown"
        self._use_install_tracking = use_install_tracking

        # Counts the tracked entity's running time; None without a usage sensor.
        self._usage = config_entry.runtime_data.usage

        # Set common entity attributes
        # Nothing here needs polling. The date-based values change only at
        # midnight and get an explicit refresh; the usage tracker signals its
        # own. Polling re-derived the same arithmetic for every entity on every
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
        which rebuilds every entity from the new config. The signals below carry
        a new install date, and changes in the usage tracker.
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

        # Refresh when the tracker's hours or state change
        if self._usage is not None:
            self.async_on_remove(
                async_dispatcher_connect(
                    self.hass,
                    get_usage_update_signal(self._entry_id),
                    self._handle_usage_update,
                )
            )

        # Day-based values (days remaining, life remaining, expired, the due
        # date icon) change only when the local date does.
        self.async_on_remove(
            async_track_time_change(
                self.hass, self._handle_day_rollover, hour=0, minute=0, second=0
            )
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
    def _handle_day_rollover(self, now: datetime) -> None:
        """Re-render at local midnight, when the date-based values change."""
        self.async_write_ha_state()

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
    def _handle_usage_update(self) -> None:
        """Re-render from the usage tracker's current values."""
        self.async_write_ha_state()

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
        """Return the day the filter is due, by calendar or by usage limit."""
        return self._runtime_data.due_date(self._lifespan_days)
