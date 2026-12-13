"""Feeds ``maintenance.Tracker`` from Home Assistant and keeps its store.

Every rule lives in ``maintenance.py`` (pure, tested without Home
Assistant); this file only finds the tracked devices, tells the tracker
what Home Assistant shows, and saves and publishes what it returns.

- Tracked: each device with an enabled battery sensor (device class
  ``battery``) whose entity comes from one of
  ``maintenance.TRACKED_DOMAINS`` (``zha``, and ``mqtt`` for Zigbee2MQTT),
  read from the entity and device registries. The area registry gives the
  item its area's name, nothing more.
- Listens to the state changes of those devices' entities. No polling: one
  daily tick (the day's sample), and one timer for the next moment the
  view can change (a restart's 60 s, a 24 h silence, the end of a piece of
  news, a rise's 24 h).
- Store: ``.storage/gramtrack.maintenance``, saved with a delay. One
  ``Store`` per Home Assistant, kept across reloads of the entry, so a
  reload reads what is still waiting to be written.
- Back-fill: once, after Home Assistant has started, a year of daily means
  of each battery sensor from the recorder's long-term statistics. That is
  the recorder's inner Python API, not a promise, so it sits in try/except;
  when it fails the feature works with samples from that day on, and the
  back-fill is tried again at the next start.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
import logging
import math
from typing import Any

from homeassistant.const import EVENT_HOMEASSISTANT_STOP, STATE_UNAVAILABLE
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.event import (
    async_track_point_in_utc_time,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import maintenance as mt

_LOGGER = logging.getLogger(__name__)

STORE_KEY = "gramtrack.maintenance"
STORE_VERSION = 1
SAVE_DELAY = 60  # seconds
TICK = timedelta(days=1)
REGISTRY_COOLDOWN = 10  # seconds
_STORE_DATA = "gramtrack_maintenance_store"
# The recorder converts each statistic to the unit of the entity's current
# state; a battery state without a unit (some restored or unavailable ones)
# would turn 23% into 0.23. Asking for percent in the "unitless" class
# (Home Assistant's UnitlessRatioConverter, which holds %) keeps percent.
_PERCENT = {"unitless": "%"}


def _now() -> float:
    return dt_util.utcnow().timestamp()


def _store(hass: HomeAssistant) -> Store:
    store = hass.data.get(_STORE_DATA)
    if store is None:
        store = hass.data[_STORE_DATA] = Store(hass, STORE_VERSION, STORE_KEY)
    return store


def _epoch(value: Any) -> float | None:
    """A statistics row's start or end: a float in current cores, a datetime before."""
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


class MaintenanceCoordinator:
    """Holds the tracker and tells the sensor when its view changes."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.tracker = mt.Tracker()
        self._store = _store(hass)
        self._listeners: list[CALLBACK_TYPE] = []
        self._unsubs: list[CALLBACK_TYPE] = []
        self._state_unsub: CALLBACK_TYPE | None = None
        self._wake_unsub: CALLBACK_TYPE | None = None
        self._wake_at: float | None = None
        self._device_of: dict[str, str] = {}  # entity_id -> device id
        self._stopped = False
        self._started = False  # the store is only written by a coordinator that started
        self.view: tuple[int, dict[str, Any]] = (
            0,
            {"v": mt.CONTRACT_VERSION, "as_of": int(_now()), "items": []},
        )
        self._registry_refresh = Debouncer(
            hass,
            _LOGGER,
            cooldown=REGISTRY_COOLDOWN,
            immediate=False,
            function=self._async_rescan,
        )

    async def async_start(self) -> None:
        """Load the store, find the devices, read their states, then listen."""
        try:
            data = await self._store.async_load()
        except Exception:  # noqa: BLE001 - a bad store costs the history, not the feature
            _LOGGER.warning("Couldn't read the GramTrack maintenance store; starting afresh", exc_info=True)
            data = None
        self.tracker = mt.Tracker(data if isinstance(data, Mapping) else None)
        now = _now()
        self.tracker.set_devices(self._scan())
        self.tracker.begin(now)
        for device_id in self.tracker.meta:
            self._observe(device_id, now)
        self._subscribe_states()
        self._unsubs.append(async_track_time_interval(self.hass, self._async_on_tick, TICK))
        for event_type in (er.EVENT_ENTITY_REGISTRY_UPDATED, dr.EVENT_DEVICE_REGISTRY_UPDATED):
            self._unsubs.append(self.hass.bus.async_listen(event_type, self._on_registry_updated))
        self._unsubs.append(self.hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, self._on_stop))
        self._unsubs.append(async_at_started(self.hass, self._async_at_started))
        self._started = True
        self._update(now)

    @callback
    def async_stop(self) -> None:
        """Drop every listener and timer; what is unsaved is saved soon."""
        self._stopped = True
        while self._unsubs:
            self._unsubs.pop()()
        if self._state_unsub is not None:
            self._state_unsub()
            self._state_unsub = None
        self._cancel_wake()
        self._registry_refresh.async_cancel()
        self._listeners.clear()
        if self._started:
            self._store.async_delay_save(self._dump, SAVE_DELAY)

    @callback
    def async_add_listener(self, update_callback: CALLBACK_TYPE) -> CALLBACK_TYPE:
        """Call ``update_callback`` after each change of the view; returns the remover."""
        self._listeners.append(update_callback)

        @callback
        def remove() -> None:
            if update_callback in self._listeners:
                self._listeners.remove(update_callback)

        return remove

    # Registries ---------------------------------------------------------

    @callback
    def _scan(self) -> list[dict[str, Any]]:
        """The tracked devices, as ``maintenance.Tracker.set_devices`` takes them."""
        entities = er.async_get(self.hass)
        devices = dr.async_get(self.hass)
        areas = ar.async_get(self.hass)
        battery: dict[str, er.RegistryEntry] = {}
        for entry in entities.entities.values():
            if (
                entry.domain == "sensor"
                and entry.platform in mt.TRACKED_DOMAINS
                and entry.device_id
                and entry.disabled_by is None
                and (entry.device_class or entry.original_device_class) == "battery"
            ):
                battery.setdefault(entry.device_id, entry)
        metas: list[dict[str, Any]] = []
        for device_id, battery_entry in battery.items():
            device = devices.async_get(device_id)
            if device is None or device.disabled_by is not None:
                continue
            area = areas.async_get_area(device.area_id) if device.area_id else None
            metas.append(
                {
                    "id": device_id,
                    "name": device.name_by_user or device.name or "",
                    "area": area.name if area is not None else "",
                    "integration": battery_entry.platform,
                    "model": device.model or "",
                    "model_id": getattr(device, "model_id", None) or "",
                    "battery": battery_entry.entity_id,
                    "entities": [
                        {
                            "entity": entry.entity_id,
                            "device_class": entry.device_class or entry.original_device_class,
                            # EntityCategory is a str enum; its value is "config"/"diagnostic".
                            "category": getattr(entry.entity_category, "value", entry.entity_category),
                        }
                        for entry in er.async_entries_for_device(entities, device_id)
                    ],
                }
            )
        return metas

    @callback
    def _on_registry_updated(self, _event: Event) -> None:
        self.hass.async_create_task(self._registry_refresh.async_call())

    async def _async_rescan(self) -> None:
        if self._stopped:
            return
        known = set(self.tracker.meta)
        self.tracker.set_devices(self._scan())
        now = _now()
        for device_id in self.tracker.meta:
            if device_id not in known:
                self._observe(device_id, now)
        self._subscribe_states()
        self._update(now)

    # States -------------------------------------------------------------

    @callback
    def _subscribe_states(self) -> None:
        device_of = {
            row["entity"]: device_id
            for device_id, meta in self.tracker.meta.items()
            for row in meta["entities"]
        }
        if device_of == self._device_of and self._state_unsub is not None:
            return
        if self._state_unsub is not None:
            self._state_unsub()
            self._state_unsub = None
        self._device_of = device_of
        if device_of:
            self._state_unsub = async_track_state_change_event(
                self.hass, list(device_of), self._on_state_changed
            )

    @callback
    def _on_state_changed(self, event: Event) -> None:
        device_id = self._device_of.get(event.data["entity_id"])
        if device_id is None or self._stopped:
            return
        now = _now()
        self._observe(device_id, now)
        self._update(now)

    @callback
    def _observe(self, device_id: str, now: float) -> None:
        meta = self.tracker.meta.get(device_id)
        if meta is None:
            return
        up = False
        for row in meta["entities"]:
            state = self.hass.states.get(row["entity"])
            if state is not None and state.state != STATE_UNAVAILABLE:
                up = True
                break
        self.tracker.observe(device_id, now, up, self._level(meta))

    @callback
    def _level(self, meta: Mapping[str, Any]) -> float | None:
        state = self.hass.states.get(meta["battery"])
        if state is None:
            return None
        try:
            level = float(state.state)
        except (TypeError, ValueError):
            return None
        return level if math.isfinite(level) else None

    @callback
    def _levels(self) -> dict[str, float | None]:
        return {device_id: self._level(meta) for device_id, meta in self.tracker.meta.items()}

    # Time ---------------------------------------------------------------

    async def _async_on_tick(self, _when: datetime) -> None:
        if self._stopped:
            return
        now = _now()
        self.tracker.tick(now, self._levels())
        self._update(now)

    @callback
    def _on_wake(self, _when: datetime) -> None:
        self._wake_unsub = None
        self._wake_at = None
        if self._stopped:
            return
        now = _now()
        self.tracker.readings(now, self._levels())
        self._update(now)

    @callback
    def _cancel_wake(self) -> None:
        if self._wake_unsub is not None:
            self._wake_unsub()
        self._wake_unsub = None
        self._wake_at = None

    @callback
    def _schedule_wake(self, at: float | None) -> None:
        if at == self._wake_at:
            return
        self._cancel_wake()
        if at is None or self._stopped:
            return
        self._wake_at = at
        self._wake_unsub = async_track_point_in_utc_time(
            self.hass, self._on_wake, dt_util.utc_from_timestamp(at)
        )

    @callback
    def _on_stop(self, _event: Event) -> None:
        if not self._started:
            return
        # Written at Home Assistant's final write, with every reporting
        # device stamped seen now: the next start's "since" for any that
        # does not come back.
        self._store.async_delay_save(self._dump, 0)

    # Publishing ---------------------------------------------------------

    def _dump(self) -> dict[str, Any]:
        return self.tracker.dump(_now())

    @callback
    def _update(self, now: float) -> None:
        self.tracker.refresh(now)
        if self.tracker.dirty and self._started:
            self.tracker.dirty = False
            self._store.async_delay_save(self._dump, SAVE_DELAY)
        view = self.tracker.view(now)
        if view[0] != self.view[0] or view[1]["items"] != self.view[1]["items"]:
            self.view = view
            for update_callback in list(self._listeners):
                update_callback()
        self._schedule_wake(self.tracker.next_wake(now))

    # Back-fill ----------------------------------------------------------

    async def _async_at_started(self, _hass: HomeAssistant) -> None:
        if self._stopped or self.tracker.backfilled:
            return
        series = await self._async_read_statistics()
        if series is None or self._stopped:
            return
        now = _now()
        self.tracker.backfill(now, series)
        self._update(now)

    async def _async_read_statistics(self) -> dict[str, list[tuple[Any, Any, Any]]] | None:
        """A year of daily battery means per tracked device, or None on failure."""
        statistic_ids = {meta["battery"]: device_id for device_id, meta in self.tracker.meta.items()}
        if not statistic_ids:
            return None
        if "recorder" not in self.hass.config.components:
            _LOGGER.debug("No recorder: the maintenance curves start today")
            return None
        try:
            # pylint: disable-next=import-outside-toplevel
            from homeassistant.components.recorder import get_instance

            # pylint: disable-next=import-outside-toplevel
            from homeassistant.components.recorder.statistics import (
                statistics_during_period,
            )

            start = dt_util.utcnow() - timedelta(days=mt.BACKFILL_DAYS)
            # Written against Home Assistant 2026.12.2, where it is
            #   statistics_during_period(hass, start_time: datetime,
            #       end_time: datetime | None, statistic_ids: set[str] | None,
            #       period: Literal["5minute", "day", "hour", "week", "month", "year"],
            #       units: dict[str, str] | None,
            #       types: set[Literal["change", "last_reset", "max", "mean",
            #                          "min", "state", "sum"]],
            #   ) -> dict[str, list[StatisticsRow]]
            # (the same in 2026.10.4, which the glue tests run), each row a
            # dict with float epoch "start" and "end", and "mean". "day"
            # rows follow Home Assistant's time zone; the tracker files each
            # under the UTC day of its middle. It reads the database, so it
            # runs in the recorder's own executor.
            rows = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period,
                self.hass,
                start,
                None,
                set(statistic_ids),
                "day",
                _PERCENT,
                {"mean"},
            )
        except Exception:  # noqa: BLE001 - the back-fill is a bonus; the feature runs without it
            _LOGGER.warning(
                "Couldn't read the battery statistics for the GramTrack maintenance curves; "
                "they start today, and the back-fill is tried again at the next start",
                exc_info=True,
            )
            return None
        series: dict[str, list[tuple[Any, Any, Any]]] = {}
        for statistic_id, stats in (rows or {}).items():
            device_id = statistic_ids.get(statistic_id)
            if device_id is None or not isinstance(stats, list):
                continue
            series[device_id] = [
                (_epoch(row.get("start")), _epoch(row.get("end")), row.get("mean"))
                for row in stats
                if isinstance(row, Mapping)
            ]
        return series
