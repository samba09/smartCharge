"""Diagnostics download: settings, controller state, health and plan summary."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from . import SmartChargeConfigEntry
from .const import SUMMARY_HOURS


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: SmartChargeConfigEntry
) -> dict[str, Any]:
    rt = entry.runtime_data
    c, data = rt.controller, rt.coordinator.data
    summary = data.summary(SUMMARY_HOURS) if data else {}
    return {
        "options": dict(entry.data),  # entity IDs and battery values, no secrets
        "settings": dict(rt.settings),
        "controller": {
            "enabled": c.enabled,
            "active_mode": c.active_mode.value,
            "source": c.source,
            "override": c.override,
            "strategy": c.base,
            "override_until": c.override_until.isoformat() if c.override_until else None,
            "last_written": c.last_written.value if c.last_written else None,
            "last_write": c.last_write.isoformat() if c.last_write else None,
            "last_error": c.last_error,
            "writes_24h": c.writes_24h,
        },
        "problems": dict(rt.health.active),
        "plan": {
            "created": data.created.isoformat(),
            "soc_percent": data.soc_percent,
            "min_soc": data.min_soc,
            "horizon_hours": data.horizon_hours,
            "savings": {k: p.savings for k, p in data.alternatives.items()},
            "summary_24h": {k: v.isoformat() if hasattr(v, "isoformat") else v for k, v in summary.items()},
            "modes": [r.mode.value for r in data.plan.slots],
        }
        if data
        else None,
        "ledger": rt.ledger._data()["totals"],
        "now": dt_util.now().isoformat(),
    }
