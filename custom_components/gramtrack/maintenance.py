"""Maintenance: which tracked battery device needs a hand (the read-only part).

Pure: no Home Assistant import (like ``layout.py``), so the repository's
plain ``python3 -m pytest tests -q`` runs every rule here. The glue,
``maintenance_coordinator.py``, finds the devices in the registries, tells a
``Tracker`` what Home Assistant shows (a device up or down, its battery
level, a daily tick, the recorder's daily means once), saves
``Tracker.dump()`` in its store and publishes ``Tracker.view()`` as
``sensor.gramtrack_maintenance``.

Times are epoch seconds; a day is a UTC day (``day_of``). Home Assistant's
own time zone is never used.

The rules (each number is a constant below):
- SILENT: every entity of the device unavailable for 24 h, alone. A drop
  is not the device's own when half or more of its integration's reporting
  devices, and at least two, dropped within the same 60 s (a restart).
  That excuses them for 24 h at most: when a device of the integration
  reports within 24 h of the drop, each one's own 24 h start then; when
  none does, the excuse ends and every device of the drop is silent since
  the drop, all together (a dead coordinator must not look clean). Home
  Assistant's own start counts as such a restart, so nothing starts a 24 h
  clock at a start; a silence already counting keeps its ``since`` and
  clock from the store.
- SILENT AT INSTALL: a device down when first seen (at the install, or
  when it is new to the store) counts as silent since its last statistic
  (the back-fill) or, without one, since that moment. Its silence is never
  news: nothing turns amber at an install.
- DEAD or OFFLINE: a silent device whose last level was 10% or under is
  dead, else offline. A model whose percent says nothing is always offline.
- RECHARGE SOON: reporting, and 15% or under, or the last 28 days' slope
  takes it under 7% within 30 days. Never for a model whose percent says
  nothing. It stays until a charge (or a silence).
- PERCENT SAYS NOTHING: a model in ``NO_PERCENT_MODELS``, or learned: it
  went silent from 90% or more.
- CHARGED: a reading 15 points or more above the lowest daily sample of the
  last 14 days (or above the last level before a silence) that still is at
  the first reading 24 h later. The date is the rise; "full at" is the
  median of the 7 daily samples after it. The back-fill finds them too.
- CLEARS: dead and offline clear when the device reports again; recharge
  soon clears on a charge.
- NEWS: dead or offline since under 7 days, not snoozed, not dismissed,
  and not already silent at its install.
- Snooze and dismiss (set by part C) hide an item from the count and from
  the news; dismiss lasts until the device reports again.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import math
from statistics import median
from typing import Any

CONTRACT_VERSION = 1

# The Zigbee integrations whose battery devices are tracked: ZHA, and MQTT
# for Zigbee2MQTT. The one place the list lives.
TRACKED_DOMAINS = ("zha", "mqtt")

DAY = 86_400
SILENT_AFTER = DAY  # unavailable this long, alone: silent
RESTART_WINDOW = 60  # seconds: drops this close together may be one restart
RESTART_SHARE = 0.5  # ... when they are this share of the reporting devices
RESTART_MIN_DEVICES = 2  # ... and at least this many (one device is alone)
DEAD_AT = 10  # last level before the silence at or under this: dead
RECHARGE_AT = 15  # reporting at or under this: recharge soon
SLOPE_DAYS = 28  # the slope is fitted on this many days of samples
SLOPE_HORIZON_DAYS = 30  # ... and must not take the level under
SLOPE_FLOOR = 7  # ... this within this many days
SLOPE_MIN_SAMPLES = 7  # a slope needs this many samples
SLOPE_MIN_SPAN_DAYS = 14  # ... spread over at least this many days
NO_PERCENT_FROM = 90  # went silent from this or more: its percent says nothing
# Models whose percent says nothing: Third Reality's temperature and
# humidity sensors (3RTHS...) read 100% until the day they stop. Matched,
# case-blind, in the device's model or model id.
NO_PERCENT_MODELS = ("3RTHS",)
CHARGE_RISE = 15  # points above the baseline that make a rise
CHARGE_LOOKBACK_DAYS = 14  # the baseline: the lowest sample of these days
CHARGE_HOLD = DAY  # the rise must still stand at the first reading this later
FULL_AT_DAYS = 7  # "full at": the median of these many days after the rise
NEWS_FOR = 7 * DAY
WEEKS = 52
KEEP_DAYS = WEEKS * 7 + CHARGE_LOOKBACK_DAYS  # daily samples kept per device
BACKFILL_DAYS = KEEP_DAYS  # the recorder is asked for this many days, once

SHAPES = ("leak", "door", "temp", "button", "other")
KINDS = ("dead", "offline", "recharge", "ok")
_SILENT = "silent"  # stored kind; shown as dead or offline
_KIND_ORDER = {"dead": 0, "offline": 1, "recharge": 2, "ok": 3}

# (shape, entity domain, device classes or None for any), first match wins.
_SHAPE_RULES: tuple[tuple[str, str, frozenset[str] | None], ...] = (
    ("leak", "binary_sensor", frozenset({"moisture"})),
    ("door", "binary_sensor", frozenset({"door", "window", "opening", "garage_door"})),
    ("temp", "sensor", frozenset({"temperature"})),
    ("button", "event", None),
)


def day_of(t: float) -> int:
    """The UTC day of an epoch time."""
    return int(t // DAY)


def _half_up(value: float) -> int:
    return int(math.floor(value + 0.5))


def _epoch(value: Any) -> int | None:
    return None if value is None else int(value)


def _number(value: Any) -> float | None:
    """A finite number from 0 to 100, or None."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0 or number > 100:
        return None
    return round(number, 1)


def describe(meta: Mapping[str, Any]) -> tuple[str, str]:
    """A device's ``shape`` and main ``entity``.

    ``meta["entities"]`` are the device's enabled entities in registry
    order, each ``{"entity": str, "device_class": str | None, "category":
    "config" | "diagnostic" | None}``. The first entity a rule of
    ``_SHAPE_RULES`` matches gives both; else the shape is ``other`` and the
    entity the first one that is neither a configuration nor a diagnostic
    one, nor the battery; else the battery.
    """
    rows = [
        row
        for row in meta.get("entities") or []
        if isinstance(row, Mapping) and isinstance(row.get("entity"), str) and row["entity"]
    ]
    for shape, domain, classes in _SHAPE_RULES:
        for row in rows:
            if row["entity"].split(".", 1)[0] != domain:
                continue
            if classes is None or row.get("device_class") in classes:
                return shape, row["entity"]
    battery = meta.get("battery") or ""
    for row in rows:
        if not row.get("category") and row["entity"] != battery:
            return "other", row["entity"]
    return "other", battery


def model_says_nothing(meta: Mapping[str, Any]) -> bool:
    """True for a model in ``NO_PERCENT_MODELS``."""
    text = f"{meta.get('model') or ''} {meta.get('model_id') or ''}".upper()
    return any(model.upper() in text for model in NO_PERCENT_MODELS)


def weeks_of(days: Mapping[int, float], now: float) -> list[int | None]:
    """52 weekly means, oldest first; the last week ends today (UTC days).

    A week with no sample is None; a mean is rounded to a whole percent.
    """
    today = day_of(now)
    out: list[int | None] = []
    for week in range(WEEKS):
        last = today - 7 * (WEEKS - 1 - week)
        values = [days[d] for d in range(last - 6, last + 1) if d in days]
        out.append(_half_up(sum(values) / len(values)) if values else None)
    return out


def slope_per_day(samples: Iterable[tuple[int, float]]) -> float | None:
    """The least-squares slope (points a day) of ``(day, level)`` samples.

    None with fewer than ``SLOPE_MIN_SAMPLES`` samples or a span under
    ``SLOPE_MIN_SPAN_DAYS`` days.
    """
    points = list(samples)
    if len(points) < SLOPE_MIN_SAMPLES:
        return None
    xs = [p[0] for p in points]
    if max(xs) - min(xs) < SLOPE_MIN_SPAN_DAYS:
        return None
    mean_x = sum(xs) / len(xs)
    mean_y = sum(p[1] for p in points) / len(points)
    spread = sum((x - mean_x) ** 2 for x in xs)
    if spread == 0:
        return None
    return sum((p[0] - mean_x) * (p[1] - mean_y) for p in points) / spread


def find_charges(samples: Iterable[tuple[int, float]]) -> list[int]:
    """The days of the charges in a daily series of ``(day, level)``.

    The live rule, on daily samples: a day 15 points or more above the
    lowest of the 14 days before it (after the last charge), or above the
    last level before a gap of a day or more (a silence), whose next sample
    still is. The first day of the rise is the charge's day.
    """
    ordered = sorted(samples)
    charges: list[int] = []
    seen: list[tuple[int, float]] = []
    pending: tuple[int, float] | None = None
    before: float | None = None
    for day, level in ordered:
        if seen and day - seen[-1][0] > 1:
            before = seen[-1][1]
        confirmed = False
        if pending is not None:
            if level >= pending[1] + CHARGE_RISE:
                charges.append(pending[0])
                confirmed = True
            pending = None
        if not confirmed:
            last = charges[-1] if charges else None
            window = [
                value
                for d, value in seen
                if day - CHARGE_LOOKBACK_DAYS <= d < day and (last is None or d > last)
            ]
            if before is not None:
                window.append(before)
            if window and level >= min(window) + CHARGE_RISE:
                pending = (day, min(window))
        if before is not None and level != before:
            before = None
        seen.append((day, level))
    return charges


def _median_after(days: Mapping[int, float], rise_day: int) -> int | None:
    values = [days[d] for d in range(rise_day + 1, rise_day + 1 + FULL_AT_DAYS) if d in days]
    return _half_up(median(values)) if values else None


def _new_record() -> dict[str, Any]:
    return {
        "down": False,  # every entity unavailable (or no state)
        "down_at": None,  # the drop: last moment known reporting (the "since")
        "clock": None,  # its 24 h started here (a drop alone)
        "pending": False,  # dropped under 60 s ago: alone or a restart, not judged yet
        "held": False,  # dropped with its integration: waits for a peer to report
        "held_at": None,  # ... since here, 24 h at most (the drop, or the start)
        "quiet": False,  # down when first seen (the install): its silence is no news
        "undated": False,  # down when first seen, no history: since = first sight
        "kind": "ok",  # ok | recharge | silent
        "kind_since": None,
        "level": None,  # last battery level read while reporting
        "before": None,  # the level when it last dropped, until a new value is read
        "seen": None,  # last moment known reporting (stamped when saved)
        "days": {},  # UTC day -> the day's latest level
        "rise": None,  # {"at": epoch, "base": level}: a rise waiting for its 24 h
        "charged": None,  # epoch of the last charge's rise
        "full_at": None,  # its median, once the 7 days are in
        "learned": False,  # went silent from 90% or more
        "snoozed_until": None,  # part C
        "dismissed": False,  # part C
    }


def _load_record(raw: Any) -> dict[str, Any]:
    record = _new_record()
    if not isinstance(raw, Mapping):
        return record
    for key in ("down", "pending", "held", "quiet", "undated", "learned", "dismissed"):
        record[key] = bool(raw.get(key, record[key]))
    for key in ("down_at", "clock", "held_at", "kind_since", "seen", "charged", "snoozed_until"):
        value = raw.get(key)
        record[key] = float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None
    for key in ("level", "before", "full_at"):
        record[key] = _number(raw.get(key))
    kind = raw.get("kind")
    record["kind"] = kind if kind in ("ok", "recharge", _SILENT) else "ok"
    days = raw.get("days")
    if isinstance(days, Mapping):
        for key, value in days.items():
            level = _number(value)
            try:
                day = int(key)
            except (TypeError, ValueError):
                continue
            if level is not None:
                record["days"][day] = level
    rise = raw.get("rise")
    if isinstance(rise, Mapping):
        at, base = rise.get("at"), _number(rise.get("base"))
        if isinstance(at, (int, float)) and not isinstance(at, bool) and base is not None:
            record["rise"] = {"at": float(at), "base": base}
    return record


class Tracker:
    """Every tracked device's record, and the rules over them.

    The glue calls ``set_devices`` (after each registry scan), ``begin``
    (once, at a start), ``observe`` (on a state change of any entity of a
    device), ``readings`` (the daily tick and the wake-up timer), ``tick``
    (daily), ``backfill`` (once), then ``refresh`` and ``view``; ``dirty``
    says the store needs a save, ``dump`` gives what to save and
    ``next_wake`` when to call ``refresh`` again.
    """

    def __init__(self, data: Mapping[str, Any] | None = None) -> None:
        self.devices: dict[str, dict[str, Any]] = {}
        self.backfilled = False
        self.meta: dict[str, dict[str, Any]] = {}
        self.dirty = False
        self._fresh: set[str] = set()  # not yet observed since begin()
        self._new: set[str] = set()  # new to the store, not yet observed
        self._drops: dict[str, list[tuple[float, str, int]]] = {}
        if isinstance(data, Mapping):
            self.backfilled = bool(data.get("backfilled"))
            devices = data.get("devices")
            if isinstance(devices, Mapping):
                for device_id, raw in devices.items():
                    if isinstance(device_id, str):
                        self.devices[device_id] = _load_record(raw)

    # The store ---------------------------------------------------------

    def dump(self, now: float) -> dict[str, Any]:
        """What the store keeps; a reporting device is stamped seen ``now``."""
        out: dict[str, Any] = {}
        for device_id, record in self.devices.items():
            saved = dict(record)
            if self._reporting(device_id):
                saved["seen"] = now
            saved["days"] = {str(day): level for day, level in sorted(record["days"].items())}
            saved["rise"] = dict(record["rise"]) if record["rise"] else None
            out[device_id] = saved
        return {"backfilled": self.backfilled, "devices": out}

    # Feeding -----------------------------------------------------------

    def set_devices(self, metas: Iterable[Mapping[str, Any]]) -> None:
        """The devices tracked now, as the glue found them.

        Each: ``{"id", "name", "area", "integration", "model", "model_id",
        "battery" (its battery entity), "entities"}`` (see ``describe``).
        A device new to the store is first seen at its first ``observe``.
        """
        self.meta = {}
        for meta in metas:
            device_id = meta.get("id")
            if not isinstance(device_id, str) or not device_id:
                continue
            self.meta[device_id] = dict(meta)
            if device_id not in self.devices:
                self.devices[device_id] = _new_record()
                self._fresh.add(device_id)
                self._new.add(device_id)
                self.dirty = True

    def begin(self, now: float) -> None:
        """Home Assistant (or the integration) has just started.

        Every device's first ``observe`` after this decides: reporting is
        reporting; down is a restart unless the store already had it down,
        in which case its ``since`` and 24 h clock carry on. A start is a
        restart now, so a device the store had waiting on its peers waits
        24 h from now (nothing is known of the time Home Assistant was off).
        """
        self._fresh = set(self.devices)
        self._drops.clear()
        for record in self.devices.values():
            if record["pending"]:
                record["pending"] = False
                record["held"] = True
            if record["held"]:
                record["held_at"] = now
                self.dirty = True

    def observe(self, device_id: str, now: float, up: bool, level: Any = None) -> None:
        """What a device shows at ``now``: ``up`` when any entity is not
        unavailable, and its battery ``level`` (anything non-numeric is no
        reading)."""
        record = self.devices.get(device_id)
        meta = self.meta.get(device_id)
        if record is None or meta is None:
            return
        fresh = device_id in self._fresh
        new = device_id in self._new
        self._fresh.discard(device_id)
        self._new.discard(device_id)
        integration = meta.get("integration") or ""
        if up:
            if record["down"]:
                self._recover(record)
            reading = _number(level)
            if reading is not None:
                self._reading(device_id, record, now, reading)
            for other_id in self._members(integration):
                other = self.devices[other_id]
                if other_id != device_id and other["held"] and not other["pending"] and other["down"]:
                    other.update(held=False, held_at=None, clock=now)
                    self.dirty = True
            return
        if record["down"]:
            return  # still down: its since and clock carry on
        record.update(down=True, before=record["level"])
        if fresh:
            # Down at a start (or when first seen): a restart, by definition.
            # Never seen reporting (the install): silent since now, unless
            # the back-fill finds its last statistic.
            undated = record["seen"] is None
            record.update(
                down_at=now if undated else record["seen"],
                undated=undated,
                quiet=new,
                clock=None,
                pending=False,
                held=True,
                held_at=now,
            )
            if self._peer_reporting(integration, device_id):
                record.update(held=False, held_at=None, clock=now)
        else:
            live_before = 1 + sum(
                1 for other in self._members(integration) if other != device_id and self._reporting(other)
            )
            record.update(down_at=now, clock=None, pending=True, held=False)
            self._drops.setdefault(integration, []).append((now, device_id, live_before))
        self.dirty = True

    def readings(self, now: float, levels: Mapping[str, Any]) -> None:
        """A reading of each reporting device's current battery level."""
        for device_id, level in levels.items():
            record = self.devices.get(device_id)
            reading = _number(level)
            if record is not None and reading is not None and self._reporting(device_id):
                self._reading(device_id, record, now, reading)

    def tick(self, now: float, levels: Mapping[str, Any]) -> None:
        """The daily tick: the day's sample of each reporting device, and
        samples older than ``KEEP_DAYS`` dropped."""
        self.readings(now, levels)
        oldest = day_of(now) - KEEP_DAYS
        for device_id in list(self.devices):
            record = self.devices[device_id]
            old = [day for day in record["days"] if day < oldest]
            for day in old:
                del record["days"][day]
            if old:
                self.dirty = True
            if device_id not in self.meta and not record["days"]:
                del self.devices[device_id]  # untracked, and nothing left to show
                self.dirty = True

    def backfill(self, now: float, series: Mapping[str, Iterable[Any]]) -> None:
        """The recorder's daily means, once: ``{device: [(start, end, mean)]}``.

        Fills the daily samples (a day already sampled live is kept), finds
        the charges and the silences from 90% or more (a silence counts
        only when another device of the integration reported meanwhile),
        and gives a device down at this start, whose ``since`` is unknown,
        its last statistic as ``since``. Silent 24 h or more by then, it is
        silent at once, unless its integration's devices went quiet the
        same day (half or more of them, and at least two).
        """
        found: dict[str, tuple[dict[int, float], float]] = {}
        for device_id, rows in series.items():
            if device_id not in self.devices:
                continue
            samples: dict[int, float] = {}
            last_end: float | None = None
            for row in rows or []:
                try:
                    start, end, mean = row
                except (TypeError, ValueError):
                    continue
                level = _number(mean)
                if level is None or not isinstance(start, (int, float)):
                    continue
                if not isinstance(end, (int, float)):
                    end = start + DAY
                samples[day_of((start + end) / 2)] = level
                last_end = float(end) if last_end is None else max(last_end, float(end))
            if samples and last_end is not None:
                found[device_id] = (samples, min(last_end, now))

        def integration_of(device_id: str) -> str:
            return (self.meta.get(device_id) or {}).get("integration") or ""

        for device_id, (samples, last_end) in found.items():
            record = self.devices[device_id]
            integration = integration_of(device_id)
            for day, level in samples.items():
                if day not in record["days"]:
                    record["days"][day] = level
            ordered = sorted(samples.items())
            if not self._says_nothing(device_id):
                charges = find_charges(ordered)
                if charges:
                    at = float(charges[-1] * DAY)
                    if record["charged"] is None or at > record["charged"]:
                        record["charged"] = at
                        record["full_at"] = _median_after(record["days"], charges[-1])
            peer_days: set[int] = set()
            for other_id, (other_samples, _) in found.items():
                if other_id != device_id and integration_of(other_id) == integration:
                    peer_days.update(other_samples)
            for (day, level), (next_day, _) in zip(ordered, ordered[1:]):
                gap = range(day + 1, next_day)
                if level >= NO_PERCENT_FROM and any(d in peer_days for d in gap):
                    record["learned"] = True
            last_level = ordered[-1][1]
            if record["level"] is None:
                record["level"] = last_level
            if record["seen"] is None:
                record["seen"] = last_end
            if record["down"] and (record["down_at"] is None or record["undated"]):
                record.update(down_at=last_end, undated=False)
                if record["kind"] == _SILENT:
                    record["kind_since"] = last_end
                if record["before"] is None:
                    record["before"] = last_level
                quiet_together = [
                    other_id
                    for other_id, (_, other_end) in found.items()
                    if integration_of(other_id) == integration
                    and self.devices[other_id]["down"]
                    and day_of(other_end) == day_of(last_end)
                ]
                with_data = sum(1 for other_id in found if integration_of(other_id) == integration)
                together = (
                    len(quiet_together) >= RESTART_MIN_DEVICES
                    and len(quiet_together) >= RESTART_SHARE * with_data
                )
                if now - last_end >= SILENT_AFTER and not together:
                    record.update(held=False, held_at=None, pending=False, clock=last_end)
        self.backfilled = True
        self.dirty = True

    # Deciding ----------------------------------------------------------

    def refresh(self, now: float) -> None:
        """Apply the rules that depend on time: restarts judged, 24 h
        clocks run out, recharge soon, snoozes ended, "full at" settled."""
        self._trim_drops(now)
        for device_id, meta in self.meta.items():
            record = self.devices.get(device_id)
            if record is None:
                continue
            integration = meta.get("integration") or ""
            if record["pending"] and record["down_at"] is not None and now >= record["down_at"] + RESTART_WINDOW:
                self._judge(device_id, record, integration)
            if record["down"] and record["held"] and not record["pending"]:
                if self._peer_reporting(integration, device_id):
                    record.update(held=False, held_at=None, clock=now)
                    self.dirty = True
                elif record["held_at"] is None:
                    record["held_at"] = now  # a store from before held_at: 24 h from now
                    self.dirty = True
                elif now >= record["held_at"] + SILENT_AFTER:
                    # 24 h and no peer reported: the excuse ends. The clock is
                    # put back to the drop, so the drop's devices go silent
                    # now, together, each since its own drop.
                    record.update(held=False, clock=record["held_at"], held_at=None)
                    self.dirty = True
            if (
                record["down"]
                and record["clock"] is not None
                and now - record["clock"] >= SILENT_AFTER
                and record["kind"] != _SILENT
            ):
                record.update(kind=_SILENT, kind_since=record["down_at"])
                if record["level"] is not None and record["level"] >= NO_PERCENT_FROM:
                    record["learned"] = True
                self.dirty = True
            if self._reporting(device_id) and record["kind"] == "ok" and self._wants_recharge(device_id, record, now):
                record.update(kind="recharge", kind_since=now)
                self.dirty = True
            if record["snoozed_until"] is not None and record["snoozed_until"] <= now:
                record["snoozed_until"] = None
                self.dirty = True
            if record["charged"] is not None and record["full_at"] is None:
                rise_day = day_of(record["charged"])
                if day_of(now) > rise_day + FULL_AT_DAYS:
                    full_at = _median_after(record["days"], rise_day)
                    if full_at is not None:
                        record["full_at"] = float(full_at)
                        self.dirty = True

    def next_wake(self, now: float) -> float | None:
        """The next moment ``refresh`` can change the view, or None."""
        times: list[float] = []
        for device_id in self.meta:
            record = self.devices.get(device_id)
            if record is None:
                continue
            if record["pending"] and record["down_at"] is not None:
                times.append(record["down_at"] + RESTART_WINDOW + 1)
            if record["down"] and record["held"] and record["held_at"] is not None:
                times.append(record["held_at"] + SILENT_AFTER)
            if record["down"] and record["clock"] is not None and record["kind"] != _SILENT:
                times.append(record["clock"] + SILENT_AFTER)
            if record["kind"] == _SILENT and record["kind_since"] is not None:
                times.append(record["kind_since"] + NEWS_FOR)
            if record["rise"] is not None:
                times.append(record["rise"]["at"] + CHARGE_HOLD)
            if record["snoozed_until"] is not None:
                times.append(record["snoozed_until"])
        future = [t for t in times if t > now]
        return min(future) if future else None

    def view(self, now: float) -> tuple[int, dict[str, Any]]:
        """The sensor's state (open alerts) and attributes, as the contract."""
        items = [self._item(device_id, now) for device_id in self.meta if device_id in self.devices]
        items.sort(key=lambda item: (_KIND_ORDER[item["kind"]], item["name"].lower(), item["device"]))
        alerts = sum(
            1
            for item in items
            if item["kind"] in ("dead", "offline") and item["snoozed_until"] is None and not item["dismissed"]
        )
        return alerts, {"v": CONTRACT_VERSION, "as_of": int(now), "items": items}

    # Inside ------------------------------------------------------------

    def _members(self, integration: str) -> list[str]:
        return [d for d, m in self.meta.items() if (m.get("integration") or "") == integration and d in self.devices]

    def _reporting(self, device_id: str) -> bool:
        record = self.devices.get(device_id)
        return (
            record is not None
            and device_id in self.meta
            and device_id not in self._fresh
            and not record["down"]
        )

    def _peer_reporting(self, integration: str, device_id: str) -> bool:
        return any(other != device_id and self._reporting(other) for other in self._members(integration))

    def _says_nothing(self, device_id: str) -> bool:
        meta = self.meta.get(device_id) or {}
        record = self.devices.get(device_id) or {}
        return model_says_nothing(meta) or bool(record.get("learned"))

    def _recover(self, record: dict[str, Any]) -> None:
        was_silent = record["kind"] == _SILENT
        record.update(
            down=False, down_at=None, clock=None, pending=False, held=False, held_at=None, quiet=False, undated=False
        )
        if was_silent:
            record.update(kind="ok", kind_since=None, dismissed=False)
        self.dirty = True

    def _judge(self, device_id: str, record: dict[str, Any], integration: str) -> None:
        t = record["down_at"]
        near = [drop for drop in self._drops.get(integration, []) if abs(drop[0] - t) <= RESTART_WINDOW]
        dropped = {drop[1] for drop in near} | {device_id}
        earlier = [drop[2] for drop in near if drop[0] <= t]
        reporting_before = max(earlier) if earlier else len(dropped)
        restart = len(dropped) >= RESTART_MIN_DEVICES and len(dropped) >= RESTART_SHARE * reporting_before
        record["pending"] = False
        if restart:
            # Held from the drop's first moment, so the drop's devices end
            # their excuse together.
            record.update(held=True, held_at=min([t] + [drop[0] for drop in near]))
        else:
            record["clock"] = t
        self.dirty = True

    def _trim_drops(self, now: float) -> None:
        keep_after = now - 5 * RESTART_WINDOW
        for integration in list(self._drops):
            kept = [drop for drop in self._drops[integration] if drop[0] >= keep_after]
            if kept:
                self._drops[integration] = kept
            else:
                del self._drops[integration]

    def _reading(self, device_id: str, record: dict[str, Any], now: float, level: float) -> None:
        today = day_of(now)
        if not self._says_nothing(device_id):
            confirmed = False
            rise = record["rise"]
            if rise is not None and now - rise["at"] >= CHARGE_HOLD:
                if level >= rise["base"] + CHARGE_RISE:
                    record.update(charged=rise["at"], full_at=None)
                    if record["kind"] == "recharge":
                        record.update(kind="ok", kind_since=None)
                    confirmed = True
                record["rise"] = None
                self.dirty = True
            if not confirmed and record["rise"] is None:
                base = self._baseline(record, today)
                if base is not None and level >= base + CHARGE_RISE:
                    record["rise"] = {"at": now, "base": base}
                    self.dirty = True
        if record["before"] is not None and level != record["before"]:
            record["before"] = None
            self.dirty = True
        if record["level"] != level:
            record["level"] = level
            self.dirty = True
        if record["days"].get(today) != level:
            record["days"][today] = level
            self.dirty = True

    def _baseline(self, record: dict[str, Any], today: int) -> float | None:
        """The lowest daily sample of the last 14 days after the last charge,
        and the level before the last drop; None when there is neither."""
        after = day_of(record["charged"]) if record["charged"] is not None else None
        values = [
            level
            for day, level in record["days"].items()
            if today - CHARGE_LOOKBACK_DAYS <= day <= today and (after is None or day > after)
        ]
        if record["before"] is not None:
            values.append(record["before"])
        return min(values) if values else None

    def _wants_recharge(self, device_id: str, record: dict[str, Any], now: float) -> bool:
        level = record["level"]
        if level is None or self._says_nothing(device_id):
            return False
        if level <= RECHARGE_AT:
            return True
        today = day_of(now)
        after = day_of(record["charged"]) if record["charged"] is not None else None
        samples = [
            (day, value)
            for day, value in record["days"].items()
            if today - SLOPE_DAYS < day <= today and (after is None or day > after)
        ]
        slope = slope_per_day(samples)
        return slope is not None and level + slope * SLOPE_HORIZON_DAYS < SLOPE_FLOOR

    def _item(self, device_id: str, now: float) -> dict[str, Any]:
        record = self.devices[device_id]
        meta = self.meta[device_id]
        shape, entity = describe(meta)
        says_nothing = self._says_nothing(device_id)
        level = None if record["level"] is None else _half_up(record["level"])
        if record["kind"] == _SILENT:
            dead = not says_nothing and level is not None and level <= DEAD_AT
            kind = "dead" if dead else "offline"
        else:
            kind = record["kind"]
        since = _epoch(record["kind_since"]) if kind != "ok" else None
        snoozed = record["snoozed_until"]
        snoozed_until = _epoch(snoozed) if snoozed is not None and snoozed > now else None
        dismissed = bool(record["dismissed"])
        news = (
            kind in ("dead", "offline")
            and since is not None
            and now - since < NEWS_FOR
            and snoozed_until is None
            and not dismissed
            and not record["quiet"]
        )
        last_charged = None if says_nothing else _epoch(record["charged"])
        full_at: int | None = None
        if last_charged is not None:
            if record["full_at"] is not None:
                full_at = _half_up(record["full_at"])
            else:
                full_at = _median_after(record["days"], day_of(last_charged))
        return {
            "device": device_id,
            "name": str(meta.get("name") or ""),
            "area": str(meta.get("area") or ""),
            "shape": shape,
            "entity": entity,
            "kind": kind,
            "since": since,
            "level": level,
            "news": news,
            "snoozed_until": snoozed_until,
            "dismissed": dismissed,
            "last_charged": last_charged,
            "full_at": full_at,
            "no_percent": says_nothing,
            "weeks": weeks_of(record["days"], now),
        }
