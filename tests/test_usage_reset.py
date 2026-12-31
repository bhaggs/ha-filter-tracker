"""Resetting and adjusting usage hours, above all while the entity is running.

Resets used to mark the tracked entity as stopped, so nothing more was counted
until it next changed state, and the set_filter_replaced service left the hours
of the old filter in place (#28).
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.filter_tracker.const import DOMAIN

from .conftest import (
    build_entry,
    load_fixture,
    seed_storage,
    setup_fixture,
    stored_accumulated_seconds,
)
from .test_polling import _advance

FAN = "fan.furnace_blower"
USAGE = "sensor.furnace_filter_usage_time"
BUTTON = "button.furnace_filter_filter_replaced"


def hours(hass) -> float:
    return float(hass.states.get(USAGE).state)


async def _running_filter(hass, hass_storage):
    """A filter whose fan is on, with the fixture's hours already counted."""
    return await setup_fixture(
        hass, hass_storage, "with_usage_sensor", initial_states={FAN: "on"}
    )


async def _call(hass, domain, service, **data):
    await hass.services.async_call(domain, service, data, blocking=True)
    await hass.async_block_till_done()


async def test_button_keeps_counting_a_run_in_progress(
    hass, hass_storage, frozen_time
):
    """A fan left on after the button is pressed counts from the press."""
    _, fixture = await _running_filter(hass, hass_storage)

    await _call(hass, "button", "press", entity_id=BUTTON)
    assert hours(hass) == 0

    frozen_time.move_to(dt_util.utcnow() + timedelta(hours=5))
    hass.states.async_set(FAN, "off")
    await hass.async_block_till_done()
    await _advance(hass, frozen_time, minutes=1)

    assert hours(hass) == pytest.approx(5, abs=0.01)
    assert stored_accumulated_seconds(hass_storage, fixture) == pytest.approx(
        5 * 3600, abs=5
    )


async def test_set_usage_time_keeps_counting(hass, hass_storage, frozen_time):
    """A corrected total carries on growing while the fan runs."""
    entry, _ = await _running_filter(hass, hass_storage)

    await _call(
        hass, DOMAIN, "set_usage_time", entry_id=entry.entry_id, usage_hours=10
    )
    await _advance(hass, frozen_time, hours=2)

    assert hours(hass) == pytest.approx(12, abs=0.01)


async def test_adjust_includes_the_run_in_progress(hass, hass_storage, frozen_time):
    """adjust_hours applies to the total shown, not the one last saved."""
    entry, _ = await _running_filter(hass, hass_storage)
    before = hours(hass)
    await _advance(hass, frozen_time, minutes=10)

    await _call(
        hass, DOMAIN, "set_usage_time", entry_id=entry.entry_id, adjust_hours=1
    )

    assert hours(hass) == pytest.approx(before + 1 + 10 / 60, abs=0.02)


@pytest.mark.parametrize(
    ("options", "kept"), [({}, False), ({"reset_usage": False}, True)]
)
async def test_set_filter_replaced_resets_usage(hass, hass_storage, options, kept):
    """The service restarts the hours like the button, unless told not to."""
    entry, _ = await _running_filter(hass, hass_storage)
    before = hours(hass)
    assert before > 0

    await _call(
        hass, DOMAIN, "set_filter_replaced", entry_id=entry.entry_id, **options
    )

    assert hours(hass) == (before if kept else 0)


async def test_set_filter_replaced_without_usage_sensor(hass, hass_storage):
    """Calendar-only filters have no hours to reset, and that is fine."""
    entry, _ = await setup_fixture(hass, hass_storage, "calendar_only")

    await _call(hass, DOMAIN, "set_filter_replaced", entry_id=entry.entry_id)

    assert entry.runtime_data.install_datetime == dt_util.now()


async def test_counts_with_usage_entity_disabled(hass, hass_storage, frozen_time):
    """Hiding the Usage Time entity must not stop the count."""
    entry, _ = await _running_filter(hass, hass_storage)
    er.async_get(hass).async_update_entity(
        USAGE, disabled_by=er.RegistryEntryDisabler.USER
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(USAGE) is None
    before = entry.runtime_data.usage.hours

    await _advance(hass, frozen_time, hours=6)

    assert entry.runtime_data.usage.hours == pytest.approx(before + 6, abs=0.01)


async def test_unreadable_hours_are_not_overwritten(hass, hass_storage):
    """A failed read retries setup rather than counting again from zero."""
    fixture = load_fixture("with_usage_sensor")
    seed_storage(hass_storage, fixture)
    entry = build_entry(fixture)
    entry.add_to_hass(hass)

    with patch(
        "custom_components.filter_tracker.usage.async_load_usage_data",
        return_value=None,
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert (
        stored_accumulated_seconds(hass_storage, fixture)
        == fixture["expected_accumulated_seconds"]
    )
