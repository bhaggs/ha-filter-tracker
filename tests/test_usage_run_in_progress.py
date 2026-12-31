"""A run still in progress must survive shutdown, reload, and a crash.

Usage was credited only when the tracked entity stopped running, and startup
discards whatever was not credited, so one restart lost the entire run (#28).
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.const import (
    EVENT_HOMEASSISTANT_FINAL_WRITE,
    EVENT_HOMEASSISTANT_STOP,
)
from homeassistant.core import CoreState
from homeassistant.util import dt as dt_util

from .conftest import setup_fixture, stored_accumulated_seconds
from .test_polling import _advance

CLIMATE = "climate.furnace"
USAGE_SENSOR = "sensor.furnace_filter_usage_time"


async def _start_run(hass, hass_storage):
    """Set up a filter and turn its climate entity on.

    The entity reports no hvac_action, like ESPHome's Midea component, so it
    counts as running for as long as its mode is not off.
    """
    entry, fixture = await setup_fixture(
        hass, hass_storage, "climate_filter", initial_states={CLIMATE: "off"}
    )
    hass.states.async_set(CLIMATE, "heat")
    await hass.async_block_till_done()
    return entry, fixture


async def test_shutdown_saves_run_in_progress(hass, hass_storage, freezer):
    """A clean shutdown commits the run, with no timer having fired."""
    _, fixture = await _start_run(hass, hass_storage)
    freezer.move_to(dt_util.utcnow() + timedelta(hours=10))

    hass.set_state(CoreState.stopping)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    hass.set_state(CoreState.final_write)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()

    assert stored_accumulated_seconds(hass_storage, fixture) == pytest.approx(
        10 * 3600, abs=1
    )


async def test_reload_keeps_run_in_progress(hass, hass_storage, freezer):
    """Reloading, as saving the options does, keeps the run and carries on."""
    entry, _ = await _start_run(hass, hass_storage)
    freezer.move_to(dt_util.utcnow() + timedelta(hours=10))

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert float(hass.states.get(USAGE_SENSOR).state) == pytest.approx(10, abs=0.01)

    await _advance(hass, freezer, hours=1)
    assert float(hass.states.get(USAGE_SENSOR).state) == pytest.approx(11, abs=0.01)


async def test_checkpoint_saves_run_without_double_counting(
    hass, hass_storage, freezer
):
    """Checkpoints reach storage mid-run, and the final total is unaffected."""
    _, fixture = await _start_run(hass, hass_storage)
    started = hass.states.get(USAGE_SENSOR).attributes["usage_sensor_last_changed"]

    for _ in range(4):
        await _advance(hass, freezer, minutes=16)
    # Let the debounced write land; the entity has not stopped running.
    await _advance(hass, freezer, minutes=1)

    assert stored_accumulated_seconds(hass_storage, fixture) == pytest.approx(
        64 * 60, abs=5
    )
    state = hass.states.get(USAGE_SENSOR)
    assert float(state.state) == pytest.approx(65 / 60, abs=0.01)
    # A checkpoint is not a change in the tracked entity.
    assert state.attributes["usage_sensor_last_changed"] == started

    hass.states.async_set(CLIMATE, "off")
    await hass.async_block_till_done()
    await _advance(hass, freezer, hours=1)
    assert stored_accumulated_seconds(hass_storage, fixture) == pytest.approx(
        65 * 60, abs=5
    )


async def test_idle_entity_is_not_checkpointed(hass, hass_storage, freezer):
    """Nothing accrues or is written while the entity is off."""
    from unittest.mock import patch

    await setup_fixture(
        hass, hass_storage, "climate_filter", initial_states={CLIMATE: "off"}
    )
    with patch("custom_components.filter_tracker.usage.async_save_usage_data") as save:
        await _advance(hass, freezer, hours=1)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        await hass.async_block_till_done()

    save.assert_not_called()
