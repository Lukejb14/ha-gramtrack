"""One replay of a year of weekly battery numbers through the maintenance rules.

Run: python3 -m pytest tests -q

The curves are shaped like real ones (neutral names, made-up numbers):
rechargeable leak sensors that read about 40% when full, sit there for
months, then fall to silence; sensors that start near 80% and fall in a
straight line; temperature sensors that read 100% until the day they stop.
Each day at noon (UTC) every device reports that week's number, or is
unavailable when the week has none. Two Zigbee restarts and two Home
Assistant restarts happen on the way. At the end of each month the kind
of each device is checked against the table below. Then the same year,
handed to a fresh tracker as the recorder's daily means, must give the
same charges, silences and kinds.
"""

import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "gramtrack"))

import maintenance as mt  # noqa: E402
from maintenance import DAY, Tracker  # noqa: E402

T0 = 1767571200  # Monday 2026-01-05 00:00 UTC; week w is days 7w to 7w+6
H = 3600
WEEKS = 52
NONE = None


def flat(value, weeks):
    return [value] * weeks


def line(start, per_week, weeks):
    return [round(start + per_week * w) for w in range(weeks)]


def off(weeks):
    return [NONE] * weeks


CURVES = {
    # Rechargeable, about 38 for months, then falls and goes silent at 5 (June).
    "leak_a": flat(38, 14) + [37, 36, 34, 30, 24, 17, 11, 5] + off(30),
    # Started near 80, straight down a point a week, silent at 36 (mid-November).
    "leak_b": line(80, -1, 45) + off(7),
    # A door sensor, slower, silent at 40 (end of September).
    "door_b": line(62, -0.6, 38) + off(14),
    # Low, flat, charged in April (23 to 39), slow, then falling fast.
    "leak_c": [30, 28, 26, 25, 24, 23] + flat(23, 10) + line(39, -0.26, 28) + [30, 26, 22, 18, 15, 13, 12, 11],
    # A model whose percent says nothing: 100 until silent in July.
    "temp_a": flat(100, 27) + off(25),
    # Reads 100 until silent in October; the model is not on the list, so it is learned.
    "temp_b": flat(100, 40) + off(12),
    # Its integration's other device, reporting all year.
    "temp_c": flat(100, 52),
    # A new sensor, paired in November.
    "leak_d": off(44) + [41, 41, 40, 40, 40, 40, 40, 40],
    # Runs down to 6 in February, silent (dead), back charged in April.
    "leak_e": [30, 25, 20, 15, 11, 8, 6] + off(8) + line(40, -0.1, 37),
    # A button, slow.
    "button_a": line(100, -0.2, 52),
}

DEVICES = {
    "leak_a": ("zha", "leak", ""),
    "leak_b": ("zha", "leak", ""),
    "door_b": ("zha", "door", ""),
    "leak_c": ("zha", "leak", ""),
    "temp_a": ("zha", "temp", "3RTHS0224Z"),
    "temp_b": ("mqtt", "temp", "TH lite"),
    "temp_c": ("mqtt", "temp", "3RTHS0224Z"),
    "leak_d": ("zha", "leak", ""),
    "leak_e": ("zha", "leak", ""),
    "button_a": ("zha", "button", ""),
}

# The kind at the end of each month, January to December ("-": not tracked yet).
EXPECTED = {
    "leak_a":   "ok ok ok ok recharge dead dead dead dead dead dead dead",
    "leak_b":   "ok ok ok ok ok ok ok ok ok ok offline offline",
    "door_b":   "ok ok ok ok ok ok ok ok offline offline offline offline",
    "leak_c":   "ok ok ok ok ok ok ok ok ok ok recharge recharge",
    "temp_a":   "ok ok ok ok ok ok offline offline offline offline offline offline",
    "temp_b":   "ok ok ok ok ok ok ok ok ok offline offline offline",
    "temp_c":   "ok ok ok ok ok ok ok ok ok ok ok ok",
    "leak_d":   "- - - - - - - - - - ok ok",
    "leak_e":   "recharge dead dead ok ok ok ok ok ok ok ok ok",
    "button_a": "ok ok ok ok ok ok ok ok ok ok ok ok",
}

# Day index (from T0) of each month's last day in 2026.
MONTH_ENDS = [26, 54, 85, 115, 146, 176, 207, 238, 268, 299, 329, 360]
ZIGBEE_RESTARTS = {70, 210}  # every reporting ZHA device drops for 8 s
HA_RESTARTS = {236: 12 * H + 120, 266: 18 * H}  # day: seconds into it


def _meta(name):
    integration, shape, model = DEVICES[name]
    entity = {
        "leak": ("binary_sensor.{}", "moisture"),
        "door": ("binary_sensor.{}", "door"),
        "temp": ("sensor.{}_temperature", "temperature"),
        "button": ("event.{}_button", "button"),
    }[shape]
    return {
        "id": name,
        "name": name,
        "area": "",
        "integration": integration,
        "model": model,
        "model_id": "",
        "battery": f"sensor.{name}_battery",
        "entities": [
            {"entity": entity[0].format(name), "device_class": entity[1], "category": None},
            {"entity": f"sensor.{name}_battery", "device_class": "battery", "category": "diagnostic"},
        ],
    }


def _tracked(week):
    return [_meta(name) for name in DEVICES if not (name == "leak_d" and week < 44)]


def _value(name, day):
    return CURVES[name][day // 7]


def _kinds(tracker, now):
    tracker.refresh(now)
    return {item["device"]: item for item in tracker.view(now)[1]["items"]}


def _replay():
    for name, curve in CURVES.items():
        assert len(curve) == WEEKS, name
    tracker = Tracker()
    tracker.set_devices(_tracked(0))
    tracker.begin(T0)
    seen = {}
    news_at_month_end = {}
    restarts_checked = []
    for day in range(WEEKS * 7):
        week = day // 7
        noon = T0 + day * DAY + 12 * H
        if day == 44 * 7:
            tracker.set_devices(_tracked(week))
        for meta in tracker.meta.values():
            level = _value(meta["id"], day)
            tracker.observe(meta["id"], noon, level is not None, level)
        tracker.refresh(noon)
        tracker.refresh(noon + mt.RESTART_WINDOW + 1)  # the glue's wake after a drop
        if day in ZIGBEE_RESTARTS:
            t = noon + H
            live = [m["id"] for m in tracker.meta.values() if m["integration"] == "zha" and _value(m["id"], day) is not None]
            for n, device_id in enumerate(live):
                tracker.observe(device_id, t + n, False)
            tracker.refresh(t + len(live))
            for n, device_id in enumerate(live):
                tracker.observe(device_id, t + 8 + n, True, _value(device_id, day))
            tracker.refresh(t + 8 + len(live))
            tracker.refresh(t + 2 * mt.RESTART_WINDOW)
        if day in HA_RESTARTS:
            stop = T0 + day * DAY + HA_RESTARTS[day]
            saved = json.loads(json.dumps(tracker.dump(stop)))
            start = stop + 300
            tracker = Tracker(saved)
            tracker.set_devices(_tracked(week))
            tracker.begin(start)
            for meta in tracker.meta.values():  # everything reads unavailable at first
                tracker.observe(meta["id"], start, False)
            tracker.refresh(start + 30)
            for meta in tracker.meta.values():
                level = _value(meta["id"], day)
                if level is not None:
                    tracker.observe(meta["id"], start + 45, True, level)
            tracker.refresh(start + 2 * mt.RESTART_WINDOW)
        if day in ZIGBEE_RESTARTS or day in HA_RESTARTS:
            # Each restart's devices are back: none still waits on its 24 h
            # excuse, so none can turn offline from the restart a day later.
            waiting = sorted(d for d, record in tracker.devices.items() if record["held"])
            assert waiting == [], (day, waiting)
            restarts_checked.append(day)
        tracker.tick(noon + 120, {m["id"]: _value(m["id"], day) for m in tracker.meta.values()})
        if day in MONTH_ENDS:
            month = MONTH_ENDS.index(day)
            items = _kinds(tracker, noon + 600)
            for name in DEVICES:
                seen.setdefault(name, []).append(items[name]["kind"] if name in items else "-")
            news_at_month_end[month] = {name for name, got in items.items() if got["news"]}
    assert restarts_checked == sorted(ZIGBEE_RESTARTS | set(HA_RESTARTS))
    end = T0 + (WEEKS * 7 - 1) * DAY + 13 * H
    return tracker, seen, news_at_month_end, end


def test_a_year_replayed_gives_the_expected_kind_per_device_per_month():
    _, seen, _, _ = _replay()
    assert {name: " ".join(kinds) for name, kinds in seen.items()} == {
        name: " ".join(row.split()) for name, row in EXPECTED.items()
    }


def test_the_replay_news_charges_and_learning():
    tracker, _, news, end = _replay()
    assert news[1] == {"leak_e"}  # end of February: silent since the 23rd
    assert news[8] == {"door_b"}  # end of September: silent since the 28th
    assert news[10] == set()  # leak_b went silent on November 16: two weeks by the 30th
    assert all(not names for month, names in news.items() if month not in (1, 8))
    items = _kinds(tracker, end)
    day = mt.day_of
    assert day(items["leak_c"]["last_charged"]) == day(T0) + 16 * 7  # Monday, April 20
    assert items["leak_c"]["full_at"] == 39
    assert day(items["leak_e"]["last_charged"]) == day(T0) + 15 * 7  # back charged, April 13
    assert items["leak_a"]["last_charged"] is None
    assert items["temp_b"]["no_percent"] and items["temp_a"]["no_percent"]
    assert not items["leak_b"]["no_percent"]
    assert day(items["leak_a"]["since"]) == day(T0) + 22 * 7  # Monday, June 8
    assert (items["leak_a"]["level"], items["leak_b"]["level"], items["door_b"]["level"]) == (5, 36, 40)
    assert day(items["door_b"]["since"]) == day(T0) + 38 * 7
    assert items["leak_c"]["level"] == 11
    weeks = items["leak_c"]["weeks"]
    assert weeks[16] == 39 and weeks[15] == 23 and weeks[-1] == 11
    assert items["leak_d"]["weeks"][:44] == [None] * 44
    assert tracker.view(end)[0] == 5  # leak_a, leak_b, door_b, temp_a, temp_b


def test_the_same_year_from_the_recorder_gives_the_same_answers():
    live, _, _, end = _replay()
    fresh = Tracker()
    fresh.set_devices(_tracked(51))
    fresh.begin(end)
    last_day = WEEKS * 7 - 1
    for meta in fresh.meta.values():
        level = _value(meta["id"], last_day)
        fresh.observe(meta["id"], end, level is not None, level)
    fresh.refresh(end)
    series = {
        name: [
            ((mt.day_of(T0) + d) * DAY, (mt.day_of(T0) + d + 1) * DAY, _value(name, d))
            for d in range(last_day)
            if _value(name, d) is not None
        ]
        for name in DEVICES
    }
    fresh.backfill(end, series)
    a, b = _kinds(live, end + 60), _kinds(fresh, end + 60)
    for name in DEVICES:
        got, want = b[name], a[name]
        assert got["kind"] == want["kind"], name
        assert got["no_percent"] == want["no_percent"], name
        assert got["level"] == want["level"], name
        # A recharge item's since is when that tracker opened it; the
        # recorder can't say when that would have been.
        keys = ("since", "last_charged") if got["kind"] != "recharge" else ("last_charged",)
        for key in keys:
            assert (got[key] is None) == (want[key] is None), (name, key)
            if got[key] is not None:
                assert mt.day_of(got[key]) == mt.day_of(want[key]), (name, key)
        assert got["news"] is False
    assert b["leak_c"]["full_at"] == a["leak_c"]["full_at"]
    assert fresh.view(end + 60)[0] == live.view(end + 60)[0]
