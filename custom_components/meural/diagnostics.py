"""Diagnostics support for the Meural integration."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .coordinator import MeuralConfigEntry

# Credentials, account identity, and identifiers of the Canvas and its network.
TO_REDACT = {
    "email",
    "token",
    "refresh_token",
    "trust_id",
    "password",
    "unique_id",
    "title",
    "productKey",
    "serialNumber",
    "localIp",
    "macAddress",
    "ssid",
    "bssid",
    "userId",
    "user",
    "latitude",
    "longitude",
    "timezone",
    "address",
    # Playlist names are personal.
    "current_gallery_name",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: MeuralConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    data = entry.runtime_data
    cloud = data.cloud_coordinator
    cloud_data = cloud.data or {}

    return async_redact_data(
        {
            "entry": entry.as_dict(),
            "cloud": {
                "last_update_success": cloud.last_update_success,
                "update_interval_seconds": (
                    cloud.update_interval.total_seconds()
                    if cloud.update_interval
                    else None
                ),
                "devices": cloud_data.get("devices", {}),
                "user_gallery_count": len(cloud_data.get("user_galleries", [])),
                "device_gallery_counts": {
                    device_id: len(galleries)
                    for device_id, galleries in cloud_data.get(
                        "device_galleries", {}
                    ).items()
                },
            },
            "local": {
                device_id: {
                    "last_update_success": local.last_update_success,
                    "sleeping": local.sleeping,
                    "has_local_ip": bool(local.local_meural.ip),
                    "data": {
                        **(local.data or {}),
                        # Playlist names are personal; their number is enough.
                        "galleries": len((local.data or {}).get("galleries", [])),
                    },
                }
                for device_id, local in data.local_coordinators.items()
            },
        },
        TO_REDACT,
    )
