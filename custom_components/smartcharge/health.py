"""Problems with inputs or the inverter, shown as a binary sensor and repairs."""

from __future__ import annotations

from collections.abc import Callable

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN

# Problem codes. True = also shown as a repair issue in Settings.
PROBLEMS: dict[str, bool] = {
    "prices_unavailable": False,  # Tibber failed, cached prices are used
    "prices_missing": False,  # no price for the current slot: fallback
    "tibber_home_not_found": True,
    "pv_forecast_missing": True,  # no usable Solcast forecast: NORMAL only
    "pv_forecast_stale": True,  # Solcast data older than 24 h: NORMAL only
    "soc_unavailable": False,  # no valid SoC: fallback
    "soc_implausible": False,  # SoC jump rejected, last value used
    "reserve_implausible": False,  # reserve sensor ignored, setting used
    "consumption_history_missing": True,  # flat base load is used
    "write_failed": True,  # modbus writes keep failing
    "inverter_not_following": True,  # battery power does not match the mode
    "conflicting_script": False,  # an old battery script runs: writes paused
    "setpoint_lost": True,  # register 44039 read back differs from the last write
    "handback_failed": True,  # NORMAL could not be written after control was turned off
}


class Health:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.active: dict[str, str] = {}
        self._callbacks: list[Callable[[], None]] = []

    @callback
    def add_listener(self, update_callback: Callable[[], None]) -> Callable[[], None]:
        self._callbacks.append(update_callback)

        @callback
        def remove() -> None:
            self._callbacks.remove(update_callback)

        return remove

    @callback
    def set(self, code: str, active: bool, detail: str = "") -> None:
        """Raise or clear a problem."""
        assert code in PROBLEMS, code
        before = self.active.get(code)
        if active:
            self.active[code] = detail
        else:
            self.active.pop(code, None)
        if before == self.active.get(code):
            return
        if PROBLEMS[code]:
            if active:
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    code,
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key=code,
                    translation_placeholders={"detail": detail or "-"},
                )
            else:
                ir.async_delete_issue(self.hass, DOMAIN, code)
        for update_callback in list(self._callbacks):
            update_callback()

    @callback
    def clear_all(self) -> None:
        for code in list(self.active):
            self.set(code, False)

    def has(self, code: str) -> bool:
        return code in self.active
