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
class LocalCoordinatorFailureTest(unittest.IsolatedAsyncioTestCase):
    """How the local coordinator treats the different kinds of bad answers."""

    async def test_rejected_status_request_keeps_canvas_available(self) -> None:
        local = _local([False])
        local.local_meural.send_get_galleries = AsyncMock(
            side_effect=coord.LocalCommandError("fail")
        )

        for _ in range(5):
            local.local_meural.send_get_sleep = AsyncMock(return_value=False)
            data = await local._async_update_data()

        self.assertFalse(data["sleeping"])
        self.assertEqual(0, local._local_failure_count)

    async def test_non_canvas_answers_make_canvas_unavailable(self) -> None:
        local = _local([])
        local.local_meural.send_get_sleep = AsyncMock(
            side_effect=coord.LocalResponseError("not a Canvas")
        )

        await local._async_update_data()
        await local._async_update_data()
        with self.assertRaises(coord.UpdateFailed):
            await local._async_update_data()

    async def test_unexpected_error_makes_canvas_unavailable(self) -> None:
        local = _local([])
        local.local_meural.send_get_sleep = AsyncMock(side_effect=RuntimeError("bug"))

        with self.assertLogs(coord._LOGGER, "ERROR") as logs:
            await local._async_update_data()
            await local._async_update_data()
            with self.assertRaises(coord.UpdateFailed):
                await local._async_update_data()

        # The traceback is logged once, not on every poll.
        self.assertEqual(1, len(logs.records))

    async def test_unreachable_canvas_asks_cloud_for_its_address(self) -> None:
        local = _local([])
        local.local_meural.send_get_sleep = AsyncMock(
            side_effect=aiohttp.ClientConnectionError("down")
        )
        local.cloud_coordinator = MagicMock()

        for _ in range(coord.LOCAL_FAILURE_WARNING_THRESHOLD):
            try:
                await local._async_update_data()
            except coord.UpdateFailed:
                pass

        refresh = local.cloud_coordinator.request_refresh_for_unreachable_device
        refresh.assert_called_once()

    async def test_canvas_without_local_ip_fails_like_an_unreachable_one(self) -> None:
        """No IP yet: polls fail as connection errors; nothing unexpected escapes."""
        async with aiohttp.ClientSession() as session:
            local = coord.LocalDataUpdateCoordinator(
                MagicMock(), {"id": 7, "alias": "Never Online"}, session
            )

            first = await local._async_update_data()
            await local._async_update_data()
            with self.assertRaises(coord.UpdateFailed):
                await local._async_update_data()

        self.assertTrue(first["sleeping"])
        self.assertFalse(local._unexpected_error_logged)

    async def test_missing_wifi_status_does_not_break_update(self) -> None:
        fields = coord.LocalDataUpdateCoordinator._parse_system_fields(
            {"wifi_status": None, "lux": 12}
        )

        self.assertIsNone(fields["wifi_signal"])
        self.assertEqual(12, fields["lux"])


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

    async def test_wake_runs_a_real_refresh_and_reschedules(self) -> None:
        """Same as above, without mocking the task: the cloud is really asked."""
        import tempfile

        from homeassistant.core import HomeAssistant
        from homeassistant.helpers import frame

        with tempfile.TemporaryDirectory() as config_dir:
            hass = HomeAssistant(config_dir)
            frame.async_setup(hass)
            entry = MagicMock(pref_disable_polling=False)
            entry.async_create_background_task = (
                lambda hass, coro, name: hass.async_create_background_task(coro, name)
            )
            meural = MagicMock()
            meural.get_user_devices = AsyncMock(return_value=[{"id": 7}])
            cloud = coord.CloudDataUpdateCoordinator(hass, meural, entry)
            cloud._last_gallery_fetch = 1e12
            cloud.data = {"devices": {}}
            unsubscribe = cloud.async_add_listener(lambda: None)
            local = MagicMock(sleeping=True)
            cloud.register_local_coordinator("7", local)
            meural.get_user_devices.assert_not_awaited()

            local.sleeping = False
            cloud.notify_sleep_state_changed()
            await hass.async_block_till_done(wait_background_tasks=True)

            meural.get_user_devices.assert_awaited_once()
            self.assertEqual({"7": {"id": 7}}, cloud.data["devices"])
            self.assertEqual(
                timedelta(seconds=coord.CLOUD_UPDATE_INTERVAL), cloud.update_interval
            )
            self.assertIsNotNone(cloud._unsub_refresh)

            unsubscribe()
            await cloud.async_shutdown()

    async def test_setting_write_failure_is_a_home_assistant_error(self) -> None:
        cloud = self._cloud()
        cloud.data = {"devices": {"7": {"imageShuffle": False}}}
        cloud.meural.update_device = AsyncMock(side_effect=aiohttp.ClientError("boom"))

        with self.assertRaises(HomeAssistantError):
            await cloud.async_apply_device_settings("7", {"imageShuffle": True})

        self.assertFalse(cloud.data["devices"]["7"]["imageShuffle"])

    async def test_poll_in_flight_does_not_undo_a_setting_write(self) -> None:
        cloud = self._cloud()
        cloud.data = {"devices": {"7": {"id": 7, "imageShuffle": False}}}
        cloud.meural.update_device = AsyncMock()
        cloud.async_set_updated_data = MagicMock()

        async def stale_devices() -> list[dict]:
            # The write lands while the poll's request is still in flight.
            await cloud.async_apply_device_settings("7", {"imageShuffle": True})
            return [{"id": 7, "imageShuffle": False}]

        cloud.meural.get_user_devices = stale_devices
        cloud._last_gallery_fetch = 1e12

        data = await cloud._async_update_data()
        self.assertTrue(data["devices"]["7"]["imageShuffle"])

        # The next poll started after the write, so the cloud's answer wins.
        cloud.meural.get_user_devices = AsyncMock(
            return_value=[{"id": 7, "imageShuffle": False}]
        )
        data = await cloud._async_update_data()
        self.assertFalse(data["devices"]["7"]["imageShuffle"])

    async def test_refresh_during_running_refresh_fetches_again(self) -> None:
        """"synchronize" must end with data fetched after it, not be skipped."""
        import asyncio

        cloud = self._cloud()
        cloud.data = {"devices": {"7": {"id": 7}}}
        cloud.async_set_updated_data = MagicMock()
        release = asyncio.Event()
        calls = 0

        async def galleries() -> list:
            nonlocal calls
            calls += 1
            await release.wait()
            return []

        cloud.meural.get_device_galleries = AsyncMock(return_value=[])
        cloud.meural.get_user_galleries = galleries

        background = asyncio.create_task(
            cloud.async_refresh_galleries(only_if_stale=True)
        )
        await asyncio.sleep(0)
        second_background = asyncio.create_task(
            cloud.async_refresh_galleries(only_if_stale=True)
        )
        synchronize = asyncio.create_task(cloud.async_refresh_galleries())
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(background, second_background, synchronize)

        # The first background refresh and "synchronize" fetched; the second
        # background refresh found fresh data and did not.
        self.assertEqual(2, calls)

    async def test_failed_gallery_refresh_waits_before_retrying(self) -> None:
        cloud = self._cloud()
        cloud.data = {"devices": {"7": {"id": 7}}}
        cloud.meural.get_device_galleries = AsyncMock(
            side_effect=aiohttp.ClientError("boom")
        )
        self.assertTrue(cloud.galleries_stale)

        await cloud.async_refresh_galleries()

        self.assertFalse(cloud.galleries_stale)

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
