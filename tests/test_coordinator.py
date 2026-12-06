"""Coordinator tests that need Home Assistant installed (skipped otherwise)."""

from __future__ import annotations

import sys
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import aiohttp

try:
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
except ImportError:  # pragma: no cover - isolated client test environment
    DataUpdateCoordinator = None

if DataUpdateCoordinator is not None:
    sys.path.insert(0, str(Path(__file__).parents[1]))
    from custom_components.meural import coordinator as coord
    from custom_components.meural.entity import meural_command

DEVICE = {"id": 7, "alias": "Test Canvas", "localIp": "192.0.2.10"}


def _local(sleep_reports: list[bool]) -> "coord.LocalDataUpdateCoordinator":
    """Build a local coordinator whose Canvas reports the given sleep states."""
    local = coord.LocalDataUpdateCoordinator(MagicMock(), dict(DEVICE), MagicMock())
    client = MagicMock()
    client.send_get_sleep = AsyncMock(side_effect=sleep_reports)
    client.send_get_system = AsyncMock(return_value={})
    client.send_get_backlight = AsyncMock(return_value=50)
    client.send_get_galleries = AsyncMock(return_value=[])
    client.send_get_gallery_status = AsyncMock(return_value={})
    local.local_meural = client
    local.async_update_listeners = MagicMock()
    return local


@unittest.skipIf(DataUpdateCoordinator is None, "Home Assistant is not installed")
class LocalCoordinatorWakeTest(unittest.IsolatedAsyncioTestCase):
    """An optimistic wake-up must not flicker back to off while waking."""

    async def test_sleep_report_during_wake_grace_is_ignored(self) -> None:
        local = _local([True])
        local.set_sleeping_optimistic(False)

        data = await local._async_update_data()

        self.assertFalse(local.sleeping)
        self.assertFalse(data["sleeping"])

    async def test_sleep_report_after_wake_grace_is_believed(self) -> None:
        local = _local([True])
        local.set_sleeping_optimistic(False)
        local._wake_grace_until = 0.0

        await local._async_update_data()

        self.assertTrue(local.sleeping)

    async def test_turning_off_cancels_wake_grace(self) -> None:
        local = _local([True])
        local.set_sleeping_optimistic(False)
        local.set_sleeping_optimistic(True)

        await local._async_update_data()

        self.assertTrue(local.sleeping)


@unittest.skipIf(DataUpdateCoordinator is None, "Home Assistant is not installed")
class CloudCoordinatorTest(unittest.IsolatedAsyncioTestCase):
    """Cloud polling interval and setting writes."""

    def _cloud(self) -> "coord.CloudDataUpdateCoordinator":
        cloud = coord.CloudDataUpdateCoordinator(MagicMock(), MagicMock(), MagicMock())
        cloud._create_background_task = MagicMock(
            side_effect=lambda coro, name: coro.close()
        )
        return cloud

    async def test_waking_a_device_refreshes_instead_of_waiting_an_hour(self) -> None:
        cloud = self._cloud()
        cloud.data = {"devices": {}}
        local = MagicMock(sleeping=True)
        cloud.register_local_coordinator("7", local)
        self.assertEqual(
            timedelta(seconds=coord.CLOUD_UPDATE_INTERVAL_SLEEPING),
            cloud.update_interval,
        )
        cloud._create_background_task.assert_not_called()

        local.sleeping = False
        cloud.notify_sleep_state_changed()

        self.assertEqual(
            timedelta(seconds=coord.CLOUD_UPDATE_INTERVAL), cloud.update_interval
        )
        cloud._create_background_task.assert_called_once()

    async def test_setting_write_failure_is_a_home_assistant_error(self) -> None:
        cloud = self._cloud()
        cloud.data = {"devices": {"7": {"imageShuffle": False}}}
        cloud.meural.update_device = AsyncMock(side_effect=aiohttp.ClientError("boom"))

        with self.assertRaises(HomeAssistantError):
            await cloud.async_apply_device_settings("7", {"imageShuffle": True})

        self.assertFalse(cloud.data["devices"]["7"]["imageShuffle"])

    async def test_setting_write_patches_cached_device(self) -> None:
        cloud = self._cloud()
        cloud.data = {"devices": {"7": {"imageShuffle": False}}}
        cloud.meural.update_device = AsyncMock()
        cloud.async_set_updated_data = MagicMock()

        await cloud.async_apply_device_settings(
            "7", {"imageShuffle": True, "imageDuration": 60}
        )

        self.assertEqual(
            {"imageShuffle": True, "imageDuration": 60}, cloud.data["devices"]["7"]
        )
        cloud.async_set_updated_data.assert_called_once()


@unittest.skipIf(DataUpdateCoordinator is None, "Home Assistant is not installed")
class MeuralCommandTest(unittest.IsolatedAsyncioTestCase):
    """Entity actions report request failures as Home Assistant errors."""

    async def test_connection_error_becomes_home_assistant_error(self) -> None:
        @meural_command
        async def action() -> None:
            raise aiohttp.ClientConnectionError("unreachable")

        with self.assertRaises(HomeAssistantError):
            await action()

    async def test_timeout_becomes_home_assistant_error(self) -> None:
        @meural_command
        async def action() -> None:
            raise TimeoutError

        with self.assertRaises(HomeAssistantError):
            await action()


if __name__ == "__main__":
    unittest.main()
