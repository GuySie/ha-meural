"""Light platform for Meural integration — controls Canvas backlight brightness."""

from __future__ import annotations

import logging
import math
import time
from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ColorMode,
    LightEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import LOCAL_UPDATE_INTERVAL
from .coordinator import (
    CloudDataUpdateCoordinator,
    LocalDataUpdateCoordinator,
    MeuralConfigEntry,
)
from .entity import MeuralDeviceInfoMixin, meural_command

_LOGGER = logging.getLogger(__name__)

# Send one command at a time; the Canvas's web server handles
# concurrent requests poorly. Polling is done by the coordinators.
PARALLEL_UPDATES = 1

# How long a just-set brightness is shown while the Canvas has not reported it
# back yet; a poll that was already in flight still carries the old value.
BRIGHTNESS_OPTIMISTIC_TIMEOUT = LOCAL_UPDATE_INTERVAL * 3


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: MeuralConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Meural light entities."""
    entry_data = config_entry.runtime_data
    cloud_coordinator: CloudDataUpdateCoordinator = entry_data.cloud_coordinator
    local_coordinators: dict[str, LocalDataUpdateCoordinator] = entry_data.local_coordinators

    devices = list(cloud_coordinator.data["devices"].values())

    entities = []
    for device in devices:
        _LOGGER.info("Adding Meural backlight light for device %s", device["alias"])
        local_coordinator = local_coordinators[str(device["id"])]
        entities.append(MeuralBacklightLight(local_coordinator, device))

    async_add_entities(entities)


class MeuralBacklightLight(
    MeuralDeviceInfoMixin, CoordinatorEntity[LocalDataUpdateCoordinator], LightEntity
):
    """Backlight brightness control for a Meural Canvas device."""

    _attr_color_mode = ColorMode.BRIGHTNESS
    _attr_supported_color_modes = {ColorMode.BRIGHTNESS}
    _attr_icon = "mdi:image"

    def __init__(
        self,
        coordinator: LocalDataUpdateCoordinator,
        device: dict[str, Any],
    ) -> None:
        """Initialize the light."""
        super().__init__(coordinator)
        self._device = device
        self._attr_name = "Backlight"
        self._attr_unique_id = f"{device['id']}_backlight"
        self._optimistic_brightness: int | None = None
        self._optimistic_until = 0.0

    def _handle_coordinator_update(self) -> None:
        """Clear optimistic brightness once the Canvas reports the new value."""
        if self._optimistic_brightness is not None and (
            self._meural_brightness()
            == round(self._optimistic_brightness * 100 / 255)
            or time.monotonic() >= self._optimistic_until
        ):
            self._optimistic_brightness = None
        super()._handle_coordinator_update()

    def _meural_brightness(self) -> int | None:
        """Return current backlight as a Meural value (0-100), or None if unavailable."""
        if not self.coordinator.data:
            return None
        raw = self.coordinator.data.get("backlight")
        try:
            if raw is None:
                return None
            return max(0, min(100, int(raw)))
        except (ValueError, TypeError):
            return None

    @property
    def is_on(self) -> bool:
        """Return true if the device is awake (backlight is on)."""
        return self.coordinator.data is not None and not self.coordinator.sleeping

    @property
    def brightness(self) -> int | None:
        """Return brightness scaled to HA range (0-255)."""
        if self._optimistic_brightness is not None:
            return self._optimistic_brightness
        level = self._meural_brightness()
        if level is None:
            return None
        return math.floor(level * 255 / 100)

    @meural_command
    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on / set brightness. Wakes device first if sleeping."""
        if self.coordinator.sleeping:
            _LOGGER.info(
                "Meural device %s: Turning on backlight (waking device)",
                self._device["alias"],
            )
            await self.coordinator.local_meural.send_key_resume()
            self.coordinator.set_sleeping_optimistic(False)
        ha_brightness = kwargs.get(ATTR_BRIGHTNESS)
        if ha_brightness is not None:
            meural_brightness = round(ha_brightness * 100 / 255)
            _LOGGER.info(
                "Meural device %s: Setting backlight to %s%%",
                self._device["alias"],
                meural_brightness,
            )
            await self.coordinator.local_meural.send_control_backlight(
                meural_brightness
            )
            self._optimistic_brightness = ha_brightness
            self._optimistic_until = time.monotonic() + BRIGHTNESS_OPTIMISTIC_TIMEOUT
            self.async_write_ha_state()

    @meural_command
    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off backlight by suspending the Canvas device."""
        _LOGGER.info(
            "Meural device %s: Turning off backlight (suspending device)",
            self._device["alias"],
        )
        await self.coordinator.local_meural.send_key_suspend()
        self.coordinator.set_sleeping_optimistic(True)
