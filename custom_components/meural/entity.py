"""Shared entity mixins for the Meural integration."""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN


def meural_command[**P, R](
    func: Callable[P, Awaitable[R]],
) -> Callable[P, Awaitable[R]]:
    """Report a failed Canvas or cloud request as a Home Assistant error.

    Entity actions talk to the Canvas and the Meural cloud through aiohttp.
    Without this, a dropped connection or timeout reaches the user as a raw
    aiohttp exception ("Unknown error") with a traceback in the log. Errors
    that already are HomeAssistantErrors (authentication problems, a rejected
    local command, invalid input) pass through unchanged.
    """

    @functools.wraps(func)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return await func(*args, **kwargs)
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise HomeAssistantError(
                f"Meural request failed: {str(err) or type(err).__name__}"
            ) from err

    return wrapper


class MeuralDeviceInfoMixin:
    """Link an entity to its Meural device, keyed by productKey.

    Mix this into any entity class that already sets self._device to the
    device dict; it works alongside any CoordinatorEntity/platform base since
    device_info has no coordinator- or platform-specific logic.
    """

    _device: dict[str, Any]

    # Entity names are the bare feature ("Backlight"); Home Assistant puts the
    # device name in front of it.
    _attr_has_entity_name = True

    @property
    def device_info(self) -> dict[str, Any]:
        """Return device information to link this entity to the Meural device."""
        return {
            "identifiers": {(DOMAIN, self._device["productKey"])},
            # Also given here, so the device has its name even when the media
            # player entity (which supplies the full details) is disabled.
            "name": self._device.get("alias"),
            "manufacturer": "NETGEAR",
        }
