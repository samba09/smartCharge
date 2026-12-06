"""Applies the active mode to the SMA Sunny Island via the HA modbus integration.

The inverter takes a battery power window (S32 FIX2, percent of the nominal
power, positive = discharge): 44039 upper limit, 44041 lower limit. Writing
the upper limit first keeps lower <= upper for every switch between modes.

The SMA manual (SI-Modbus-BA-en-12, chapter 6) describes this window as the
interface for cyclic control, so the active mode is rewritten every
CHECK_INTERVAL; the inverter applies its fallback (41193) after the timeout
41195. modbus.write_register does not raise on bus errors, so a write is
confirmed by reading 44039 back (optional sensor, problem setpoint_lost) or by
the battery following the mode.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, STATE_ON
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.service import async_get_all_descriptions
from homeassistant.util import dt as dt_util

from .const import (
    CONF_CAPACITY,
    CONF_CHARGE_POWER,
    CONF_CHARGE_POWER_ENTITY,
    CONF_CONFLICT_SCRIPTS,
    CONF_DISCHARGE_POWER_ENTITY,
    CONF_EFFICIENCY,
    CONF_FEED_IN_PRICE,
    CONF_GRID_EXPORT_POWER,
    CONF_GRID_IMPORT_POWER,
    CONF_MAX_POWER,
    CONF_MIN_SOC,
    CONF_MODBUS_HUB,
    CONF_MODBUS_SLAVE,
    CHECK_INTERVAL,
    SMA_NAN,
    REFRESH_SLACK,
    CONF_SETPOINT_ENTITY,
    CONF_SOC_ENTITY,
    CONF_WEAR_COST,
    FOLLOW_FULL_SOC,
    FOLLOW_GRACE,
    FOLLOW_MISMATCH,
    FULL_SOC,
    AUTO_MODES,
    OVERRIDE_AUTO,
    OVERRIDE_AUTO_HOLD,
    POWER_FREE,
    REG_LOWER,
    REG_UPPER,
    SET_MAX_CHARGE_SOC,
    SET_OVERRIDE_MINUTES,
    WRITE_FAIL_PROBLEM,
    BACKOFF_MAX,
    CHARGE_LIMIT_HYSTERESIS,
    PLAN_MAX_AGE,
    WRITE_GAP,
)
from .coordinator import SmartChargeCoordinator
from .health import Health
from .ledger import Ledger, Readings
from .planner import Mode

_LOGGER = logging.getLogger(__name__)


def int32_words(value: int) -> list[int]:
    """Signed 32-bit value as two 16-bit registers, high word first."""
    raw = value & 0xFFFFFFFF
    return [raw >> 16, raw & 0xFFFF]


def power_window(mode: Mode, charge_kw: float, nominal_kw: float) -> tuple[int, int]:
    """(upper, lower) register values for a mode.

    44039/44041 are S32 FIX2 in percent of the nominal power: 10000 = 100.00 %.
    Negative is charging. 2 kW at 3.3 kW nominal is -6061 (-60.61 %).
    """
    if mode is Mode.CHARGE:
        value = -min(POWER_FREE, round(charge_kw / nominal_kw * POWER_FREE))
        return value, value
    if mode is Mode.HOLD:
        return 0, -POWER_FREE
    return POWER_FREE, -POWER_FREE


class Controller:
    """Decides the active mode, writes it to the inverter and checks the result."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: SmartChargeCoordinator,
        ledger: Ledger,
        health: Health,
        settings: dict[str, float],
    ) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self.ledger = ledger
        self.health = health
        self.settings = settings
        self.enabled = False  # restored by the switch entity
        self.override = OVERRIDE_AUTO  # restored by the select entity
        self.base = OVERRIDE_AUTO  # auto or auto_hold, what an override returns to
        self.override_until: datetime | None = None
        self.active_mode = Mode.NORMAL
        self.source = "fallback"
        self.applied = False  # active_mode is what the inverter got
        self.last_written: Mode | None = None
        self.last_write: datetime | None = None
        self.last_error: str | None = None
        self.write_failures = 0
        self._writes: list[datetime] = []  # write attempts of the last 24 h (diagnostics)
        self._retry_at: datetime | None = None  # backoff after a failed write
        self._handback_pending = False  # NORMAL still to be written after control off
        self._paused = False  # a conflicting script runs
        self._charge_limited = False  # SoC reached the grid charging limit
        self._mode_since: datetime | None = None  # when last_written changed
        self._mismatch_since: datetime | None = None
        self._last_account: datetime | None = None
        self._lock = asyncio.Lock()
        self._stopped = False
        self._entry = None
        self._unsub = None
        self._listeners: list = []
        self._entity_callbacks: list[Callable[[], None]] = []
        self._address_key: str | None = None  # "slave" or "unit", see _device_key

    @property
    def options(self) -> dict:
        return self.coordinator.options

    @callback
    def async_start(self, entry) -> None:
        self._entry = entry
        self._unsub = async_track_time_interval(
            self.hass, self._tick, timedelta(seconds=CHECK_INTERVAL)
        )
        self._listeners.append(self.coordinator.async_add_listener(self._on_plan))
        # The first plan may already exist: apply it now, not at the first tick.
        self._entry.async_create_background_task(self.hass, self.async_apply(), "smartcharge_apply")

    async def async_stop(self) -> None:
        self._stopped = True
        if self._unsub:
            self._unsub()
        for unsub in self._listeners:
            unsub()
        async with self._lock:  # let a running apply finish first
            self._account(dt_util.now())
            if self.enabled and self.last_written not in (None, Mode.NORMAL):
                await self._write(Mode.NORMAL)
        await self.ledger.async_save()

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

    # -------------------------------------------------------------- readings

    def _float(self, entity_id: str | None) -> float | None:
        state = self.hass.states.get(entity_id) if entity_id else None
        try:
            return float(state.state) if state else None
        except ValueError:
            return None

    def _kw(self, entity_id: str | None) -> float | None:
        """Power sensor in kW (W, kW and MW accepted)."""
        value = self._float(entity_id)
        if value is None:
            return None
        state = self.hass.states.get(entity_id)
        unit = (state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) or "W").lower()
        return value * {"w": 0.001, "kw": 1.0, "mw": 1000.0}.get(unit, 0.001)

    def readings(self, now: datetime) -> Readings:
        data = self.coordinator.data
        return Readings(
            grid_import_kw=self._kw(self.options.get(CONF_GRID_IMPORT_POWER)),
            grid_export_kw=self._kw(self.options.get(CONF_GRID_EXPORT_POWER)),
            charge_kw=self._kw(self.options.get(CONF_CHARGE_POWER_ENTITY)),
            discharge_kw=self._kw(self.options.get(CONF_DISCHARGE_POWER_ENTITY)),
            soc=self._float(self.options.get(CONF_SOC_ENTITY)),
            reserve=data.min_soc if data else float(self.options[CONF_MIN_SOC]),
            price=self._price_at(now),
        )

    def _price_at(self, now: datetime) -> float:
        data = self.coordinator.data
        if data is not None:
            for item in data.plan.slots:
                if item.slot.start <= now < item.slot.start + timedelta(minutes=15):
                    return item.slot.price
        return 0.0

    # ----------------------------------------------------------- decisions

    def planned_mode(self, now: datetime | None = None) -> Mode | None:
        data = self.coordinator.data
        if data is None:
            return None
        # A failed refresh keeps the last plan for a while (e.g. one SoC dropout).
        if not self.coordinator.last_update_success and (
            (dt_util.now() - data.created).total_seconds() > PLAN_MAX_AGE
        ):
            return None
        now = now or dt_util.now()
        for item in data.plan.slots:
            if item.slot.start <= now < item.slot.start + timedelta(minutes=15):
                return item.mode
        return None

    def _decide(self, now: datetime) -> tuple[Mode, str]:
        if self.override not in AUTO_MODES and self.override_until and now >= self.override_until:
            _LOGGER.info("smartCharge override %s expired", self.override)
            self.override, self.override_until = self.base, None
        if self.override not in AUTO_MODES:
            mode, source = Mode(self.override), "override"
        else:
            planned = self.planned_mode(now)
            if planned is None:
                return Mode.NORMAL, "fallback"
            mode, source = planned, "plan"
        if mode is not Mode.CHARGE:
            self._charge_limited = False
            return mode, source
        soc = self._float(self.options.get(CONF_SOC_ENTITY))
        limit = float(self.settings[SET_MAX_CHARGE_SOC])
        if soc is None or limit >= 100:
            self._charge_limited = False
        elif soc >= limit:
            self._charge_limited = True
        elif soc < limit - CHARGE_LIMIT_HYSTERESIS:
            self._charge_limited = False
        # At the limit hold the energy instead of releasing it (no flapping).
        return (Mode.HOLD, "charge_limit") if self._charge_limited else (mode, source)

    def _conflicting_script(self) -> str | None:
        for entity_id in self.options.get(CONF_CONFLICT_SCRIPTS) or []:
            state = self.hass.states.get(entity_id)
            if state is not None and state.state == STATE_ON:
                return entity_id
        return None

    @callback
    def _on_plan(self) -> None:
        if self._stopped or self._entry is None:
            return
        self._entry.async_create_background_task(self.hass, self.async_apply(), "smartcharge_apply")

    async def _tick(self, _now: datetime) -> None:
        await self.async_apply()

    async def async_apply(self, force: bool = False) -> None:
        """Book the last interval, decide the mode and write it when needed."""
        async with self._lock:
            if self._stopped:
                return
            now = dt_util.now()
            self._account(now)
            mode, source = self._decide(now)
            changed = mode != self.active_mode
            self.active_mode, self.source = mode, source

            conflict = self._conflicting_script() if self.enabled else None
            if conflict and not self._paused:
                # The script writes the registers itself: our last write is void.
                self.last_written = None
            self._paused = conflict is not None
            self.health.set("conflicting_script", self._paused, conflict or "")

            if not self.enabled and self._handback_pending:
                await self._handback(now)
            elif self.enabled and not self._paused:
                self._check_following(now)
                self._check_readback(now)
                target = self._write_target(mode, now, force)
                if target is not None:
                    await self._write(target)
            self.applied = (
                self.enabled and not self._paused and self.last_written is mode
                and self.last_error is None and not self.health.has("setpoint_lost")
            )
            if self._paused:
                self.source = "paused"
            if changed:
                _LOGGER.info("smartCharge mode %s (%s)", mode.value, source)
            self._notify()

    def restore_enabled(self) -> None:
        """Switch restored as on: the first apply (async_start) writes if needed."""
        self.enabled = True

    async def async_set_enabled(self, enabled: bool) -> None:
        async with self._lock:
            self._account(dt_util.now())
            was, self.enabled = self.enabled, enabled
            if not enabled and was and self.last_written is not Mode.NORMAL:
                self._handback_pending = True
                self._retry_at = None
                await self._handback(dt_util.now())
            if not enabled:
                self.applied = False
        if enabled:
            await self.async_apply(force=not was)  # a repeated turn_on writes nothing
        else:
            self._notify()

    async def _handback(self, now: datetime) -> None:
        """Give the battery back to the inverter (NORMAL); retried until it works."""
        if self._retry_at is not None and now < self._retry_at:
            return
        await self._write(Mode.NORMAL)
        self._handback_pending = self.last_error is not None
        self.health.set("handback_failed", self._handback_pending, self.last_error or "")

    @property
    def writes_24h(self) -> int:
        cutoff = dt_util.now() - timedelta(hours=24)
        self._writes = [ts for ts in self._writes if ts >= cutoff]
        return len(self._writes)

    def _write_target(self, mode: Mode, now: datetime, force: bool) -> Mode | None:
        """What to write now: the active mode on a change and every CHECK_INTERVAL."""
        if self.last_written is None and not force and self._readback_matches(mode):
            # After a restart the inverter still has the right window.
            self.last_written, self.last_write, self._mode_since = mode, now, now
            _LOGGER.debug("Inverter already in mode %s", mode.value)
            return None
        if self._retry_at is not None and now < self._retry_at:
            return None  # backoff after failed writes
        due = self.last_write is None or (
            (now - self.last_write).total_seconds() >= CHECK_INTERVAL - REFRESH_SLACK
        )
        if force or mode is not self.last_written or due:
            return mode
        return None

    def restore_base(self, base: str) -> None:
        """Called by the select entity before the first plan."""
        if base in AUTO_MODES:
            self.base = base
            self.coordinator.hold_only = base == OVERRIDE_AUTO_HOLD
            if self.override in AUTO_MODES:
                self.override = base

    async def async_set_override(
        self, override: str, minutes: float | None = None, until: datetime | None = None
    ) -> None:
        """Force a mode for a while, or choose the permanent auto / auto_hold."""
        if override in AUTO_MODES:
            self.base = override
            self.override, self.override_until = override, None
            hold_only = override == OVERRIDE_AUTO_HOLD
            if hold_only != self.coordinator.hold_only:
                self.coordinator.hold_only = hold_only
                if self.coordinator.data is not None:
                    await self.coordinator.async_refresh()
        else:
            if until is None:
                minutes = minutes if minutes is not None else float(self.settings[SET_OVERRIDE_MINUTES])
                until = dt_util.now() + timedelta(minutes=minutes)
            self.override, self.override_until = override, until
        await self.async_apply()

    # ------------------------------------------------- ledger and checking

    @callback
    def _account(self, now: datetime) -> None:
        """Book the time since the last sample into the ledger."""
        last, self._last_account = self._last_account, now
        if last is None:
            return
        # Cap gaps (e.g. HA was blocked or stopped): the state in between is unknown.
        hours = min((now - last).total_seconds(), 2 * CHECK_INTERVAL) / 3600
        # The inverter keeps the last window, also after a failed write.
        applied = self.last_written if self.enabled and not self._paused else None
        opts = self.options
        capacity = float(opts[CONF_CAPACITY])
        self.ledger.account(
            now,
            hours,
            applied,
            self.readings(now),
            charge_power=float(opts[CONF_CHARGE_POWER]),
            max_power=float(opts[CONF_MAX_POWER]),
            capacity=capacity,
            efficiency=float(opts[CONF_EFFICIENCY]),
            wear_cost=float(opts[CONF_WEAR_COST]),
            feed_in_price=float(opts[CONF_FEED_IN_PRICE]),
            full_soc=FULL_SOC,
        )

    def _check_following(self, now: datetime) -> None:
        """Does the battery power match the mode written to the inverter?"""
        mode = self.last_written
        if mode is None or self._mode_since is None:
            return
        if (now - self._mode_since).total_seconds() < FOLLOW_GRACE:
            self._mismatch_since = None
            return
        r = self.readings(now)
        mismatch = None
        if mode is Mode.CHARGE and r.charge_kw is not None:
            full = r.soc is not None and r.soc >= FOLLOW_FULL_SOC  # SI tapers near full
            target = float(self.options[CONF_CHARGE_POWER])
            if not full and r.charge_kw < 0.5 * target:
                mismatch = f"charge: battery charges {r.charge_kw:.2f} kW, expected {target} kW"
        elif mode is Mode.HOLD and r.discharge_kw is not None and r.discharge_kw > 0.2:
            mismatch = f"hold: battery discharges {r.discharge_kw:.2f} kW"
        if mismatch is None:
            self._mismatch_since = None
            self.health.set("inverter_not_following", False)
            return
        self._mismatch_since = self._mismatch_since or now
        if (now - self._mismatch_since).total_seconds() >= FOLLOW_MISMATCH:
            self.health.set("inverter_not_following", True, mismatch)

    def _readback(self) -> float | None:
        value = self._float(self.options.get(CONF_SETPOINT_ENTITY))
        # SMA reports "no value" as 0x80000000 (S32 NaN): no read-back available.
        if value is None or value in SMA_NAN:
            return None
        return value

    def _readback_matches(self, mode: Mode) -> bool:
        value = self._readback()
        if value is None:
            return False
        expected, _ = power_window(
            mode, float(self.options[CONF_CHARGE_POWER]), float(self.options[CONF_MAX_POWER])
        )
        # The modbus sensor may be raw (10000) or scaled to percent (100.0).
        return abs(value - expected) <= 1 or abs(value * 100 - expected) <= 1

    def _check_readback(self, now: datetime) -> None:
        """Compare register 44039 read back from the inverter with the last write."""
        value = self._readback()
        if value is None or self.last_written is None or self.last_write is None:
            self.health.set("setpoint_lost", False)
            return
        expected, _ = power_window(
            self.last_written, float(self.options[CONF_CHARGE_POWER]), float(self.options[CONF_MAX_POWER])
        )
        if self._readback_matches(self.last_written):
            self.health.set("setpoint_lost", False)
            return
        since = self._mode_since or self.last_write
        if (now - since).total_seconds() < FOLLOW_GRACE:
            return  # the sensor (scan interval) may not have seen the new mode yet
        self.health.set(
            "setpoint_lost", True,
            f"44039 is {value:g}, expected {expected} ({self.last_written.value})",
        )

    # ------------------------------------------------------------- modbus

    async def _device_key(self) -> str:
        """Name of the device address field of modbus.write_register.

        HA 2026.2-2026.12 use "slave" (or "unit"); take it from the registered
        service description so a future rename does not break the writes.
        """
        if self._address_key is None:
            fields: dict = {}
            try:
                descriptions = await async_get_all_descriptions(self.hass)
                fields = descriptions.get("modbus", {}).get("write_register", {}).get("fields", {})
            except Exception:  # noqa: BLE001 - fall back to the known name
                _LOGGER.debug("No service description for modbus.write_register")
            self._address_key = next(
                (k for k in ("slave", "device_address", "unit") if k in fields), "slave"
            )
        return self._address_key

    async def _write_register(self, address: int, value: int) -> None:
        # Note: modbus.write_register does not raise on bus errors, it only logs.
        # A write is confirmed only by the read-back sensor (setpoint_lost).
        data = {
            "hub": self.options[CONF_MODBUS_HUB],
            await self._device_key(): int(self.options[CONF_MODBUS_SLAVE]),
            "address": address,
            "value": int32_words(value),
        }
        await self.hass.services.async_call("modbus", "write_register", data, blocking=True)

    async def _write(self, mode: Mode) -> None:
        upper, lower = power_window(
            mode, float(self.options[CONF_CHARGE_POWER]), float(self.options[CONF_MAX_POWER])
        )
        now = dt_util.now()
        self._writes.append(now)
        try:
            await self._write_register(REG_UPPER, upper)
            await asyncio.sleep(WRITE_GAP)
            await self._write_register(REG_LOWER, lower)
        except Exception as err:  # noqa: BLE001 - keep the loop alive
            self.last_error = f"{type(err).__name__}: {err}"
            self.write_failures += 1
            # Backoff 2, 4, 8 ... 30 min; the window may be half written: unknown.
            delay = min(BACKOFF_MAX, CHECK_INTERVAL * 2 ** (self.write_failures - 1))
            self._retry_at = now + timedelta(seconds=delay)
            self.last_written = None
            self.health.set(
                "write_failed", self.write_failures >= WRITE_FAIL_PROBLEM, self.last_error
            )
            _LOGGER.error("Writing mode %s to the inverter failed: %s", mode.value, err)
            return
        _LOGGER.debug("Wrote mode %s to the inverter (%d writes in 24 h)", mode.value, self.writes_24h)
        if mode is not self.last_written:
            self._mode_since = now
            self._mismatch_since = None
        self.last_written = mode
        self.last_write = now
        self.last_error = None
        self.write_failures = 0
        self._retry_at = None
        self.health.set("write_failed", False)
