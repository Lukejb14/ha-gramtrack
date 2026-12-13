"""Tests for the maintenance rules, each on a small hand-made series (no Home Assistant needed).

Run: python3 -m pytest tests -q

Every name here is neutral (leak_a, door_b, temp_c); every time is epoch
seconds.
"""

import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "gramtrack"))

import maintenance as mt  # noqa: E402
from maintenance import DAY, Tracker  # noqa: E402

T0 = 1767571200  # Monday 2026-01-05 00:00 UTC
H = 3600

_ENTITY = {
    "leak": ("binary_sensor.{}", "moisture"),
    "door": ("binary_sensor.{}", "door"),
    "temp": ("sensor.{}_temperature", "temperature"),
    "button": ("event.{}_button", "button"),
}


def meta(name, integration="zha", shape="leak", model="", model_id="", area="Area 1"):
    """A tracked device as the glue describes it."""
    entities = []
    if shape in _ENTITY:
        pattern, device_class = _ENTITY[shape]
        entities.append({"entity": pattern.format(name), "device_class": device_class, "category": None})
    entities.append({"entity": f"sensor.{name}_battery", "device_class": "battery", "category": "diagnostic"})
    return {
        "id": f"dev_{name}",
        "name": name.replace("_", " ").title(),
        "area": area,
        "integration": integration,
        "model": model,
        "model_id": model_id,
        "battery": f"sensor.{name}_battery",
        "entities": entities,
    }


def started(*metas, now=T0, levels=None):
    """A tracker that has just started, every device observed reporting."""
    tracker = Tracker()
    tracker.set_devices(metas)
    tracker.begin(now)
    for m in metas:
        tracker.observe(m["id"], now, True, (levels or {}).get(m["id"], 40))
    tracker.refresh(now)
    return tracker


def item(tracker, device_id, now):
    tracker.refresh(now)
    return next(i for i in tracker.view(now)[1]["items"] if i["device"] == device_id)


def alerts(tracker, now):
    tracker.refresh(now)
    return tracker.view(now)[0]


def drop_alone(tracker, device_id, t):
    tracker.observe(device_id, t, False)
    tracker.refresh(t)
    tracker.refresh(t + mt.RESTART_WINDOW + 1)


def daily(tracker, device_id, start, levels, hour=12):
    """One reading a day from ``start``'s day on; returns the last reading's time."""
    t = start
    for n, level in enumerate(levels):
        t = (mt.day_of(start) + n) * DAY + hour * H
        tracker.observe(device_id, t, True, level)
        tracker.refresh(t)
    return t


# Shape and main entity ----------------------------------------------------


def test_shape_and_main_entity_from_the_device_entities():
    assert mt.describe(meta("leak_a")) == ("leak", "binary_sensor.leak_a")
    assert mt.describe(meta("door_b", shape="door")) == ("door", "binary_sensor.door_b")
    assert mt.describe(meta("temp_c", shape="temp")) == ("temp", "sensor.temp_c_temperature")
    assert mt.describe(meta("button_a", shape="button")) == ("button", "event.button_a_button")
    other = meta("plug_a", shape="none")
    other["entities"].insert(0, {"entity": "switch.plug_a_config", "device_class": None, "category": "config"})
    other["entities"].append({"entity": "light.plug_a", "device_class": None, "category": None})
    assert mt.describe(other) == ("other", "light.plug_a")
    assert mt.describe(meta("bare_a", shape="none")) == ("other", "sensor.bare_a_battery")


def test_a_leak_wins_over_a_temperature_on_one_device():
    m = meta("leak_b")
    m["entities"].insert(0, {"entity": "sensor.leak_b_temperature", "device_class": "temperature", "category": None})
    assert mt.describe(m) == ("leak", "binary_sensor.leak_b")


# SILENT, DEAD, OFFLINE -----------------------------------------------------


def test_silent_after_24_hours_alone():
    a, b, c = meta("leak_a"), meta("leak_b"), meta("door_c", shape="door")
    tracker = started(a, b, c, levels={"dev_leak_a": 36})
    t = T0 + H
    drop_alone(tracker, "dev_leak_a", t)
    assert item(tracker, "dev_leak_a", t + DAY - 1)["kind"] == "ok"
    assert alerts(tracker, t + DAY - 1) == 0
    got = item(tracker, "dev_leak_a", t + DAY)
    assert (got["kind"], got["since"], got["level"], got["news"]) == ("offline", t, 36, True)
    assert alerts(tracker, t + DAY) == 1


def test_dead_at_10_or_under_offline_above():
    a, b, c = meta("leak_a"), meta("leak_b"), meta("leak_c")
    tracker = started(a, b, c, levels={"dev_leak_a": 10, "dev_leak_b": 11})
    t = T0 + H
    drop_alone(tracker, "dev_leak_a", t)
    drop_alone(tracker, "dev_leak_b", t + 600)
    assert item(tracker, "dev_leak_a", t + 2 * DAY)["kind"] == "dead"
    assert item(tracker, "dev_leak_b", t + 2 * DAY)["kind"] == "offline"


def test_a_model_whose_percent_says_nothing_is_offline_even_when_low():
    temp = meta("temp_a", shape="temp", model="3RTHS0224Z")
    tracker = started(temp, meta("leak_a"), levels={"dev_temp_a": 4})
    drop_alone(tracker, "dev_temp_a", T0 + H)
    got = item(tracker, "dev_temp_a", T0 + 3 * DAY)
    assert (got["kind"], got["no_percent"], got["level"]) == ("offline", True, 4)


def test_the_model_list_matches_the_model_id_too():
    assert mt.model_says_nothing({"model": "Temperature and humidity sensor lite", "model_id": "3rths0224z"})
    assert not mt.model_says_nothing({"model": "Leak sensor", "model_id": "X1"})


# The restart rule ----------------------------------------------------------


def test_a_restart_starts_no_clock_and_a_device_left_down_waits_for_its_peers():
    devices = [meta(f"leak_{n}") for n in "abcdefg"]
    tracker = started(*devices)
    t = T0 + H
    for n, m in enumerate(devices):  # all seven drop within 7 s
        tracker.observe(m["id"], t + n, False)
    tracker.refresh(t + 7)
    for n, m in enumerate(devices[1:]):  # six come back 8 s later; leak_a does not
        tracker.observe(m["id"], t + 8 + n, True, 40)
    tracker.refresh(t + 30)
    record = tracker.devices["dev_leak_a"]
    assert record["clock"] is None and record["pending"]
    judged = t + mt.RESTART_WINDOW + 1
    tracker.refresh(judged)
    assert record["clock"] == judged  # its peers report: from now on it is down alone
    assert item(tracker, "dev_leak_a", t + DAY + 30)["kind"] == "ok"  # 24 h from its drop: not yet
    got = item(tracker, "dev_leak_a", judged + DAY)
    assert (got["kind"], got["since"]) == ("offline", t)
    for m in devices[1:]:
        assert item(tracker, m["id"], judged + DAY)["kind"] == "ok"


def test_a_restart_is_judged_against_the_devices_that_were_reporting():
    """8 long-dead devices and 7 reporting: the 7 dropping together are a restart."""
    dead = [meta(f"leak_{n}") for n in "abcdefgh"]
    live = [meta(f"door_{n}", shape="door") for n in "abcdefg"]
    tracker = started(*dead, *live)
    for n, m in enumerate(dead):
        drop_alone(tracker, m["id"], T0 + H + n * 600)
    t = T0 + 3 * DAY
    assert alerts(tracker, t) == 8
    for n, m in enumerate(live):  # 7 of 15 tracked, but all 7 of the reporting ones
        tracker.observe(m["id"], t + n, False)
    tracker.refresh(t + mt.RESTART_WINDOW + 10)
    assert all(tracker.devices[m["id"]]["held"] for m in live)
    # The integration never comes back (the radio is gone): excused 24 h
    # from the drop's first moment, then all seven at once.
    assert alerts(tracker, t + DAY - 1) == 8
    assert alerts(tracker, t + DAY) == 15


def test_one_device_dropping_is_alone_even_in_a_two_device_integration():
    a, b = meta("temp_a", "mqtt", "temp"), meta("temp_b", "mqtt", "temp")
    tracker = started(a, b)
    drop_alone(tracker, "dev_temp_a", T0 + H)
    assert item(tracker, "dev_temp_a", T0 + H + DAY)["kind"] == "offline"


def _mqtt_trio_dropped(drop):
    """Three MQTT devices (and one ZHA device, which changes nothing) that
    all drop together at ``drop``."""
    devices = [meta(f"temp_{n}", "mqtt", "temp") for n in "abc"]
    tracker = started(*devices, meta("leak_a"))
    for n, m in enumerate(devices):
        tracker.observe(m["id"], drop + 10 * n, False)
    tracker.refresh(drop + 100)
    assert all(tracker.devices[m["id"]]["held"] for m in devices)
    return tracker, devices


def test_a_whole_integration_that_never_comes_back_is_offline_24_hours_after_the_drop():
    drop = T0 + H
    tracker, devices = _mqtt_trio_dropped(drop)
    assert tracker.next_wake(drop + 100) == drop + DAY
    assert alerts(tracker, drop + DAY - 1) == 0
    assert alerts(tracker, drop + DAY) == 3
    for n, m in enumerate(devices):
        got = item(tracker, m["id"], drop + DAY)
        assert (got["kind"], got["since"], got["news"]) == ("offline", drop + 10 * n, True)
    tracker.observe("dev_temp_b", T0 + 10 * DAY, True, 100)  # one comes back: it clears
    assert alerts(tracker, T0 + 10 * DAY) == 2


def test_a_whole_integration_back_within_24_hours_gives_no_alert():
    drop = T0 + H
    tracker, devices = _mqtt_trio_dropped(drop)
    back = drop + 23 * H
    for n, m in enumerate(devices):
        tracker.observe(m["id"], back + n, True, 40)
    for t in (back, drop + DAY, drop + 3 * DAY):
        assert alerts(tracker, t) == 0


def test_a_peer_back_within_24_hours_starts_the_others_own_24_hours():
    drop = T0 + H
    tracker, _ = _mqtt_trio_dropped(drop)
    back = drop + 23 * H
    tracker.observe("dev_temp_a", back, True, 40)
    assert alerts(tracker, drop + DAY) == 0
    assert tracker.devices["dev_temp_b"]["clock"] == back
    assert alerts(tracker, back + DAY - 1) == 0
    assert alerts(tracker, back + DAY) == 2
    got = item(tracker, "dev_temp_c", back + DAY)
    assert (got["kind"], got["since"], got["news"]) == ("offline", drop + 20, True)


def test_a_start_starts_no_clock_and_since_comes_back_from_the_store():
    a, b = meta("leak_a"), meta("leak_b")
    tracker = started(a, b, levels={"dev_leak_a": 5})
    drop_alone(tracker, "dev_leak_a", T0 + H)
    before = item(tracker, "dev_leak_a", T0 + 2 * DAY)
    assert before["kind"] == "dead"
    saved = json.loads(json.dumps(tracker.dump(T0 + 2 * DAY)))

    # Home Assistant starts again: every entity reads unavailable for a while.
    later = T0 + 2 * DAY + 600
    again = Tracker(saved)
    again.set_devices([a, b])
    again.begin(later)
    again.observe("dev_leak_a", later, False)
    again.observe("dev_leak_b", later, False)
    again.refresh(later)
    after = item(again, "dev_leak_a", later + 5)
    assert (after["kind"], after["since"], after["level"]) == ("dead", T0 + H, 5)
    assert item(again, "dev_leak_b", later + 5)["kind"] == "ok"
    again.observe("dev_leak_b", later + 90, True, 40)
    assert item(again, "dev_leak_b", later + 2 * DAY)["kind"] == "ok"


def test_a_device_down_after_a_start_waits_for_a_peer_and_keeps_its_last_seen():
    a, b = meta("leak_a"), meta("leak_b")
    tracker = started(a, b)
    stopped = T0 + 5 * H
    saved = json.loads(json.dumps(tracker.dump(stopped)))  # both reporting when it stopped
    start = T0 + 6 * H
    again = Tracker(saved)
    again.set_devices([a, b])
    again.begin(start)
    again.observe("dev_leak_a", start, False)
    again.observe("dev_leak_b", start, False)
    again.refresh(start + 23 * H)
    assert again.devices["dev_leak_a"]["clock"] is None  # nothing reports yet: a restart
    back = start + 23 * H + 60
    again.observe("dev_leak_b", back, True, 40)
    again.refresh(back)
    assert again.devices["dev_leak_a"]["clock"] == back
    got = item(again, "dev_leak_a", back + DAY)
    assert (got["kind"], got["since"]) == ("offline", stopped)


def test_nothing_back_after_a_start_is_offline_24_hours_after_the_start():
    a, b = meta("leak_a"), meta("leak_b")
    tracker = started(a, b)
    stopped = T0 + 5 * H
    saved = json.loads(json.dumps(tracker.dump(stopped)))
    start = T0 + 6 * H
    again = Tracker(saved)
    again.set_devices([a, b])
    again.begin(start)
    again.observe("dev_leak_a", start, False)
    again.observe("dev_leak_b", start, False)
    assert alerts(again, start + DAY - 1) == 0
    assert alerts(again, start + DAY) == 2
    got = item(again, "dev_leak_a", start + DAY)
    assert (got["kind"], got["since"], got["news"]) == ("offline", stopped, True)


def test_a_start_gives_a_drop_still_waiting_24_hours_from_the_start():
    """Held at the stop, off longer than the 24 h: no alert at the start
    itself (every entity reads unavailable then), 24 h after it instead."""
    drop = T0 + H
    tracker, devices = _mqtt_trio_dropped(drop)
    stopped = drop + 10 * H
    saved = json.loads(json.dumps(tracker.dump(stopped)))
    start = drop + 30 * H
    again = Tracker(saved)
    again.set_devices(list(tracker.meta.values()))
    again.begin(start)
    for m in again.meta.values():
        again.observe(m["id"], start, False)
    again.observe("dev_leak_a", start + 45, True, 40)  # ZHA is back; MQTT is not
    assert alerts(again, start + 60) == 0
    assert alerts(again, start + DAY - 1) == 0
    assert alerts(again, start + DAY) == 3
    got = item(again, "dev_temp_a", start + DAY)
    assert (got["kind"], got["since"]) == ("offline", drop)


# Silent at install -----------------------------------------------------------


def _installed(now, *downs_and_ups):
    tracker = Tracker()
    tracker.set_devices([m for m, _ in downs_and_ups])
    tracker.begin(now)
    for m, up in downs_and_ups:
        tracker.observe(m["id"], now, up, 40 if up else None)
    tracker.refresh(now)
    return tracker


def test_a_whole_integration_silent_at_install_is_offline_24_hours_later_with_no_news():
    install = T0 + 60 * DAY
    a, b = meta("temp_a", "mqtt", "temp"), meta("temp_b", "mqtt", "temp")
    tracker = _installed(install, (a, False), (b, False), (meta("leak_a"), True))
    assert alerts(tracker, install + DAY - 1) == 0
    assert alerts(tracker, install + DAY) == 2
    for m in (a, b):
        got = item(tracker, m["id"], install + DAY)
        assert (got["kind"], got["since"], got["news"]) == ("offline", install, False)


def test_a_device_silent_at_install_alone_counts_from_the_install_time():
    install = T0 + 60 * DAY
    tracker = _installed(install, (meta("leak_a"), False), (meta("leak_b"), True))
    assert alerts(tracker, install + DAY - 1) == 0
    got = item(tracker, "dev_leak_a", install + DAY)
    assert (got["kind"], got["since"], got["news"]) == ("offline", install, False)
    # Back, then silent again: that silence is news like any other.
    tracker.observe("dev_leak_a", install + 2 * DAY, True, 40)
    drop_alone(tracker, "dev_leak_a", install + 3 * DAY)
    again = item(tracker, "dev_leak_a", install + 4 * DAY)
    assert (again["kind"], again["since"], again["news"]) == ("offline", install + 3 * DAY, True)


# RECHARGE SOON -------------------------------------------------------------


def test_recharge_soon_at_15_or_under():
    tracker = started(meta("leak_a"), meta("leak_b"), levels={"dev_leak_a": 15, "dev_leak_b": 16})
    assert item(tracker, "dev_leak_a", T0)["kind"] == "recharge"
    assert item(tracker, "dev_leak_a", T0)["since"] == T0
    assert item(tracker, "dev_leak_b", T0)["kind"] == "ok"


def test_recharge_soon_when_the_28_day_slope_passes_7_within_30_days():
    tracker = started(meta("leak_a"), meta("leak_b"))
    falling = [round(32 - 0.5 * n, 1) for n in range(28)]  # 32 down to 18.5
    flat = [20 + (n % 2) for n in range(28)]
    end = daily(tracker, "dev_leak_a", T0, falling)
    daily(tracker, "dev_leak_b", T0, flat)
    assert item(tracker, "dev_leak_a", end)["kind"] == "recharge"  # 18.5 - 15 < 7
    assert item(tracker, "dev_leak_b", end)["kind"] == "ok"


def test_no_slope_from_too_few_days():
    assert mt.slope_per_day([(d, 30 - d) for d in range(6)]) is None
    assert mt.slope_per_day([(d % 3, 30) for d in range(9)]) is None
    assert mt.slope_per_day([(d, 30 - d) for d in range(0, 28, 2)]) == -1


def test_never_recharge_soon_for_a_model_whose_percent_says_nothing():
    tracker = started(meta("temp_a", shape="temp", model_id="3RTHS0224Z"), meta("leak_a"), levels={"dev_temp_a": 3})
    got = item(tracker, "dev_temp_a", T0)
    assert (got["kind"], got["no_percent"]) == ("ok", True)


def test_recharge_soon_stays_until_a_charge():
    tracker = started(meta("leak_a"), meta("leak_b"), levels={"dev_leak_a": 14})
    assert item(tracker, "dev_leak_a", T0)["kind"] == "recharge"
    t = daily(tracker, "dev_leak_a", T0 + DAY, [16, 17, 16])
    assert item(tracker, "dev_leak_a", t)["kind"] == "recharge"
    rise = daily(tracker, "dev_leak_a", t + DAY, [39])
    assert item(tracker, "dev_leak_a", rise)["kind"] == "recharge"  # not held a day yet
    held = daily(tracker, "dev_leak_a", rise + DAY, [40])
    got = item(tracker, "dev_leak_a", held)
    assert (got["kind"], got["since"], got["last_charged"]) == ("ok", None, rise)


# CHARGED -------------------------------------------------------------------


def test_a_rise_that_does_not_hold_a_day_is_no_charge():
    tracker = started(meta("leak_a"), meta("leak_b"), levels={"dev_leak_a": 22})
    t = daily(tracker, "dev_leak_a", T0 + DAY, [22, 22, 40])
    assert tracker.devices["dev_leak_a"]["rise"] == {"at": t, "base": 22}
    t = daily(tracker, "dev_leak_a", t + DAY, [30])  # the first reading 24 h later fell back
    assert tracker.devices["dev_leak_a"]["rise"] is None
    assert item(tracker, "dev_leak_a", t)["last_charged"] is None


def test_the_first_reading_24_hours_later_decides():
    tracker = started(meta("leak_a"), meta("leak_b"), levels={"dev_leak_a": 22})
    rise = T0 + DAY + 12 * H
    tracker.observe("dev_leak_a", rise, True, 39)
    tracker.observe("dev_leak_a", rise + 20 * H, True, 25)  # inside the day: no say
    tracker.readings(rise + DAY, {"dev_leak_a": 38})  # the tick's reading, a day on
    assert item(tracker, "dev_leak_a", rise + DAY)["last_charged"] == rise


def test_a_charge_compares_with_the_lowest_of_the_last_14_days_only():
    tracker = started(meta("leak_a"), meta("leak_b"), levels={"dev_leak_a": 10})
    t = daily(tracker, "dev_leak_a", T0 + DAY, [20] * 15 + [33, 33])  # 10 is 16 days back
    assert item(tracker, "dev_leak_a", t)["last_charged"] is None


def test_full_at_is_the_median_of_the_7_days_after_the_rise():
    tracker = started(meta("leak_a"), meta("leak_b"), levels={"dev_leak_a": 24})
    rise = daily(tracker, "dev_leak_a", T0 + DAY, [24, 41])
    t = daily(tracker, "dev_leak_a", rise + DAY, [40, 41, 39, 40, 40, 38, 40, 30])
    got = item(tracker, "dev_leak_a", t)
    assert (got["last_charged"], got["full_at"]) == (rise, 40)
    assert tracker.devices["dev_leak_a"]["full_at"] == 40


def test_a_dead_device_back_charged_clears_and_is_charged():
    tracker = started(meta("leak_a"), meta("leak_b"), levels={"dev_leak_a": 6})
    drop_alone(tracker, "dev_leak_a", T0 + H)
    tracker.devices["dev_leak_a"]["dismissed"] = True  # part C's field
    dead = item(tracker, "dev_leak_a", T0 + 40 * DAY)
    assert (dead["kind"], dead["dismissed"]) == ("dead", True)
    back = T0 + 40 * DAY + H
    tracker.observe("dev_leak_a", back, True, 6)  # first the old cached value
    tracker.refresh(back)
    got = item(tracker, "dev_leak_a", back)
    assert (got["kind"], got["dismissed"]) == ("recharge", False)  # reports again: dead clears
    tracker.observe("dev_leak_a", back + 600, True, 40)  # then the charged one
    tracker.readings(back + DAY + 600, {"dev_leak_a": 40})
    got = item(tracker, "dev_leak_a", back + DAY + 600)
    assert (got["kind"], got["last_charged"]) == ("ok", back + 600)


def test_find_charges_on_daily_samples():
    series = [(d, 30 - d) for d in range(8)] + [(8, 39), (9, 39), (10, 38)]
    assert mt.find_charges(series) == [8]
    gap = [(0, 7), (1, 6), (40, 40), (41, 40)]  # silent at 6, back charged
    assert mt.find_charges(gap) == [40]
    blip = [(0, 22), (1, 40), (2, 23)]
    assert mt.find_charges(blip) == []


# PERCENT SAYS NOTHING, learned ---------------------------------------------


def test_silent_from_90_or_more_teaches_that_its_percent_says_nothing():
    tracker = started(meta("temp_b", "mqtt", "temp"), meta("temp_c", "mqtt", "temp"), levels={"dev_temp_b": 100})
    drop_alone(tracker, "dev_temp_b", T0 + H)
    got = item(tracker, "dev_temp_b", T0 + H + DAY)
    assert (got["kind"], got["no_percent"]) == ("offline", True)
    tracker.observe("dev_temp_b", T0 + 5 * DAY, True, 5)
    got = item(tracker, "dev_temp_b", T0 + 5 * DAY)
    assert (got["kind"], got["no_percent"]) == ("ok", True)  # never recharge soon now


# NEWS, snooze, dismiss -----------------------------------------------------


def test_news_is_a_silence_under_7_days_not_snoozed_not_dismissed():
    tracker = started(meta("leak_a"), meta("leak_b"), meta("leak_c"))
    t = T0 + H
    drop_alone(tracker, "dev_leak_a", t)
    drop_alone(tracker, "dev_leak_b", t)
    assert item(tracker, "dev_leak_a", t + 6 * DAY)["news"] is True
    assert item(tracker, "dev_leak_a", t + 7 * DAY)["news"] is False
    tracker.devices["dev_leak_b"]["snoozed_until"] = float(t + 3 * DAY)  # part C's field
    snoozed = item(tracker, "dev_leak_b", t + 2 * DAY)
    assert (snoozed["news"], snoozed["snoozed_until"]) == (False, t + 3 * DAY)
    assert alerts(tracker, t + 2 * DAY) == 1
    assert item(tracker, "dev_leak_b", t + 3 * DAY)["snoozed_until"] is None
    assert alerts(tracker, t + 3 * DAY) == 2
    tracker.devices["dev_leak_b"]["dismissed"] = True
    assert alerts(tracker, t + 3 * DAY) == 1


# Weeks ---------------------------------------------------------------------


def test_weeks_are_52_weekly_means_oldest_first():
    now = T0 + 20 * DAY + H
    today = mt.day_of(now)
    days = {today - 13 + d: 40.0 for d in range(7)}  # the week before this one
    days[today - 1] = 36.5  # this week: the 7 days ending today
    days[today] = 36.0
    weeks = mt.weeks_of(days, now)
    assert len(weeks) == 52 and weeks[-1] == 36 and weeks[-2] == 40  # 36.25 -> 36
    assert weeks[:-2] == [None] * 50
    days[today - 6] = 37.5
    assert mt.weeks_of(days, now)[-1] == 37  # 36.67 -> 37
    assert mt.weeks_of(days, now + DAY)[-2:] == [40, 36]  # a day on, the weeks move with it


# Back-fill -----------------------------------------------------------------


def _rows(first_day, levels):
    return [((first_day + n) * DAY, (first_day + n + 1) * DAY, level) for n, level in enumerate(levels) if level is not None]


def test_backfill_fills_the_year_finds_charges_and_dates_old_silences():
    leak_a, leak_b, leak_c = meta("leak_a"), meta("leak_b"), meta("leak_c")
    now = T0 + 200 * DAY
    tracker = Tracker()
    tracker.set_devices([leak_a, leak_b, leak_c])
    tracker.begin(now)
    tracker.observe("dev_leak_a", now, False)  # silent for months already
    tracker.observe("dev_leak_b", now, True, 39)
    tracker.observe("dev_leak_c", now, True, 30)
    tracker.refresh(now)
    assert item(tracker, "dev_leak_a", now)["kind"] == "ok"  # nothing known yet
    first = mt.day_of(T0)
    tracker.backfill(
        now,
        {
            "dev_leak_a": _rows(first, [38] * 30 + [20, 12, 7, 5]),
            "dev_leak_b": _rows(first, [24] * 20 + [40] * 180),
            "dev_leak_c": _rows(first, [30] * 200),
        },
    )
    a = item(tracker, "dev_leak_a", now + 1)
    assert (a["kind"], a["since"], a["level"], a["news"]) == ("dead", (first + 34) * DAY, 5, False)
    b = item(tracker, "dev_leak_b", now + 1)
    assert (b["last_charged"], b["full_at"]) == ((first + 20) * DAY, 40)
    assert alerts(tracker, now + 1) == 1
    assert sum(w is not None for w in item(tracker, "dev_leak_c", now + 1)["weeks"]) == 29


def test_backfill_learns_from_a_lone_gap_at_90_or_more():
    temp_b, temp_c = meta("temp_b", "mqtt", "temp"), meta("temp_c", "mqtt", "temp")
    now = T0 + 60 * DAY
    tracker = started(temp_b, temp_c, now=now)
    first = mt.day_of(T0)
    tracker.backfill(
        now,
        {
            "dev_temp_b": _rows(first, [100] * 10 + [None] * 5 + [100] * 45),
            "dev_temp_c": _rows(first, [100] * 60),
        },
    )
    assert item(tracker, "dev_temp_b", now)["no_percent"] is True
    assert item(tracker, "dev_temp_c", now)["no_percent"] is False


def test_backfill_holds_an_integration_that_went_quiet_together_for_24_hours():
    a, b = meta("temp_a", "mqtt", "temp"), meta("temp_b", "mqtt", "temp")
    now = T0 + 60 * DAY
    tracker = Tracker()
    tracker.set_devices([a, b])
    tracker.begin(now)
    tracker.observe("dev_temp_a", now, False)
    tracker.observe("dev_temp_b", now, False)
    first = mt.day_of(T0)
    tracker.backfill(now, {"dev_temp_a": _rows(first, [80] * 30), "dev_temp_b": _rows(first, [70] * 30)})
    assert alerts(tracker, now + 1) == 0
    assert item(tracker, "dev_temp_a", now + 1)["kind"] == "ok"
    assert alerts(tracker, now + DAY - 1) == 0
    assert alerts(tracker, now + DAY) == 2  # a mass drop at the install: excused 24 h, no more
    got = item(tracker, "dev_temp_a", now + DAY)
    assert (got["kind"], got["since"], got["news"]) == ("offline", (first + 30) * DAY, False)


def test_backfill_does_not_override_live_samples():
    tracker = started(meta("leak_a"), meta("leak_b"), levels={"dev_leak_a": 33})
    tracker.backfill(T0 + H, {"dev_leak_a": [(T0 - 12 * H, T0 + 12 * H, 30.0)]})
    assert tracker.devices["dev_leak_a"]["days"][mt.day_of(T0)] == 33
    assert tracker.backfilled


# Timers, the store ---------------------------------------------------------


def test_next_wake_is_the_next_moment_the_view_can_change():
    tracker = started(meta("leak_a"), meta("leak_b"))
    t = T0 + H
    tracker.observe("dev_leak_a", t, False)
    tracker.refresh(t)
    assert tracker.next_wake(t) == t + mt.RESTART_WINDOW + 1
    tracker.refresh(t + mt.RESTART_WINDOW + 1)
    assert tracker.next_wake(t + mt.RESTART_WINDOW + 1) == t + DAY
    tracker.refresh(t + DAY)
    assert tracker.next_wake(t + DAY) == t + mt.NEWS_FOR


def test_the_store_round_trips_through_json():
    tracker = started(meta("leak_a"), meta("leak_b"), levels={"dev_leak_a": 22})
    daily(tracker, "dev_leak_a", T0 + DAY, [22, 40])
    drop_alone(tracker, "dev_leak_b", T0 + 3 * DAY)
    now = T0 + 5 * DAY
    tracker.refresh(now)
    saved = json.loads(json.dumps(tracker.dump(now)))
    again = Tracker(saved)
    again.set_devices(list(tracker.meta.values()))
    assert again.view(now) == tracker.view(now)
    assert Tracker({"devices": {"dev_x": {"days": {"bad": 1, "5": "x", "6": 40}, "kind": "??"}}}).devices["dev_x"][
        "days"
    ] == {6: 40.0}


# The contract ---------------------------------------------------------------

# The shape of sensor.gramtrack_maintenance's attributes, from the contract
# both the integration and the app build against.
CONTRACT_ITEM = {
    "device": (str,),
    "name": (str,),
    "area": (str,),
    "shape": (str,),
    "entity": (str,),
    "kind": (str,),
    "since": (int, type(None)),
    "level": (int, type(None)),
    "news": (bool,),
    "snoozed_until": (int, type(None)),
    "dismissed": (bool,),
    "last_charged": (int, type(None)),
    "full_at": (int, type(None)),
    "no_percent": (bool,),
    "weeks": (list,),
}


def _fixture():
    devices = [
        meta("leak_a", area="Area 1"),
        meta("leak_b", area="Area 2"),
        meta("door_a", shape="door", area="Area 3"),
        meta("leak_c", area="Area 4"),
        meta("temp_a", shape="temp", model="3RTHS0224Z", area="Area 5"),
        meta("leak_d", area="Area 6"),
    ]
    tracker = started(*devices, levels={"dev_leak_a": 5, "dev_leak_c": 24, "dev_temp_a": 100})
    drop_alone(tracker, "dev_leak_a", T0 + H)
    drop_alone(tracker, "dev_door_a", T0 + 2 * H)
    drop_alone(tracker, "dev_temp_a", T0 + 3 * H)
    daily(tracker, "dev_leak_c", T0 + DAY, [24, 40, 39, 38] + [13] * 10)
    now = T0 + 20 * DAY
    drop_alone(tracker, "dev_leak_b", now - 3 * DAY)
    tracker.devices["dev_door_a"]["snoozed_until"] = float(now + 30 * DAY)
    tracker.devices["dev_temp_a"]["dismissed"] = True
    tracker.refresh(now)
    return tracker, now


def test_the_output_has_the_contract_shape():
    tracker, now = _fixture()
    state, attrs = tracker.view(now)
    assert set(attrs) == {"v", "as_of", "items"}
    assert type(attrs["v"]) is int and attrs["v"] == 1
    assert type(attrs["as_of"]) is int and attrs["as_of"] == now
    kinds = {}
    for got in attrs["items"]:
        assert set(got) == set(CONTRACT_ITEM)
        for key, types in CONTRACT_ITEM.items():
            assert type(got[key]) in types, (got["device"], key, got[key])
        assert got["shape"] in mt.SHAPES and got["kind"] in mt.KINDS
        assert len(got["weeks"]) == 52
        assert all(w is None or type(w) is int for w in got["weeks"])
        assert got["level"] is None or 0 <= got["level"] <= 100
        kinds[got["device"]] = got["kind"]
    assert kinds == {
        "dev_leak_a": "dead",
        "dev_leak_b": "offline",
        "dev_door_a": "offline",
        "dev_leak_c": "recharge",
        "dev_temp_a": "offline",
        "dev_leak_d": "ok",
    }
    assert state == 2  # leak_a and leak_b; door_a snoozed, temp_a dismissed
    json.dumps(attrs)  # the state machine's attributes must be JSON
