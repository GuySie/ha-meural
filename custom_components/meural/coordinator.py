"""DataUpdateCoordinator for Meural integration."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from dataclasses import dataclass
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CLOUD_UPDATE_INTERVAL,
    CLOUD_UPDATE_INTERVAL_SLEEPING,
    GALLERY_UPDATE_INTERVAL,
    LOCAL_UPDATE_INTERVAL,
)
from .netgear_auth import InvalidAuth, MeuralAuthError
from .pymeural import (
    DeviceTurnedOff,
    LocalCommandError,
    LocalMeural,
    LocalResponseError,
    PyMeural,
)

_LOGGER = logging.getLogger(__name__)

LOCAL_FAILURE_WARNING_THRESHOLD = 3

# After an optimistic wake-up, how long to ignore the Canvas still reporting
# "sleeping". It needs several seconds to wake, and a poll landing in that
# window would otherwise flip the entities back to off and then on again.
WAKE_GRACE_PERIOD = 30

# After a failed gallery refresh, wait this long before the regular poll tries
# again, instead of retrying (and warning) on every 60s poll.
GALLERY_RETRY_DELAY = 300

# While a Canvas stays unreachable, ask the cloud for its current IP address
# again every this many failed local polls (30 polls of 10s = 5 minutes).
UNREACHABLE_CLOUD_REFRESH_EVERY = 30

# Errors that mean "the Canvas could not be reached or refused the request".
LOCAL_REQUEST_ERRORS = (
    DeviceTurnedOff,
    LocalCommandError,
    LocalResponseError,
    aiohttp.ClientError,
    asyncio.TimeoutError,
)


def _normalize_backlight(value: Any) -> int | None:
    """Normalize a Canvas backlight response to a percentage."""
    if isinstance(value, dict):
        for key in ("backlight", "brightness", "value"):
            if key in value:
                value = value[key]
                break
        else:
            return None
    if isinstance(value, bool) or value is None:
        return None
    try:
        level = round(float(str(value).rstrip("%")))
    except (TypeError, ValueError):
        return None
    return max(0, min(100, level))


class CloudDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Class to manage fetching Meural cloud API data."""

    def __init__(
        self,
        hass: HomeAssistant,
        meural: PyMeural,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the coordinator."""
        self.meural = meural
        self.entry = entry
        self._update_interval = timedelta(seconds=CLOUD_UPDATE_INTERVAL)
        self._local_coordinators: dict[str, Any] = {}
        self._last_gallery_fetch: float = 0.0
        self._gallery_retry_at: float = 0.0
        self._gallery_refresh_lock = asyncio.Lock()
        # Settings written through async_apply_device_settings, with the time
        # of the write, so a poll that was already in flight (and so may carry
        # the old values) cannot undo them.
        self._recent_writes: dict[str, tuple[float, dict[str, Any]]] = {}

        super().__init__(
            hass,
            _LOGGER,
            name="Meural Cloud",
            config_entry=entry,
            update_interval=self._update_interval,
        )

    def register_local_coordinator(
        self, device_id: str, local_coordinator: LocalDataUpdateCoordinator
    ) -> None:
        """Register a local coordinator for sleep state tracking."""
        self._local_coordinators[device_id] = local_coordinator
        self._update_polling_interval()

    def unregister_local_coordinator(self, device_id: str) -> None:
        """Unregister a local coordinator."""
        self._local_coordinators.pop(device_id, None)
        self._update_polling_interval()

    def _update_polling_interval(self) -> None:
        """Update polling interval based on all devices' sleep states."""
        awake_count = sum(
            1 for coord in self._local_coordinators.values() if not coord.sleeping
        )
        new_interval = timedelta(
            seconds=CLOUD_UPDATE_INTERVAL
            if awake_count
            else CLOUD_UPDATE_INTERVAL_SLEEPING
        )

        if self.update_interval != new_interval:
            _LOGGER.debug(
                "Meural Cloud: Adjusting update interval to %s seconds (%d awake devices)",
                new_interval.total_seconds(),
                awake_count,
            )
            speeding_up = (
                self.update_interval is not None
                and new_interval < self.update_interval
            )
            self.update_interval = new_interval
            if speeding_up and self.data is not None:
                # Changing update_interval does not reschedule the poll that is
                # already queued, which can be up to an hour away after all
                # devices were asleep. Refresh now; that also reschedules at
                # the new interval.
                self._create_background_task(
                    self.async_request_refresh(), "meural cloud refresh after wake"
                )

    def _create_background_task(self, coro: Any, name: str) -> None:
        """Run a coroutine as a task that is cancelled when the entry unloads."""
        self.entry.async_create_background_task(self.hass, coro, name)

    def request_refresh_for_unreachable_device(self) -> None:
        """Refresh cloud data now because a Canvas stopped answering locally.

        The cloud is the only source of a Canvas's current IP address, and the
        regular poll can be an hour away while all Canvases are asleep.
        """
        if self.data is not None:
            self._create_background_task(
                self.async_request_refresh(),
                "meural cloud refresh for unreachable device",
            )

    @property
    def last_gallery_fetch(self) -> float:
        """Return when gallery data was last refreshed (monotonic clock)."""
        return self._last_gallery_fetch

    def notify_sleep_state_changed(self) -> None:
        """Called when a local coordinator's sleep state may have changed."""
        self._update_polling_interval()

    async def async_apply_device_setting(
        self, device_id: str, key: str, value: Any
    ) -> None:
        """Write one cloud-backed device setting (see async_apply_device_settings)."""
        await self.async_apply_device_settings(device_id, {key: value})

    async def async_apply_device_settings(
        self, device_id: str, settings: dict[str, Any]
    ) -> None:
        """Write cloud-backed device settings and reflect them optimistically.

        Patches the coordinator's cached device data immediately so every
        entity of the device shows the new values without waiting for the next
        poll to confirm them.
        """
        try:
            await self.meural.update_device(device_id, settings)
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise HomeAssistantError(
                f"Could not change the Canvas setting through the Meural cloud: "
                f"{str(err) or type(err).__name__}"
            ) from err

        previous = self._recent_writes.get(device_id, (0.0, {}))[1]
        self._recent_writes[device_id] = (
            time.monotonic(),
            {**previous, **settings},
        )

        if self.data:
            device = self.data.get("devices", {}).get(device_id)
            if device is not None:
                device.update(settings)
                self.async_set_updated_data(self.data)

    @property
    def galleries_stale(self) -> bool:
        """Return True if gallery data should be refreshed."""
        if time.monotonic() < self._gallery_retry_at:
            return False
        if self._last_gallery_fetch == 0.0:
            return True
        return (time.monotonic() - self._last_gallery_fetch) > GALLERY_UPDATE_INTERVAL

    async def async_refresh_galleries(self, *, only_if_stale: bool = False) -> None:
        """Fetch gallery data and update coordinator data in-place.

        Called after synchronize() service, when media browser opens with stale data,
        or as a background task when the regular poll detects stale gallery data.

        Refreshes never overlap. A caller that arrives during a running refresh
        waits for it and then fetches again, so "synchronize" always ends with
        data fetched after the sync; with only_if_stale the wait is enough.
        """
        async with self._gallery_refresh_lock:
            if only_if_stale and not self.galleries_stale:
                return
            await self._async_refresh_galleries()

    async def _async_refresh_galleries(self) -> None:
        """Fetch gallery data; the caller holds the refresh lock."""
        try:
            existing = self.data or {}
            devices = list(existing.get("devices", {}).values())
            if not devices:
                self._last_gallery_fetch = time.monotonic()
                return

            device_galleries_by_device: dict[str, list[dict[str, Any]]] = {}
            for device in devices:
                device_id = device["id"]
                device_galleries = await self.meural.get_device_galleries(device_id)
                device_galleries_by_device[str(device_id)] = device_galleries

            user_galleries = await self.meural.get_user_galleries()

            self._last_gallery_fetch = time.monotonic()
            self._gallery_retry_at = 0.0

            if self.data:
                self.data["device_galleries"] = device_galleries_by_device
                self.data["user_galleries"] = user_galleries
                self.async_set_updated_data(self.data)

            _LOGGER.debug(
                "Meural Cloud: Gallery data refreshed (%d user galleries)",
                len(user_galleries),
            )
        except (
            MeuralAuthError,
            aiohttp.ClientError,
            asyncio.TimeoutError,
        ) as err:
            _LOGGER.warning("Meural Cloud: Failed to refresh gallery data: %s", err)
            self._gallery_retry_at = time.monotonic() + GALLERY_RETRY_DELAY

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from Meural cloud API."""
        try:
            # Only fetch device settings on the regular poll interval.
            # Gallery data is fetched separately via async_refresh_galleries().
            fetch_started = time.monotonic()
            devices = await self.meural.get_user_devices()
            devices_by_id = {str(device["id"]): device for device in devices}

            # A setting written while this request was in flight may be missing
            # from the response; keep the written value. Older writes are
            # confirmed (or corrected) by this response and can be forgotten.
            for device_id, (written_at, settings) in list(
                self._recent_writes.items()
            ):
                if written_at < fetch_started:
                    del self._recent_writes[device_id]
                elif device_id in devices_by_id:
                    devices_by_id[device_id].update(settings)

            # Keep the local clients on the IP currently reported by the cloud.
            # Canvas IP addresses can change after DHCP lease renewals.
            for device_id, local_coordinator in self._local_coordinators.items():
                if device := devices_by_id.get(device_id):
                    local_coordinator.update_device(device)

            # Preserve existing gallery data between polls
            existing = self.data or {}
            device_galleries = existing.get("device_galleries", {})
            user_galleries = existing.get("user_galleries", [])

            # Schedule a background gallery refresh if data is stale
            if self.galleries_stale:
                self._create_background_task(
                    self.async_refresh_galleries(only_if_stale=True),
                    "meural gallery refresh",
                )

            return {
                "devices": devices_by_id,
                "device_galleries": device_galleries,
                "user_galleries": user_galleries,
            }

        except InvalidAuth as err:
            # Authentication failed - trigger reauth flow
            _LOGGER.warning("Meural Cloud: Authentication failed, triggering reauth: %s", err)
            raise ConfigEntryAuthFailed(
                "Authentication failed. Please reauthenticate."
            ) from err
        except (
            MeuralAuthError,
            aiohttp.ClientError,
            asyncio.TimeoutError,
        ) as err:
            # Network error (including upstream WAF/rate-limit blocks) - raise
            # UpdateFailed for retry, without triggering the reauth flow, since
            # re-entering credentials can't fix a WAF block or a transient outage.
            raise UpdateFailed(
                f"Error communicating with Meural cloud API: {err}"
            ) from err
        except Exception as err:
            # Unexpected error
            _LOGGER.exception("Unexpected error updating Meural cloud data")
            raise UpdateFailed(f"Unexpected error: {err}") from err


class LocalDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Class to manage fetching Meural local device data."""

    def __init__(
        self,
        hass: HomeAssistant,
        device: dict[str, Any],
        session: aiohttp.ClientSession,
        entry: ConfigEntry | None = None,
    ) -> None:
        """Initialize the coordinator."""
        self.device = device
        self.device_id = str(device["id"])
        self.local_meural = LocalMeural(device, session)
        self._sleeping = True
        self._wake_grace_until = 0.0
        self._local_failure_count = 0
        self._unexpected_error_logged = False
        self.cloud_coordinator: CloudDataUpdateCoordinator | None = None

        super().__init__(
            hass,
            _LOGGER,
            name=f"Meural Local {device['alias']}",
            config_entry=entry,
            update_interval=timedelta(seconds=LOCAL_UPDATE_INTERVAL),
        )

    def update_device(self, device: dict[str, Any]) -> None:
        """Update device reference with latest cloud data."""
        self.device = device
        previous_ip = self.local_meural.ip
        if self.local_meural.update_device(device):
            _LOGGER.info(
                "Meural device %s: Local IP changed from %s to %s",
                device.get("alias", self.device_id),
                previous_ip,
                self.local_meural.ip,
            )
            self._local_failure_count = 0

    @property
    def sleeping(self) -> bool:
        """Return if device is sleeping."""
        return self._sleeping

    def set_sleeping_optimistic(self, sleeping: bool) -> None:
        """Set sleep state optimistically and notify all subscribed entities."""
        self._sleeping = sleeping
        self._wake_grace_until = (
            0.0 if sleeping else time.monotonic() + WAKE_GRACE_PERIOD
        )
        if self.cloud_coordinator is not None:
            self.cloud_coordinator.notify_sleep_state_changed()
        self.async_update_listeners()

    async def _async_get_backlight(
        self, system_value: Any, fallback: Any = None
    ) -> int | None:
        """Get brightness from system data or the dedicated local endpoint."""
        backlight = _normalize_backlight(system_value)
        if backlight is not None:
            return backlight

        try:
            backlight = _normalize_backlight(
                await self.local_meural.send_get_backlight()
            )
        except LOCAL_REQUEST_ERRORS:
            backlight = None

        return backlight if backlight is not None else _normalize_backlight(fallback)

    @staticmethod
    def _parse_system_fields(system_info: dict[str, Any]) -> dict[str, Any]:
        """Extract sensor fields reported by send_get_system(), excluding backlight.

        Backlight needs the raw value alongside a possible dedicated-endpoint
        fallback (see _async_get_backlight), so it's handled separately by callers.
        """
        wifi_status = system_info.get("wifi_status")
        if not isinstance(wifi_status, dict):
            wifi_status = {}
        return {
            "gsensor": system_info.get("gsensor"),
            "orientation": system_info.get("orientation"),
            "lux": system_info.get("lux"),
            "free_space": system_info.get("free_space"),
            "wifi_signal": wifi_status.get("signal"),
            "version": system_info.get("version"),
        }

    def _mark_local_update_successful(self) -> None:
        """Clear the transient local failure counter after a successful update."""
        if self._local_failure_count:
            _LOGGER.debug(
                "Meural device %s: Local connection recovered after %d failed update(s)",
                self.device.get("alias", self.device_id),
                self._local_failure_count,
            )
            self._local_failure_count = 0
        self._unexpected_error_logged = False

    def _cached_data_after_connection_failure(self, err: Exception) -> dict[str, Any]:
        """Return cached data briefly, then mark the local coordinator unavailable."""
        self._local_failure_count += 1
        reason = str(err).strip() or err.__class__.__name__
        _LOGGER.debug(
            "Meural device %s: Local update failed %d consecutive time(s); "
            "using cached data from %s (%s)",
            self.device.get("alias", self.device_id),
            self._local_failure_count,
            self.local_meural.ip,
            reason,
        )

        if self.cloud_coordinator is not None and (
            self._local_failure_count == LOCAL_FAILURE_WARNING_THRESHOLD
            or self._local_failure_count % UNREACHABLE_CLOUD_REFRESH_EVERY == 0
        ):
            # The Canvas may have a new IP address; only the cloud knows it.
            self.cloud_coordinator.request_refresh_for_unreachable_device()

        if self._local_failure_count >= LOCAL_FAILURE_WARNING_THRESHOLD:
            raise UpdateFailed(
                f"Cannot reach {self.device.get('alias', self.device_id)} at "
                f"{self.local_meural.ip} after {self._local_failure_count} updates: "
                f"{reason}"
            ) from err

        return self._cached_data()

    def _cached_data(self) -> dict[str, Any]:
        """Return the last known data with the current sleep state."""
        cached = self.data or {}
        return {
            "sleeping": self._sleeping,
            "galleries": cached.get("galleries", []),
            "gallery_status": cached.get("gallery_status", {}),
            "gsensor": cached.get("gsensor"),
            "orientation": cached.get("orientation"),
            "lux": cached.get("lux"),
            "backlight": cached.get("backlight"),
            "free_space": cached.get("free_space"),
            "wifi_signal": cached.get("wifi_signal"),
            "version": cached.get("version"),
        }

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from Meural local device API."""
        try:
            # Get sleep status
            prev_sleeping = self._sleeping
            sleeping = await self.local_meural.send_get_sleep()
            if not sleeping:
                self._wake_grace_until = 0.0
            elif time.monotonic() < self._wake_grace_until:
                # Just woken optimistically and still waking up: keep showing
                # it as awake rather than flickering back to off.
                sleeping = False
            self._sleeping = sleeping
            if prev_sleeping != self._sleeping and self.cloud_coordinator is not None:
                self.cloud_coordinator.notify_sleep_state_changed()

            if self._sleeping:
                # Device is sleeping; skip gallery fetches but still poll sensor data —
                # the local web server remains running during sleep mode.
                cached = self.data or {}
                fields: dict[str, Any] = {
                    "gsensor": cached.get("gsensor"),
                    "orientation": cached.get("orientation"),
                    "lux": cached.get("lux"),
                    "free_space": cached.get("free_space"),
                    "wifi_signal": cached.get("wifi_signal"),
                    "version": cached.get("version"),
                }
                system_backlight = None
                try:
                    system_info = await self.local_meural.send_get_system()
                    fields = self._parse_system_fields(system_info)
                    system_backlight = system_info.get("backlight")
                except LOCAL_REQUEST_ERRORS:
                    pass  # Fall back to cached values initialized above
                backlight = await self._async_get_backlight(
                    system_backlight, cached.get("backlight")
                )
                self._mark_local_update_successful()
                return {
                    "sleeping": True,
                    "galleries": cached.get("galleries", []),
                    "gallery_status": cached.get("gallery_status", {}),
                    "backlight": backlight,
                    **fields,
                }

            # Device is awake, get full data
            galleries = await self.local_meural.send_get_galleries()
            gallery_status = await self.local_meural.send_get_gallery_status()

            # Get gsensor orientation for orientationMatch detection and lux for illuminance sensor.
            # Failure here is non-critical; omit the keys so callers can detect absence.
            fields = {
                "gsensor": None,
                "orientation": None,
                "lux": None,
                "free_space": None,
                "wifi_signal": None,
                "version": None,
            }
            cached_backlight = (self.data or {}).get("backlight")
            system_backlight = None
            try:
                system_info = await self.local_meural.send_get_system()
                fields = self._parse_system_fields(system_info)
                system_backlight = system_info.get("backlight")
            except LOCAL_REQUEST_ERRORS:
                pass

            backlight = await self._async_get_backlight(
                system_backlight, cached_backlight
            )

            self._mark_local_update_successful()
            return {
                "sleeping": False,
                "galleries": sorted(galleries, key=lambda i: i["name"]),
                "gallery_status": gallery_status,
                "backlight": backlight,
                **fields,
            }

        except LocalCommandError as err:
            # The Canvas is reachable but answered a status request with
            # "fail". Keep it available with its last known data; it is not a
            # connection problem. Reported once until an update succeeds.
            if not self._unexpected_error_logged:
                self._unexpected_error_logged = True
                _LOGGER.warning(
                    "Meural device %s: Status request was rejected, keeping "
                    "last known state: %s",
                    self.device.get("alias", self.device_id),
                    err,
                )
            return self._cached_data()
        except LOCAL_REQUEST_ERRORS as err:
            # Network or connection error - preserve last known sleeping state to avoid
            # flickering between STATE_PLAYING and STATE_OFF on transient failures.
            # DeviceTurnedOff (ClientConnectorError) is also transient - the local web
            # server remains running during Meural sleep mode, so this only means the
            # device temporarily dropped off the network, not that it is genuinely sleeping.
            return self._cached_data_after_connection_failure(err)
        except Exception as err:  # pylint: disable=broad-except
            # Unexpected error. Log the traceback once, not on every 10s poll.
            if not self._unexpected_error_logged:
                self._unexpected_error_logged = True
                _LOGGER.exception(
                    "Unexpected error updating Meural local device %s",
                    self.device.get("alias", self.device_id),
                )
            # Treat it like an unreachable Canvas: cached data for a couple of
            # polls, then unavailable. Reporting success would show stale state
            # as current for as long as the error lasts.
            return self._cached_data_after_connection_failure(err)


@dataclass
class MeuralData:
    """Runtime objects of one Meural account (config entry)."""

    meural: PyMeural
    cloud_coordinator: CloudDataUpdateCoordinator
    local_coordinators: dict[str, LocalDataUpdateCoordinator]


type MeuralConfigEntry = ConfigEntry[MeuralData]
