"""Fixtures for tests that run the integration inside Home Assistant.

These need pytest-homeassistant-custom-component and are run with pytest:

    pytest tests/integration
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

# The test harness ships its own "custom_components" package; make this
# repository's integration importable through it.
import custom_components  # noqa: E402

_REPO_COMPONENTS = str(Path(__file__).parents[2] / "custom_components")
if _REPO_COMPONENTS not in custom_components.__path__:
    custom_components.__path__.append(_REPO_COMPONENTS)

DEVICE = {
    "id": 7,
    "alias": "Hallway Canvas",
    "productKey": "product-key-7",
    "serialNumber": "SERIAL7",
    "localIp": "192.0.2.10",
    "version": "2.3.4",
    "frameModel": {"name": "Canvas II"},
    "frameStatus": {"lastAliveTime": "2026-12-06T10:00:00Z"},
    "status": "online",
    "orientation": "horizontal",
    "orientationMatch": True,
    "alsEnabled": True,
    "alsSensitivity": 20,
    "goesDark": False,
    "imageShuffle": False,
    "imageDuration": 300,
    "gestureFlip": False,
    "previewDuration": 30,
    "overlayDuration": 10,
    "fillMode": "contain",
    "backgroundColor": "black",
}

SYSTEM = {
    "gsensor": "landscape",
    "orientation": "horizontal",
    "lux": 42,
    "free_space": 1234,
    "wifi_status": {"signal": -50},
    "version": "2.3.5",
    "backlight": 60,
}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Let Home Assistant load custom_components/meural."""
    return


@pytest.fixture
def canvas() -> dict[str, Any]:
    """State of the fake Canvas; tests change it to simulate the device."""
    return {"sleeping": False, "commands": []}


@pytest.fixture
def meural_api(canvas):
    """Replace the cloud and local clients' network calls."""
    cloud = "custom_components.meural.pymeural.PyMeural."
    local = "custom_components.meural.pymeural.LocalMeural."

    async def command(self, name):
        canvas["commands"].append(name)
        if name == "suspend":
            canvas["sleeping"] = True
        if name == "resume":
            canvas["sleeping"] = False

    async def suspend(self):
        await command(self, "suspend")

    async def resume(self):
        await command(self, "resume")

    async def get_sleep(self):
        return canvas["sleeping"]

    with (
        patch(cloud + "get_user_devices", AsyncMock(return_value=[dict(DEVICE)])),
        patch(cloud + "get_device_galleries", AsyncMock(return_value=[])),
        patch(
            cloud + "get_user_galleries",
            AsyncMock(return_value=[{"id": 900, "name": "Cloud Only", "cover": None}]),
        ),
        patch(cloud + "get_item", AsyncMock(return_value={"image": "http://x/i.jpg"})),
        patch(cloud + "update_device", AsyncMock()) as update_device,
        patch(local + "send_get_sleep", get_sleep),
        patch(local + "send_key_suspend", suspend),
        patch(local + "send_key_resume", resume),
        patch(local + "send_get_system", AsyncMock(return_value=dict(SYSTEM))),
        patch(local + "send_get_backlight", AsyncMock(return_value=60)),
        patch(
            local + "send_get_galleries",
            AsyncMock(return_value=[{"id": "500", "name": "Favourites"}]),
        ),
        patch(
            local + "send_get_gallery_status",
            AsyncMock(
                return_value={
                    "current_gallery": "500",
                    "current_item": "1001",
                    "current_gallery_name": "Favourites",
                }
            ),
        ),
        patch(local + "send_control_backlight", AsyncMock()) as backlight,
    ):
        yield {"update_device": update_device, "backlight": backlight}


@pytest.fixture
async def entry(hass, meural_api):
    """Set up the integration with one Canvas."""
    config_entry = MockConfigEntry(
        domain="meural",
        unique_id="user@example.com",
        title="user@example.com",
        data={
            "email": "user@example.com",
            "token": "access-token",
            "refresh_token": "refresh-token",
            "expires_at": 4102444800.0,
            "trust_id": "00000000-0000-4000-8000-000000000000",
        },
    )
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    return config_entry
