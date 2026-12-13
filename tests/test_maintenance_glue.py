"""The maintenance glue inside a real (test) Home Assistant.

Needs ``pytest-homeassistant-custom-component`` (see conftest.py); skipped
without it, so the plain ``python3 -m pytest tests -q`` still runs the rest.
The Zigbee devices here exist only in the registries and the state
machine, under a mock ``zha`` config entry; nothing talks to a radio.
"""

from datetime import timedelta

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.const import EntityCategory  # noqa: E402
from homeassistant.helpers import device_registry as dr, entity_registry as er  # noqa: E402
from pytest_homeassistant_custom_component.common import (  # noqa: E402
    MockConfigEntry,
    async_fire_time_changed,
)

SENSOR = "sensor.gramtrack_maintenance"


def _zigbee_leak(hass, zha_entry, name, level):
    """A leak sensor with a battery, as ZHA would register it."""
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=zha_entry.entry_id,
        identifiers={("zha", f"ieee-{name}")},
        manufacturer="Acme",
        model="Leak 1",
        name=name.replace("_", " ").title(),
    )
    entities = er.async_get(hass)
    leak = entities.async_get_or_create(
        "binary_sensor",
        "zha",
        f"{name}-leak",
        config_entry=zha_entry,
        device_id=device.id,
        original_device_class="moisture",
        suggested_object_id=name,
    )
    battery = entities.async_get_or_create(
        "sensor",
        "zha",
        f"{name}-battery",
        config_entry=zha_entry,
        device_id=device.id,
        entity_category=EntityCategory.DIAGNOSTIC,
        original_device_class="battery",
        suggested_object_id=f"{name}_battery",
    )
    hass.states.async_set(leak.entity_id, "off")
    hass.states.async_set(battery.entity_id, str(level))
    return device, leak.entity_id, battery.entity_id


async def _set_up(hass):
    entry = MockConfigEntry(domain="gramtrack", title="GramTrack", data={"entities": [], "layout_dashboard": ""})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _move(hass, freezer, delta):
    freezer.tick(delta)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def test_setup_makes_the_maintenance_sensor(hass, enable_custom_integrations):
    zha = MockConfigEntry(domain="zha")
    zha.add_to_hass(hass)
    device, leak, _ = _zigbee_leak(hass, zha, "leak_a", 36)
    entry = await _set_up(hass)

    state = hass.states.get(SENSOR)
    assert state is not None
    assert state.state == "0"
    assert state.attributes["v"] == 1
    items = state.attributes["items"]
    assert len(items) == 1
    assert items[0]["device"] == device.id
    assert items[0]["entity"] == leak
    assert (items[0]["shape"], items[0]["kind"], items[0]["level"]) == ("leak", "ok", 36)
    assert len(items[0]["weeks"]) == 52
    assert hass.states.get("sensor.gramtrack") is not None  # the old sensor still there

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_unavailable_24_hours_alone_makes_an_alert(hass, enable_custom_integrations, freezer):
    zha = MockConfigEntry(domain="zha")
    zha.add_to_hass(hass)
    _, leak_a, battery_a = _zigbee_leak(hass, zha, "leak_a", 36)
    _zigbee_leak(hass, zha, "leak_b", 40)
    _zigbee_leak(hass, zha, "leak_c", 39)
    entry = await _set_up(hass)
    assert hass.states.get(SENSOR).state == "0"

    hass.states.async_set(leak_a, "unavailable")
    hass.states.async_set(battery_a, "unavailable")
    await hass.async_block_till_done()
    await _move(hass, freezer, timedelta(seconds=61))  # judged: it dropped alone
    await _move(hass, freezer, timedelta(hours=23, minutes=58))
    assert hass.states.get(SENSOR).state == "0"  # 23 h 59 min

    await _move(hass, freezer, timedelta(minutes=2))
    state = hass.states.get(SENSOR)
    assert state.state == "1"
    item = next(i for i in state.attributes["items"] if i["entity"] == leak_a)
    assert (item["kind"], item["level"], item["news"]) == ("offline", 36, True)
    assert item["since"] is not None

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_backfill_reads_the_recorder_statistics(recorder_mock, hass, enable_custom_integrations):
    """The back-fill's statistics call, against the recorder of the Home
    Assistant these tests install (see the README's changelog for the
    version the call was written against)."""
    from homeassistant.components.recorder.models import StatisticMeanType
    from homeassistant.components.recorder.statistics import async_import_statistics
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_wait_recording_done,
    )

    zha = MockConfigEntry(domain="zha")
    zha.add_to_hass(hass)
    # The battery states here carry no unit, on purpose: the recorder would
    # then hand back 23% as 0.23 unless the call asks for percent.
    _, leak_a, battery_a = _zigbee_leak(hass, zha, "leak_a", 39)
    _zigbee_leak(hass, zha, "leak_b", 40)
    top_of_hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    rows = []
    for days_ago in range(60, 0, -1):  # 23% until 30 days ago, then charged to 39%
        level = 23 if days_ago > 30 else 39
        for hour in range(0, 24, 6):
            start = top_of_hour - timedelta(days=days_ago, hours=hour)
            rows.append({"start": start, "mean": level, "min": level, "max": level})
    async_import_statistics(
        hass,
        {
            "mean_type": StatisticMeanType.ARITHMETIC,
            "has_sum": False,
            "name": None,
            "source": "recorder",
            "statistic_id": battery_a,
            "unit_class": None,
            "unit_of_measurement": "%",
        },
        sorted(rows, key=lambda row: row["start"]),
    )
    await async_wait_recording_done(hass)

    entry = await _set_up(hass)
    await async_wait_recording_done(hass)
    await hass.async_block_till_done()

    item = next(i for i in hass.states.get(SENSOR).attributes["items"] if i["entity"] == leak_a)
    weeks = [w for w in item["weeks"] if w is not None]
    assert len(weeks) >= 8 and weeks[0] == 23 and weeks[-1] == 39
    assert item["last_charged"] is not None
    charged_days_ago = (dt_util.utcnow().timestamp() - item["last_charged"]) / 86400
    assert 29 <= charged_days_ago <= 32
    assert item["full_at"] == 39

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
