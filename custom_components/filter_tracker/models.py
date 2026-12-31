"""Runtime state shared across a config entry's platforms."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.util import dt as dt_util

from .usage import UsageTracker


@dataclass
class FilterTrackerData:
    """Per-entry state resolved once at setup and shared by every platform.

    Before this existed, each platform loaded the install datetime from disk
    independently during setup, racing the others through a code path that could
    also write. Resolving it once, up front, is what makes the platforms and the
    calendar pure readers.
    """

    install_datetime: datetime
    # Present only when the filter has a usage sensor.
    usage: UsageTracker | None = None

    def due_date(self, lifespan_days: int) -> date:
        """The day the filter is due: whichever of its limits ends first.

        A usage limit counts only once it has been reached. Predicting when
        that will happen would move the due date with every change in use.
        """
        due = self.install_datetime.date() + timedelta(days=lifespan_days)
        if self.usage is not None and self.usage.limit_reached_at is not None:
            due = min(due, dt_util.as_local(self.usage.limit_reached_at).date())
        return due


type FilterTrackerConfigEntry = ConfigEntry[FilterTrackerData]
