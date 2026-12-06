"""Applies the active mode to the SMA Sunny Island via the HA modbus integration.

The inverter takes a battery power window (int32, W, positive = discharge):
  44039 upper limit, 44041 lower limit.
The setpoint has to be rewritten regularly, otherwise the inverter falls back
to its own behaviour. Writing the upper limit first keeps lower <= upper for
every switch between the three modes.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta

import voluptuous as vol

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import (
    CONF_CHARGE_POWER,
    CONF_CHARGE_POWER_ENTITY,
    CONF_SOC_ENTITY,
    FULL_SOC,
    CONF_MODBUS_HUB,
    CONF_MODBUS_SLAVE,
    OVERRIDE_AUTO,
    POWER_FREE,
    REFRESH_INTERVAL,
    REG_LOWER,
    REG_UPPER,
    WRITE_GAP,
)
from .charge_log import ChargeLog
from .coordinator import SmartChargeCoordinator
from .planner import Mode

_LOGGER = logging.getLogger(__name__)


def int32_words(value: int) -> list[int]:
    """Signed 32-bit value as two 16-bit registers, high word first."""
    raw = value & 0xFFFFFFFF
    return [raw >> 16, raw & 0xFFFF]


def power_window(mode: Mode, charge_power_w: int) -> tuple[int, int]:
    """(upper, lower) battery power limits in W for a mode."""
    if mode is Mode.CHARGE:
        return -charge_power_w, -charge_power_w
    if mode is Mode.HOLD:
        return 0, -POWER_FREE
    return POWER_FREE, -POWER_FREE


class Controller:
    """Decides the active mode and writes it to the inverter."""

    def __init__(
        self, hass: HomeAssistant, coordinator: SmartChargeCoordinator, charge_log: ChargeLog
    ) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self.charge_log = charge_log
        self._last_account: datetime | None = None
        self.enabled = False  # restored by the switch entity
        self.override = OVERRIDE_AUTO  # restored by the select entity
        self.active_mode = Mode.NORMAL
        self.source = "fallback"
        self.last_written: Mode | None = None
        self.last_write: datetime | None = None
        self.last_error: str | None = None
        self._lock = asyncio.Lock()
        self._unsub = None
        self._listeners: list = []
        self._entity_callbacks: list = []
        # "slave" was renamed to "device_address" in newer HA versions.
        self._address_key = "slave"

    @callback
    def async_start(self) -> None:
        self._unsub = async_track_time_interval(
            self.hass, self._tick, timedelta(seconds=REFRESH_INTERVAL)
        )
        self._listeners.append(self.coordinator.async_add_listener(self._on_plan))
        # The first plan may already exist: apply it now, not at the first tick.
        self.hass.async_create_task(self.async_apply())

    async def async_stop(self) -> None:
        if self._unsub:
            self._unsub()
        for unsub in self._listeners:
            unsub()
        self._account(dt_util.now())
        await self.charge_log.async_save()
        if self.enabled and self.last_written not in (None, Mode.NORMAL):
            await self._write(Mode.NORMAL)

    @callback
    def add_listener(self, update_callback: Callable[[], None]) -> Callable[[], None]:
        """Entities register here to be told about mode changes."""
        self._entity_callbacks.append(update_callback)

        @callback
        def remove() -> None:
            self._entity_callbacks.remove(update_callback)

        return remove

    @callback
    def _notify(self) -> None:
        for update_callback in list(self._entity_callbacks):
            update_callback()

    # ----------------------------------------------------------- decisions

    def planned_mode(self, now: datetime | None = None) -> Mode | None:
        data = self.coordinator.data
        if data is None or not self.coordinator.last_update_success:
            return None
        now = now or dt_util.now()
        for item in data.plan.slots:
            if item.slot.start <= now < item.slot.start + timedelta(minutes=15):
                return item.mode
        return None

    def _decide(self) -> tuple[Mode, str]:
        if self.override != OVERRIDE_AUTO:
            return Mode(self.override), "override"
        planned = self.planned_mode()
        if planned is None:
            return Mode.NORMAL, "fallback"
        return planned, "plan"

    # ---------------------------------------------------- charge accounting

    def _float_state(self, entity_id: str | None) -> float | None:
        state = self.hass.states.get(entity_id) if entity_id else None
        try:
            return float(state.state) if state else None
        except ValueError:
            return None

    def _charge_kw(self) -> float:
        """Battery charge power while forced charging."""
        opts = self.coordinator.options
        measured = self._float_state(opts.get(CONF_CHARGE_POWER_ENTITY))
        if measured is not None:
            return max(0.0, measured) / 1000  # sensor in W
        soc = self._float_state(opts.get(CONF_SOC_ENTITY))
        if soc is not None and soc >= FULL_SOC:
            return 0.0
        return float(opts[CONF_CHARGE_POWER])

    def _price_at(self, now: datetime) -> float:
        data = self.coordinator.data
        if data is not None:
            for item in data.plan.slots:
                if item.slot.start <= now < item.slot.start + timedelta(minutes=15):
                    return item.slot.price
        return 0.0

    @callback
    def _account(self, now: datetime) -> None:
        """Book the time since the last call if the inverter was forced to charge."""
        last, self._last_account = self._last_account, now
        if last is None or not self.enabled or self.last_written is not Mode.CHARGE:
            return
        # Cap gaps (e.g. HA was blocked) at two refresh intervals: after that
        # the inverter has dropped the setpoint anyway.
        minutes = min((now - last).total_seconds() / 60, 2 * REFRESH_INTERVAL / 60)
        if minutes <= 0:
            return
        kwh = self._charge_kw() * minutes / 60
        self.charge_log.add(now, kwh, kwh * self._price_at(now), minutes)

    @callback
    def _on_plan(self) -> None:
        self.hass.async_create_task(self.async_apply())

    async def _tick(self, _now: datetime) -> None:
        await self.async_apply()

    async def async_apply(self, force: bool = False) -> None:
        """Decide the mode and write it when needed."""
        async with self._lock:
            self._account(dt_util.now())
            mode, source = self._decide()
            changed = mode != self.active_mode
            self.active_mode, self.source = mode, source
            if self.enabled:
                # NORMAL is the inverter's own behaviour: write it once.
                # CHARGE and HOLD must be refreshed.
                if force or mode != self.last_written or mode is not Mode.NORMAL:
                    await self._write(mode)
            if changed:
                _LOGGER.info("smartCharge mode %s (%s)", mode.value, source)
            self._notify()

    async def async_set_enabled(self, enabled: bool) -> None:
        self._account(dt_util.now())
        was = self.enabled
        self.enabled = enabled
        if enabled:
            await self.async_apply(force=True)
        elif was and self.last_written not in (None, Mode.NORMAL):
            # Hand control back to the inverter.
            async with self._lock:
                await self._write(Mode.NORMAL)
            self._notify()

    async def async_set_override(self, override: str) -> None:
        self.override = override
        await self.async_apply()

    # ------------------------------------------------------------- modbus

    async def _write_register(self, address: int, value: int) -> None:
        opts = self.coordinator.options
        data = {
            "hub": opts[CONF_MODBUS_HUB],
            self._address_key: int(opts[CONF_MODBUS_SLAVE]),
            "address": address,
            "value": int32_words(value),
        }
        try:
            await self.hass.services.async_call(
                "modbus", "write_register", data, blocking=True
            )
        except vol.Invalid:
            if self._address_key != "slave":
                raise
            self._address_key = "device_address"
            data["device_address"] = data.pop("slave")
            await self.hass.services.async_call(
                "modbus", "write_register", data, blocking=True
            )

    async def _write(self, mode: Mode) -> None:
        charge_w = int(float(self.coordinator.options[CONF_CHARGE_POWER]) * 1000)
        upper, lower = power_window(mode, charge_w)
        try:
            await self._write_register(REG_UPPER, upper)
            await asyncio.sleep(WRITE_GAP)
            await self._write_register(REG_LOWER, lower)
        except Exception as err:  # noqa: BLE001 - keep the loop alive
            self.last_error = f"{type(err).__name__}: {err}"
            _LOGGER.error("Writing mode %s to the inverter failed: %s", mode.value, err)
            return
        self.last_written = mode
        self.last_write = dt_util.now()
        self.last_error = None
