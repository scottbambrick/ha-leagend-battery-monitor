"""Polls a Leagend BM2 / BM6 battery monitor.

Every few minutes: connect (through whichever connectable adapter or proxy
hears it best), take one reading, disconnect. A reading is also taken as
soon as the monitor is heard again after a gap, so a car coming home shows
up quickly. Values keep their last reading while the car is away.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta
import logging

from bleak_retry_connector import (
    BleakClientWithServiceCache,
    establish_connection,
)
from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    ADVERT_RETRY,
    BM6_REQUEST,
    KEYS,
    MODEL_BM6,
    NOTIFY_CHAR,
    POLL_MINUTES,
    PRIORITY_GRACE,
    PRIORITY_KEY,
    PRIORITY_MAX_WAIT,
    READ_TIMEOUT,
    WRITE_CHAR,
)
from .protocol import crypt, parse

_LOGGER = logging.getLogger(__name__)


class LeagendCoordinator(DataUpdateCoordinator[dict]):
    """One battery monitor."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        address: str,
        model: str,
        name: str,
    ) -> None:
        """Set up polling for the monitor at `address`."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=name,
            update_interval=timedelta(minutes=POLL_MINUTES),
        )
        self.address = address.upper()
        self.model = model
        self.last_seen: datetime | None = None  # last successful reading
        self.last_heard: datetime | None = None  # last advertisement
        self.last_error: str | None = None
        self._last_attempt: datetime | None = None
        self._lock = asyncio.Lock()
        self.data: dict = {}

    @callback
    def async_advertisement(self, service_info, change) -> None:
        """Heard it advertise: read now if the last reading is stale.

        At most one advertisement-triggered try per ADVERT_RETRY seconds, so a
        monitor at the edge of range (heard, but reads keep failing) isn't
        reconnected on every advertisement.
        """
        now = dt_util.utcnow()
        self.last_heard = now
        stale = self.last_seen is None or (
            now - self.last_seen > timedelta(minutes=POLL_MINUTES)
        )
        recent_try = self._last_attempt is not None and (
            (now - self._last_attempt).total_seconds() < ADVERT_RETRY
        )
        if stale and not recent_try and not self._lock.locked():
            self.config_entry.async_create_background_task(
                self.hass,
                self.async_request_refresh(),
                f"leagend_ble {self.name} advertisement",
            )

    async def _wait_for_priority(self) -> None:
        """Let OBD dongles (elm327_ble) use the proxies first.

        A car arriving wakes its battery monitor and its OBD dongle together;
        the dongle only gets a short window, so it connects first. Gives up
        waiting after PRIORITY_MAX_WAIT seconds. Starts with a short grace
        period: the dongle's first advertisement can arrive a moment after
        the monitor's, and it must get the chance to claim the radio.
        """
        await asyncio.sleep(PRIORITY_GRACE)
        for _ in range(PRIORITY_MAX_WAIT):
            if not self.hass.data.get(PRIORITY_KEY):
                return
            await asyncio.sleep(1)

    async def _async_update_data(self) -> dict:
        """Take one reading; keep the previous one if it fails."""
        async with self._lock:
            await self._wait_for_priority()
            self._last_attempt = dt_util.utcnow()
            try:
                reading = await self._read()
            except Exception as err:  # noqa: BLE001
                # Out of range, busy proxy, timeout...: not an error
                self.last_error = f"{type(err).__name__}: {err}"
                _LOGGER.debug("%s: no reading (%s)", self.name, self.last_error)
                return self.data or {}
            self.last_error = None
            self.last_seen = dt_util.utcnow()
            return reading

    async def _read(self) -> dict:
        """Connect, ask for (BM6) or wait for (BM2) a reading, hang up."""
        device = bluetooth.async_ble_device_from_address(
            self.hass, self.address, connectable=True
        )
        if device is None:
            raise ConnectionError(
                "not heard by any connectable Bluetooth adapter or proxy"
            )
        got: asyncio.Future = self.hass.loop.create_future()

        def on_notify(_sender, data: bytearray) -> None:
            if got.done():
                return
            reading = parse(self.model, bytes(data))
            if reading:
                got.set_result(reading)

        client = await establish_connection(
            BleakClientWithServiceCache, device, self.name, max_attempts=2
        )
        try:
            await client.start_notify(NOTIFY_CHAR, on_notify)
            if self.model == MODEL_BM6:
                # Let the subscription settle, then ask for a reading
                await asyncio.sleep(1)
                payload = crypt(KEYS[MODEL_BM6], BM6_REQUEST, encrypt=True)
                try:
                    await client.write_gatt_char(WRITE_CHAR, payload, response=True)
                except Exception:  # noqa: BLE001
                    # Some firmware only takes write-without-response
                    await client.write_gatt_char(WRITE_CHAR, payload, response=False)
            return await asyncio.wait_for(got, READ_TIMEOUT)
        finally:
            # A failed hang-up must not throw away a good reading
            with contextlib.suppress(Exception):
                await client.disconnect()
