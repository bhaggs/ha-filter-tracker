"""Filters that are due after a number of running hours (#28)."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_capture_events

from custom_components.filter_tracker.const import (
    CONF_USAGE_LIMIT,
    CONF_USAGE_SENSOR,
    DOMAIN,
)

from .conftest import (
    build_entry,
    load_fixture,
    seed_storage,
    submit_options,
    usage_key,
)
from .test_polling import _advance

FAN = "fan.furnace_blower"
EXPIRED = "binary_sensor.furnace_filter_filter_expired"
LIFE = "sensor.furnace_filter_filter_life_remaining"
DAYS = "sensor.furnace_filter_filter_life_days_remaining"
DUE = "sensor.furnace_filter_filter_replacement_due_date"
LEFT = "sensor.furnace_filter_usage_hours_remaining"
USAGE = "sensor.furnace_filter_usage_time"


async def _setup(hass, hass_storage, *, used, limit=250, fan="on", lifespan=365):
    """Set up a filter installed today, with a limit and some hours used."""
    fixture = load_fixture("with_usage_sensor")
    fixture["data"] |= {"lifespan_days": lifespan}
    if limit is not None:
        fixture["data"][CONF_USAGE_LIMIT] = limit
    seed_storage(hass_storage, fixture)
    entry_id = fixture["entry_id"]
    hass_storage[f"{DOMAIN}_{entry_id}_install"]["data"]["install_datetime"] = (
        dt_util.utcnow().isoformat()
    )
    hass_storage[usage_key(fixture)]["data"]["accumulated_seconds"] = used * 3600

    hass.states.async_set(FAN, fan)
    entry = build_entry(fixture)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry, fixture


def value(hass, entity_id) -> str:
    return hass.states.get(entity_id).state


def due_day(hass):
    return dt_util.as_local(datetime.fromisoformat(value(hass, DUE))).date()


def today():
    return dt_util.now().date()


async def _call(hass, domain, service, **data):
    await hass.services.async_call(domain, service, data, blocking=True)
    await hass.async_block_till_done()


async def _calendar_days(hass):
    result = await hass.services.async_call(
        "calendar",
        "get_events",
        {
            "entity_id": "calendar.filter_tracker",
            "start_date_time": (dt_util.now() - timedelta(days=30)).isoformat(),
            "end_date_time": (dt_util.now() + timedelta(days=500)).isoformat(),
        },
        blocking=True,
        return_response=True,
    )
    return [e["start"] for e in result["calendar.filter_tracker"]["events"]]


async def test_below_the_limit(hass, hass_storage):
    """Hours show in the life remaining; the dates still follow the calendar."""
    await _setup(hass, hass_storage, used=200, fan="off")

    assert value(hass, EXPIRED) == "off"
    assert value(hass, LIFE) == "20"
    assert float(value(hass, LEFT)) == 50
    assert value(hass, DAYS) == "365"
    assert due_day(hass) == today() + timedelta(days=365)


async def test_calendar_life_can_be_the_shorter_one(
    hass, hass_storage, frozen_time
):
    """Life remaining, and the due date, come from whichever ends first."""
    await _setup(hass, hass_storage, used=25, fan="off", lifespan=10)
    assert value(hass, LIFE) == "90"

    await _advance(hass, frozen_time, days=8)
    assert value(hass, LIFE) == "20"

    await _advance(hass, frozen_time, days=2)
    assert value(hass, EXPIRED) == "on"
    assert float(value(hass, LEFT)) == 225


async def test_reaching_the_limit_while_running(hass, hass_storage, frozen_time):
    """The filter expires mid-run, without the fan having to stop first."""
    await _setup(hass, hass_storage, used=249)
    assert value(hass, EXPIRED) == "off"

    await _advance(hass, frozen_time, minutes=61)

    assert value(hass, EXPIRED) == "on"
    assert value(hass, LIFE) == "0"
    assert float(value(hass, LEFT)) == 0
    assert value(hass, DAYS) == "0"
    assert due_day(hass) == today()
    assert await _calendar_days(hass) == [today().isoformat()]


async def test_due_date_stays_on_the_day_it_was_reached(
    hass, hass_storage, frozen_time
):
    """Neither more running nor a reload moves the due date along."""
    entry, _ = await _setup(hass, hass_storage, used=249)
    await _advance(hass, frozen_time, minutes=61)
    reached = today()

    await _advance(hass, frozen_time, days=3)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert due_day(hass) == reached
    assert await _calendar_days(hass) == [reached.isoformat()]


async def test_reload_does_not_expire_twice(hass, hass_storage, frozen_time):
    """An expired filter must not pass through "off" while starting.

    Automations trigger on the change to "on", so doing that would notify again
    on every restart.
    """
    entry, _ = await _setup(hass, hass_storage, used=249)
    await _advance(hass, frozen_time, minutes=61)

    events = async_capture_events(hass, "state_changed")
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    states = [
        e.data["new_state"].state
        for e in events
        if e.data["entity_id"] == EXPIRED and e.data["new_state"]
    ]
    assert states[-1] == "on"
    assert "off" not in states


@pytest.mark.parametrize("how", ["button", "service"])
async def test_replacing_clears_the_expiry(hass, hass_storage, frozen_time, how):
    """Both ways to mark a filter replaced start a fresh cycle."""
    entry, _ = await _setup(hass, hass_storage, used=300)
    assert value(hass, EXPIRED) == "on"

    if how == "button":
        await _call(
            hass, "button", "press", entity_id="button.furnace_filter_filter_replaced"
        )
    else:
        await _call(hass, DOMAIN, "set_filter_replaced", entry_id=entry.entry_id)

    assert value(hass, EXPIRED) == "off"
    assert float(value(hass, LEFT)) == 250
    assert due_day(hass) == today() + timedelta(days=365)

    # The fan never stopped, so the next cycle is already counting.
    await _advance(hass, frozen_time, hours=251)
    assert value(hass, EXPIRED) == "on"


async def test_changing_the_hours_recalculates(hass, hass_storage):
    """Correcting the hours moves the filter across the limit both ways."""
    entry, _ = await _setup(hass, hass_storage, used=10, fan="off")

    for usage_hours, expired in ((250, "on"), (249, "off")):
        await _call(
            hass,
            DOMAIN,
            "set_usage_time",
            entry_id=entry.entry_id,
            usage_hours=usage_hours,
        )
        assert value(hass, EXPIRED) == expired


async def test_changing_the_limit_recalculates(hass, hass_storage):
    """Adding, raising and clearing the limit from the Configure screen."""
    entry, _ = await _setup(hass, hass_storage, used=300, limit=None, fan="off")
    assert value(hass, EXPIRED) == "off"
    assert hass.states.get(LEFT) is None

    await submit_options(hass, entry, **{CONF_USAGE_LIMIT: 250})
    assert value(hass, EXPIRED) == "on"
    assert due_day(hass) == today()

    await submit_options(hass, entry, **{CONF_USAGE_LIMIT: 400})
    assert value(hass, EXPIRED) == "off"
    assert float(value(hass, LEFT)) == 100

    # Saving the form for another reason keeps the limit.
    await submit_options(hass, entry, filter_type="HEPA")
    assert entry.data[CONF_USAGE_LIMIT] == 400

    await submit_options(hass, entry, **{CONF_USAGE_LIMIT: None})
    assert entry.data[CONF_USAGE_LIMIT] is None
    assert value(hass, LIFE) == "100"


async def test_unavailable_sensor_keeps_the_last_reading(
    hass, hass_storage, frozen_time
):
    """Losing the usage sensor pauses the hours; it doesn't reset or expire."""
    await _setup(hass, hass_storage, used=200, fan="unavailable")

    await _advance(hass, frozen_time, days=5)

    assert value(hass, LIFE) == "20"
    assert value(hass, EXPIRED) == "off"


async def test_no_limit_means_no_change(hass, hass_storage):
    """Hours alone never expire a filter that has no limit."""
    entry, _ = await _setup(hass, hass_storage, used=5000, limit=None)

    assert value(hass, EXPIRED) == "off"
    assert value(hass, LIFE) == "100"
    unique_ids = {
        e.unique_id
        for e in er.async_entries_for_config_entry(
            er.async_get(hass), entry.entry_id
        )
    }
    assert f"{entry.entry_id}_usage_hours_remaining" not in unique_ids


def _suggested(result, field):
    for marker in result["data_schema"].schema:
        if marker.schema == field:
            return (marker.description or {}).get("suggested_value")
    raise AssertionError(f"{field} is not on the form")


NEW_FILTER = {
    "name": "Mini-split",
    "install_date": "2026-08-25",
    "lifespan_amount": 1,
    "lifespan_unit": "years",
    "filter_type": "Washable",
}


async def test_setup_form(hass, hass_storage):
    """A limit needs a usage sensor; the error keeps what was entered."""
    hass.states.async_set("climate.mini_split", "cool")
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], NEW_FILTER | {CONF_USAGE_LIMIT: 250}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_USAGE_LIMIT: "usage_limit_needs_sensor"}
    assert _suggested(result, "name") == "Mini-split"
    assert _suggested(result, CONF_USAGE_LIMIT) == 250

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        NEW_FILTER | {CONF_USAGE_LIMIT: 250, CONF_USAGE_SENSOR: "climate.mini_split"},
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert value(hass, "sensor.mini_split_usage_hours_remaining") == "250.0"


async def test_options_form_rejects_limit_without_sensor(hass, hass_storage):
    """Clearing only the sensor is refused, and changes nothing."""
    entry, _ = await _setup(hass, hass_storage, used=10, fan="off")
    before = dict(entry.data)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "name": "Renamed",
            "install_date": "2026-01-01",
            "lifespan_amount": 1,
            "lifespan_unit": "years",
            "filter_type": "MERV11",
            CONF_USAGE_LIMIT: 100,
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_USAGE_LIMIT: "usage_limit_needs_sensor"}
    assert _suggested(result, CONF_USAGE_LIMIT) == 100
    assert _suggested(result, "name") == "Renamed"
    # Left empty as the user had it, not refilled with the stored sensor.
    assert not _suggested(result, CONF_USAGE_SENSOR)
    assert dict(entry.data) == before
    assert entry.runtime_data.install_datetime.date() == today()
