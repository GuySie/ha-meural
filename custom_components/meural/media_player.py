from __future__ import annotations

import logging
import asyncio
import random
import time
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.components.media_player import MediaPlayerEntity
from homeassistant.components import media_source
from homeassistant.components.media_player import (
    BrowseError,
    BrowseMedia,
    async_process_play_media_url,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_platform
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.components.media_player import MediaClass, MediaType

from homeassistant.const import (
    STATE_PLAYING,
    STATE_PAUSED,
    STATE_OFF,
)

from homeassistant.components.media_player.const import (
    MediaPlayerEntityFeature
)

from .const import DOMAIN, SD_CARD_FOLDER_MAX_ID
from .coordinator import (
    CloudDataUpdateCoordinator,
    LocalDataUpdateCoordinator,
    MeuralConfigEntry,
)
from .entity import meural_command
from .netgear_auth import MeuralAuthError

_LOGGER = logging.getLogger(__name__)

# Send one command at a time; the Canvas's web server handles
# concurrent requests poorly. Polling is done by the coordinators.
PARALLEL_UPDATES = 1

SUPPORTED_IMAGE_TYPES = ("image/jpg", "image/png", "image/jpeg")

# After a failed artwork-metadata lookup, wait this long before asking the cloud
# for the same item again, instead of retrying on every 10s local poll.
ITEM_FETCH_RETRY_DELAY = 60

MEURAL_SUPPORT = (
    MediaPlayerEntityFeature.BROWSE_MEDIA
    | MediaPlayerEntityFeature.SELECT_SOURCE
    | MediaPlayerEntityFeature.NEXT_TRACK
    | MediaPlayerEntityFeature.PAUSE
    | MediaPlayerEntityFeature.PLAY
    | MediaPlayerEntityFeature.PLAY_MEDIA
    | MediaPlayerEntityFeature.PREVIOUS_TRACK
    | MediaPlayerEntityFeature.SHUFFLE_SET
    | MediaPlayerEntityFeature.TURN_OFF
    | MediaPlayerEntityFeature.TURN_ON
)

async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: MeuralConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Meural media player entities."""
    entry_data = config_entry.runtime_data
    meural = entry_data.meural
    cloud_coordinator: CloudDataUpdateCoordinator = entry_data.cloud_coordinator
    local_coordinators: dict[str, LocalDataUpdateCoordinator] = entry_data.local_coordinators

    # Get devices from cloud coordinator data
    devices = list(cloud_coordinator.data["devices"].values())

    entities = []
    for device in devices:
        _LOGGER.info("Adding Meural device %s", device['alias'])
        local_coordinator = local_coordinators[str(device["id"])]
        entities.append(
            MeuralEntity(
                meural,
                cloud_coordinator,
                local_coordinator,
                device,
            )
        )

    async_add_entities(entities)

    platform = entity_platform.current_platform.get()

    platform.async_register_entity_service(
        "set_brightness",
        {
            vol.Required("brightness"): vol.All(
                vol.Coerce(int),
                vol.Range(min=0, max=100)
            )
        },
        "async_set_brightness",
    )

    platform.async_register_entity_service(
        "preview_image",
        {
            vol.Required("content_url"): str,
            vol.Required("content_type"): str,
        },
        "async_preview_image",
    )

    platform.async_register_entity_service(
        "reset_brightness",
        {},
        "async_reset_brightness",
    )

    platform.async_register_entity_service(
        "toggle_informationcard",
        {},
        "async_toggle_informationcard",
    )

    platform.async_register_entity_service(
        "set_device_option",
        {
            vol.Optional("orientation"): str,
            vol.Optional("orientationMatch"): bool,
            vol.Optional("alsEnabled"): bool,
            vol.Optional("alsSensitivity"): vol.All(
                vol.Coerce(int),
                vol.Range(min=0, max=100)
            ),
            vol.Optional("goesDark"): bool,
            vol.Optional("imageShuffle"): bool,
            vol.Optional("imageDuration"): vol.All(
                vol.Coerce(int),
                vol.Range(min=0, max=86400)
            ),
            vol.Optional("previewDuration"): vol.All(
                vol.Coerce(int),
                vol.Range(min=0, max=86400)
            ),
            vol.Optional("overlayDuration"): vol.All(
                vol.Coerce(int),
                vol.Range(min=0, max=86400)
            ),
            vol.Optional("gestureFeedback"): bool,
            vol.Optional("gestureFeedbackHelp"): bool,
            vol.Optional("gestureFlip"): bool,
            vol.Optional("backgroundColor"): str,
            vol.Optional("fillMode"): str,
            vol.Optional("schedulerEnabled"): bool,
            vol.Optional("galleryRotation"): bool
        },
        "async_set_device_option",
    )

    platform.async_register_entity_service(
        "synchronize",
        {},
        "async_synchronize",
    )

    platform.async_register_entity_service(
        "play_random_playlist",
        {},
        "async_play_random_playlist",
    )

    platform.async_register_entity_service(
        "load_playlist",
        {
            vol.Optional("gallery_id"): vol.Coerce(int),
            vol.Optional("gallery_name"): str,
        },
        "async_load_playlist",
    )

class _PauseData(ExtraStoredData):
    """The image duration a paused Canvas returns to on "play"."""

    def __init__(self, pause_duration: int) -> None:
        self.pause_duration = pause_duration

    def as_dict(self) -> dict[str, Any]:
        """Return the data to store."""
        return {"pause_duration": self.pause_duration}


class MeuralEntity(
    CoordinatorEntity[CloudDataUpdateCoordinator], MediaPlayerEntity, RestoreEntity
):
    """Representation of a Meural entity."""

    def __init__(
        self,
        meural,
        cloud_coordinator: CloudDataUpdateCoordinator,
        local_coordinator: LocalDataUpdateCoordinator,
        device: dict[str, Any],
    ) -> None:
        """Initialize the Meural entity."""
        super().__init__(cloud_coordinator)

        self.meural = meural
        self.cloud_coordinator = cloud_coordinator
        self.local_coordinator = local_coordinator
        self._meural_device = device
        self._current_item: dict[str, Any] = {}
        self._pause_duration = 0
        self._last_fetched_item_id: int | None = None
        self._item_fetch_retry_at = 0.0
        self._item_fetch_failed_id: int | None = None
        self._last_gsensor: str | None = None
        # Fallback thumbnails for playlists the cloud lists without a cover,
        # keyed by gallery ID, so the media browser looks each one up once.
        self._gallery_thumbnails: dict[str, str] = {}
        self._gallery_thumbnails_stamp = 0.0

    @property
    def meural_device_id(self) -> str:
        """Return the device ID."""
        return str(self._meural_device["id"])

    @property
    def meural_device_name(self) -> str:
        """Return the device name."""
        return self._meural_device["name"]

    @property
    def local_meural(self):
        """Return the LocalMeural instance from coordinator."""
        return self.local_coordinator.local_meural

    async def async_added_to_hass(self) -> None:
        """Run when entity is added to hass."""
        await super().async_added_to_hass()

        # Listen to local coordinator updates for as long as the entity exists.
        # (Which Canvases the cloud coordinator tracks is owned by the
        # integration setup in __init__.py, not by this entity: disabling the
        # media player must not stop sleep and IP tracking for the Canvas's
        # other entities.)
        self.async_on_remove(
            self.local_coordinator.async_add_listener(
                self._handle_local_coordinator_update
            )
        )

        # Get device info from cloud coordinator
        device_id = self.meural_device_id
        if device_id in self.cloud_coordinator.data["devices"]:
            self._meural_device = self.cloud_coordinator.data["devices"][device_id]
            self._pause_duration = self._meural_device.get("imageDuration", 0)
            if not self._pause_duration:
                # Paused across a restart: bring back the duration that was
                # active before the pause, so "play" restores it.
                if (last := await self.async_get_last_extra_data()) is not None:
                    try:
                        self._pause_duration = int(
                            last.as_dict().get("pause_duration") or 0
                        )
                    except (TypeError, ValueError):
                        self._pause_duration = 0
            _LOGGER.info("Meural device %s: Setup completed", self._alias)

        # Fetch initial current item if needed
        await self._fetch_current_item_if_needed()

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Opt in to in-place entity_id changes (Home Assistant 2026.11+).

        Nothing here is keyed on the entity's own entity_id, so there is
        nothing to update. Without this override, Home Assistant removes and
        re-adds the entity on a rename because it implements
        async_added_to_hass; that fallback goes away in 2027.11.
        """
        super().async_entity_id_changed(old_entity_id)

    async def _fetch_current_item_if_needed(self) -> None:
        """Fetch current item information if not an SD-card folder."""
        if not self.local_coordinator.data:
            return

        gallery_status = self.local_coordinator.data.get("gallery_status", {})
        if not gallery_status:
            return

        try:
            current_gallery = int(gallery_status.get("current_gallery") or 0)
            current_item_id = int(gallery_status.get("current_item") or 0)
        except (TypeError, ValueError):
            return

        if current_gallery <= SD_CARD_FOLDER_MAX_ID:
            # Local SD-card folder: the cloud has no metadata for its items.
            self._current_item = {}
            self._last_fetched_item_id = None
            return

        # Only fetch if the item changed, to avoid unnecessary cloud API calls.
        if not current_item_id or current_item_id == self._last_fetched_item_id:
            return
        if (
            current_item_id == self._item_fetch_failed_id
            and time.monotonic() < self._item_fetch_retry_at
        ):
            # Only the item whose lookup failed waits; a different item (the
            # user pressed next) is looked up right away.
            return

        try:
            _LOGGER.debug(
                "Meural device %s: Fetching cloud data for item %s to update thumbnail",
                self._alias,
                current_item_id,
            )
            self._current_item = await self.meural.get_item(current_item_id)
            self._last_fetched_item_id = current_item_id
            self._item_fetch_retry_at = 0.0
            self._item_fetch_failed_id = None
            # Update UI with new thumbnail
            self.async_write_ha_state()
        except (
            aiohttp.ClientError,
            asyncio.TimeoutError,
            KeyError,
            # Covers InvalidAuth, CannotConnect and AuthenticationBlocked (the
            # last one is what an authentication backoff raises).
            MeuralAuthError,
        ) as err:
            # Warn once per outage, then stay quiet until a fetch succeeds.
            log = (
                _LOGGER.debug
                if self._item_fetch_failed_id is not None
                else _LOGGER.warning
            )
            log(
                "Meural device %s: Error getting current item information: %s",
                self._alias,
                err,
            )
            self._current_item = {}
            # Retry later, not on every local poll.
            self._last_fetched_item_id = None
            self._item_fetch_failed_id = current_item_id
            self._item_fetch_retry_at = time.monotonic() + ITEM_FETCH_RETRY_DELAY

    @property
    def extra_restore_state_data(self) -> ExtraStoredData:
        """Persist the image duration to return to after a pause."""
        return _PauseData(self._pause_duration)

    def _create_background_task(self, coro: Any, name: str) -> None:
        """Run a coroutine as a task that is cancelled when the entry unloads."""
        self.cloud_coordinator.entry.async_create_background_task(
            self.hass, coro, name
        )

    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the cloud coordinator."""
        device_id = self.meural_device_id
        if device_id in self.coordinator.data["devices"]:
            self._meural_device = self.coordinator.data["devices"][device_id]

            # Update local coordinator's device reference
            self.local_coordinator.update_device(self._meural_device)

        self.async_write_ha_state()

    def _handle_local_coordinator_update(self) -> None:
        """Handle updated data from the local coordinator."""
        # Notify cloud coordinator that sleep state may have changed
        self.cloud_coordinator.notify_sleep_state_changed()

        if self.local_coordinator.data:
            # Detect physical rotation via gsensor when orientationMatch is enabled.
            # gallery_status.current_item does not update on orientationMatch switches,
            # so we use gsensor changes as the trigger to clear stale item metadata.
            gsensor = self.local_coordinator.data.get("gsensor")
            if (
                gsensor is not None
                and self._last_gsensor is not None
                and gsensor != self._last_gsensor
                and self._meural_device.get("orientationMatch")
            ):
                _LOGGER.debug(
                    "Meural device %s: gsensor changed from %s to %s with orientationMatch enabled, reloading gallery to force item update",
                    self._alias,
                    self._last_gsensor,
                    gsensor,
                )
                self._current_item = {}
                self._last_fetched_item_id = None
                self._create_background_task(
                    self._reload_gallery_on_orientation_change(),
                    "meural reload gallery after rotation",
                )
            else:
                # When local data updates, fetch current item if it changed
                gallery_status = self.local_coordinator.data.get("gallery_status", {})
                if gallery_status:
                    # Schedule fetching current item in the background
                    self._create_background_task(
                        self._fetch_current_item_if_needed(),
                        "meural fetch current item",
                    )
            if gsensor is not None:
                self._last_gsensor = gsensor

        self.async_write_ha_state()


    # The media player is the Canvas's main entity: it carries the device name.
    _attr_has_entity_name = True
    _attr_name = None

    @property
    def _alias(self) -> str:
        """Name of the Canvas as set in the Meural account, for logs and errors."""
        return self._meural_device.get("alias") or self.meural_device_id

    @property
    def unique_id(self) -> str:
        """Unique ID of the device."""
        return self._meural_device["productKey"]

    @property
    def device_info(self) -> dict[str, Any]:
        """Return device information."""
        return {
            "identifiers": {
                (DOMAIN, self.unique_id)
            },
            "name": self._alias,
            "manufacturer": "NETGEAR",
            "model": (self._meural_device.get("frameModel") or {}).get("name"),
            "sw_version": (self.local_coordinator.data or {}).get("version") or self._meural_device.get("version"),
            "configuration_url": (
                f"http://{local_ip}/remote/"
                if (local_ip := self._meural_device.get("localIp"))
                else None
            ),
        }

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        # Availability follows the local connection only. Power, navigation and
        # playlist selection work through the Canvas itself, so a Meural cloud
        # outage or a NETGEAR sign-in block must not make the player unusable;
        # cloud-backed actions report their own error while the cloud is down.
        return self.local_coordinator.last_update_success

    @property
    def state(self) -> str:
        """Return the state of the entity."""
        if self.local_coordinator.sleeping:
            return STATE_OFF
        elif self._meural_device.get("imageDuration", 0) == 0:
            return STATE_PAUSED
        return STATE_PLAYING

    @property
    def source(self) -> str | None:
        """Name of the current playlist."""
        if not self.local_coordinator.data:
            return None
        gallery_status = self.local_coordinator.data.get("gallery_status", {})
        return gallery_status.get("current_gallery_name")

    @property
    def supported_features(self) -> int:
        """Flag media player features that are supported."""
        return MEURAL_SUPPORT

    def _cloud_galleries(self) -> list[dict]:
        """Return this device's and the account's cloud galleries, deduplicated."""
        if not self.cloud_coordinator.data:
            return []

        device_galleries = self.cloud_coordinator.data.get("device_galleries", {}).get(self.meural_device_id, [])
        user_galleries = self.cloud_coordinator.data.get("user_galleries", [])

        seen_ids: set[int] = set()
        remote_galleries: list[dict] = []
        for g in device_galleries + user_galleries:
            if g["id"] not in seen_ids:
                seen_ids.add(g["id"])
                remote_galleries.append(g)
        return remote_galleries

    def _cloud_only_galleries(self) -> list[dict]:
        """Return cloud galleries not yet loaded on this device."""
        if not self.cloud_coordinator.data or not self.local_coordinator.data:
            return []

        local_ids = {int(g["id"]) for g in self.local_coordinator.data.get("galleries", [])}
        return [g for g in self._cloud_galleries() if g["id"] not in local_ids]

    @property
    def source_list(self) -> list[str]:
        """List of available playlists."""
        result = []
        if self.local_coordinator.data:
            result = [g["name"] for g in self.local_coordinator.data.get("galleries", [])]
        result += [g["name"] for g in self._cloud_only_galleries()]
        return result

    @property
    def media_content_id(self) -> int | None:
        """Return the content ID of current playing media."""
        if not self.local_coordinator.data:
            return None
        gallery_status = self.local_coordinator.data.get("gallery_status", {})
        try:
            return int(gallery_status.get("current_item"))
        except (TypeError, ValueError):
            return None

    @property
    def media_content_type(self):
        """Return the content type of current playing media."""
        return MediaType.IMAGE

    @property
    def media_summary(self):
        """Return the summary of current playing media."""
        return self._current_item.get("description")

    @property
    def media_title(self):
        """Return the title of current playing media."""
        return self._current_item.get("name")

    @property
    def media_artist(self):
        """Artist of current playing media. Replaced with artist name and the artwork year."""
        if not self._current_item:
            return None
        artist = self._current_item.get("artistName") or self._current_item.get("author")
        year = self._current_item.get("year")
        if artist and year:
            return f"{artist}, {year}"
        if artist:
            return str(artist)
        if year:
            return f"Unknown, {year}"
        return None

    @property
    def media_image_url(self):
        """Image url of current playing media."""
        return self._current_item.get("image")

    @property
    def media_image_remotely_accessible(self) -> bool:
        """If the image url is remotely accessible."""
        return True

    @property
    def shuffle(self):
        """Boolean if shuffling is enabled."""
        return self._meural_device.get("imageShuffle")

    @meural_command
    async def async_set_device_option(
        self,
        orientation=None,
        orientationMatch=None,
        alsEnabled=None,
        alsSensitivity=None,
        goesDark=None,
        imageShuffle=None,
        imageDuration=None,
        previewDuration=None,
        overlayDuration=None,
        gestureFeedback=None,
        gestureFeedbackHelp=None,
        gestureFlip=None,
        backgroundColor=None,
        fillMode=None,
        schedulerEnabled=None,
        galleryRotation=None):
        """Set the configuration options on the Meural server."""
        params = {}
        if orientation is not None:
            params["orientation"] = orientation
        if orientationMatch is not None:
            params["orientationMatch"] = orientationMatch
        if alsEnabled is not None:
            params["alsEnabled"] = alsEnabled
        if alsSensitivity is not None:
            params["alsSensitivity"] = alsSensitivity
        if goesDark is not None:
            params["goesDark"] = goesDark
        if imageShuffle is not None:
            params["imageShuffle"] = imageShuffle
        if imageDuration is not None:
            params["imageDuration"] = imageDuration
        if previewDuration is not None:
            params["previewDuration"] = previewDuration
        if overlayDuration is not None:
            params["overlayDuration"] = overlayDuration
        if gestureFeedback is not None:
            params["gestureFeedback"] = gestureFeedback
        if gestureFeedbackHelp is not None:
            params["gestureFeedbackHelp"] = gestureFeedbackHelp
        if gestureFlip is not None:
            params["gestureFlip"] = gestureFlip
        if backgroundColor is not None:
            params["backgroundColor"] = backgroundColor
        if fillMode is not None:
            params["fillMode"] = fillMode
        if schedulerEnabled is not None:
            params["schedulerEnabled"] = schedulerEnabled
        if galleryRotation is not None:
            params["galleryRotation"] = galleryRotation
        if not params:
            raise ServiceValidationError("No device option was given to change")
        _LOGGER.debug("Meural device %s: Setting options on Meural server: %s", self._alias, sorted(params))
        await self.cloud_coordinator.async_apply_device_settings(
            self.meural_device_id, params
        )

    @meural_command
    async def async_set_brightness(self, brightness):
        """Change backlight brightness setting."""
        await self.local_meural.send_control_backlight(brightness)

    @meural_command
    async def async_reset_brightness(self):
        """Automatically adjust backlight to room's lighting according to ambient light sensor."""
        await self.local_meural.send_als_calibrate_off()

    @meural_command
    async def async_toggle_informationcard(self):
        """Toggle display of the information card."""
        await self.local_meural.send_key_up()

    @meural_command
    async def async_synchronize(self):
        """Synchronize device with Meural server."""
        _LOGGER.info("Meural device %s: Synchronizing with Meural server", self._alias)
        await self.meural.sync_device(self.meural_device_id)
        await self.cloud_coordinator.async_refresh_galleries()

    @meural_command
    async def async_play_random_playlist(self):
        """Pick a random gallery from all available galleries and play it."""
        if not self.local_coordinator.data:
            raise HomeAssistantError(
                f"No data from {self._alias} yet, so no playlist can be picked"
            )

        galleries = self.local_coordinator.data.get("galleries", [])
        if not galleries:
            raise HomeAssistantError(f"{self._alias} has no playlists loaded")

        gallery_status = self.local_coordinator.data.get("gallery_status", {})
        current_gallery_id = str(gallery_status.get("current_gallery", ""))

        candidate_galleries = [g for g in galleries if str(g["id"]) != current_gallery_id]
        if not candidate_galleries:
            # Only one gallery available; play it regardless
            candidate_galleries = galleries

        gallery = random.choice(candidate_galleries)
        _LOGGER.info(
            "Meural device %s: Play random playlist. Playing random gallery %s, ID %s",
            self._alias,
            gallery["name"],
            gallery["id"],
        )
        await self.local_meural.send_change_gallery(gallery["id"])
        await self._refresh_after_user_action()

    @meural_command
    async def async_load_playlist(self, gallery_id=None, gallery_name=None):
        """Load the latest cloud version of a gallery onto the device."""
        if gallery_id is None and gallery_name is None:
            raise ServiceValidationError("Provide either gallery_id or gallery_name")

        resolved_id = gallery_id

        if resolved_id is None:
            # Look up by name in cloud coordinator data
            all_galleries = self._cloud_galleries()
            match = next((g for g in all_galleries if g["name"] == gallery_name), None)
            if match is None:
                _LOGGER.debug(
                    "Meural device %s: Load playlist. Gallery '%s' not found in cloud data. Available galleries: %s",
                    self._alias,
                    gallery_name,
                    [g["name"] for g in all_galleries],
                )
                raise ServiceValidationError(
                    f"Playlist '{gallery_name}' was not found in the Meural account"
                )
            resolved_id = match["id"]

        _LOGGER.info(
            "Meural device %s: Load playlist. Loading gallery ID %s from cloud",
            self._alias,
            resolved_id,
        )
        await self.meural.device_load_gallery(self.meural_device_id, resolved_id)
        await self._refresh_after_user_action()

    async def _refresh_after_user_action(self) -> None:
        """Refresh coordinator data immediately after user action to update thumbnail."""
        # Give device a moment to process the command
        await asyncio.sleep(0.5)

        # Force immediate refresh for user-initiated actions (bypasses throttling)
        # This will automatically trigger _fetch_current_item_if_needed() via the coordinator update listener
        await self.local_coordinator.async_refresh()

    async def _reload_gallery_on_orientation_change(self) -> None:
        """Reload the current gallery after an orientationMatch rotation to force item update.

        When the device physically rotates with orientationMatch enabled, it switches to an
        orientation-appropriate item internally but gallery_status.current_item never updates
        via the local API until the gallery naturally advances. Reloading the same gallery
        forces the device to report the correct current_item.
        """
        if not self.local_coordinator.data:
            return
        gallery_status = self.local_coordinator.data.get("gallery_status", {})
        current_gallery_id = gallery_status.get("current_gallery")
        try:
            if int(current_gallery_id or 0) <= SD_CARD_FOLDER_MAX_ID:
                return
        except (TypeError, ValueError):
            return
        _LOGGER.debug(
            "Meural device %s: Reloading gallery %s to force current_item update after orientation change",
            self._alias,
            current_gallery_id,
        )
        try:
            # Wait for the orientation transition to complete before reloading.
            # The transition animation takes several seconds; tune this if the reload
            # still interrupts the transition or takes too long to respond.
            await asyncio.sleep(5.0)
            await self.local_meural.send_change_gallery(current_gallery_id)
            await asyncio.sleep(1.0)
            await self.local_coordinator.async_refresh()
        except (aiohttp.ClientError, asyncio.TimeoutError, HomeAssistantError) as err:
            _LOGGER.warning(
                "Meural device %s: Error reloading gallery after orientation change: %s",
                self._alias,
                err,
            )

    @meural_command
    async def async_select_source(self, source: str) -> None:
        """Select playlist to display."""
        # Try local galleries first
        if self.local_coordinator.data:
            galleries = self.local_coordinator.data.get("galleries", [])
            playlist = next((g["id"] for g in galleries if g["name"] == source), None)
            if playlist is not None:
                _LOGGER.info("Meural device %s: Selecting source. Playing local gallery %s, ID %s", self._alias, source, playlist)
                await self.local_meural.send_change_gallery(playlist)
                await self._refresh_after_user_action()
                return

        # Not on device — load via cloud API
        cloud_gallery = next((g for g in self._cloud_only_galleries() if g["name"] == source), None)
        if cloud_gallery is not None:
            _LOGGER.info("Meural device %s: Selecting source. Gallery %s not on device, loading via cloud API, ID %s", self._alias, source, cloud_gallery["id"])
            await self.meural.device_load_gallery(self.meural_device_id, cloud_gallery["id"])
            await self._refresh_after_user_action()
            return

        raise ServiceValidationError(
            f"Playlist '{source}' was not found on {self._alias} or in the Meural account"
        )

    @meural_command
    async def async_media_previous_track(self) -> None:
        """Send previous image command."""
        if self._meural_device.get("gestureFlip"):
            await self.local_meural.send_key_right()
        else:
            await self.local_meural.send_key_left()
        # Refresh immediately to update thumbnail
        await self._refresh_after_user_action()

    @meural_command
    async def async_media_next_track(self) -> None:
        """Send next image command."""
        if self._meural_device.get("gestureFlip"):
            await self.local_meural.send_key_left()
        else:
            await self.local_meural.send_key_right()
        # Refresh immediately to update thumbnail
        await self._refresh_after_user_action()

    @meural_command
    async def async_turn_on(self):
        """Resume Meural frame display."""
        await self.local_meural.send_key_resume()
        # Optimistically mark as awake for immediate UI feedback.
        # No immediate refresh — the device takes several seconds to wake up and would
        # still report sleeping, overriding this update. The 10s poll will confirm.
        self.local_coordinator.set_sleeping_optimistic(False)

    @meural_command
    async def async_turn_off(self):
        """Suspend Meural frame display."""
        await self.local_meural.send_key_suspend()
        # Optimistically mark as sleeping for immediate UI feedback; refresh confirms.
        self.local_coordinator.set_sleeping_optimistic(True)
        await self._refresh_after_user_action()

    @meural_command
    async def async_media_pause(self):
        """Set duration to 0 (pause), store current duration in pause_duration."""
        # Keep the stored duration when already paused: overwriting it with 0
        # would make the next "play" fall back to the 30-minute default.
        if current_duration := self._meural_device.get("imageDuration"):
            self._pause_duration = current_duration
        _LOGGER.debug("Meural device %s: Pausing player. Setting image duration on Meural server to 0", self._alias)
        await self.cloud_coordinator.async_apply_device_settings(
            self.meural_device_id, {"imageDuration": 0}
        )

    @meural_command
    async def async_media_play(self):
        """Restore duration from pause_duration (play). Use duration 1800 if no pause_duration was stored."""
        duration = self._pause_duration or 1800
        _LOGGER.debug("Meural device %s: Unpause player. Setting image duration on Meural server to %s", self._alias, duration)
        await self.cloud_coordinator.async_apply_device_settings(
            self.meural_device_id, {"imageDuration": duration}
        )

    @meural_command
    async def async_set_shuffle(self, shuffle):
        """Enable/disable shuffling."""
        _LOGGER.debug("Meural device %s: Shuffling player. Setting shuffle on Meural server to %s", self._alias, shuffle)
        await self.cloud_coordinator.async_apply_device_settings(
            self.meural_device_id, {"imageShuffle": shuffle}
        )

    @meural_command
    async def async_play_media(self, media_type, media_id, **kwargs):
        """Play media from media_source."""
        if media_source.is_media_source_id(media_id):
            sourced_media = await media_source.async_resolve_media(
                self.hass, media_id, self.entity_id
            )
            media_type = sourced_media.mime_type
            if media_type not in SUPPORTED_IMAGE_TYPES:
                raise ServiceValidationError(
                    f"{self._alias} can only preview JPG and PNG images, not {media_type}"
                )
            # Turns a relative Home Assistant media path into a signed,
            # absolute URL that this integration can download.
            media_id = async_process_play_media_url(self.hass, sourced_media.url)

            _LOGGER.debug("Meural device %s: Playing media. Media type is %s, previewing image from media source", self._alias, media_type)
            await self.local_meural.send_postcard(media_id, media_type)

        # Play gallery (playlist or album) by ID.
        elif media_type in ['playlist']:
            media_id = str(media_id)
            local_ids = set()
            if self.local_coordinator.data:
                local_ids = {str(g["id"]) for g in self.local_coordinator.data.get("galleries", [])}
            if media_id in local_ids:
                _LOGGER.debug("Meural device %s: Playing media. Media type is %s, playing local gallery %s via local device", self._alias, media_type, media_id)
                await self.local_meural.send_change_gallery(media_id)
            else:
                _LOGGER.debug("Meural device %s: Playing media. Media type is %s, gallery %s not on device, loading via Meural cloud API", self._alias, media_type, media_id)
                await self.meural.device_load_gallery(self.meural_device_id, media_id)
            await self._refresh_after_user_action()

        # Preview image from URL.
        elif media_type in SUPPORTED_IMAGE_TYPES:
            _LOGGER.debug("Meural device %s: Playing media. Media type is %s, previewing image from URL", self._alias, media_type)
            await self.local_meural.send_postcard(media_id, media_type)

        # Play item (artwork) by ID. Play locally if item is in currently displayed gallery. If not, play using Meural server.
        elif media_type in ['item']:
            media_id = str(media_id)
            if not media_id.isdigit():
                raise ServiceValidationError(f"'{media_id}' is not a Meural item ID")
            if not self.local_coordinator.data:
                raise HomeAssistantError(
                    f"No data from {self._alias} yet, so the item cannot be shown"
                )

            gallery_status = self.local_coordinator.data.get("gallery_status", {})
            currentgallery_id = gallery_status.get("current_gallery")
            currentitems = []
            if currentgallery_id:
                currentitems = await self.local_meural.send_get_items_by_gallery(currentgallery_id)
            in_playlist = any(str(g.get("id")) == media_id for g in currentitems)
            if in_playlist:
                _LOGGER.debug("Meural device %s: Playing media. Item %s is in the current gallery, displaying via local device", self._alias, media_id)
                await self.local_meural.send_change_item(media_id)
            else:
                _LOGGER.debug("Meural device %s: Playing media. Item %s is not in current gallery, displaying via Meural server", self._alias, media_id)
                await self.meural.device_load_item(self.meural_device_id, media_id)
            # Refresh immediately to update thumbnail
            await self._refresh_after_user_action()

        # This is an unsupported media type.
        else:
            raise ServiceValidationError(
                f"{self._alias} cannot display media of type '{media_type}'"
            )

    @meural_command
    async def async_preview_image(self, content_url, content_type):
        """Preview image from URL."""
        if content_type not in SUPPORTED_IMAGE_TYPES:
            raise ServiceValidationError(
                f"{self._alias} can only preview JPG and PNG images, not {content_type}"
            )
        _LOGGER.debug("Meural device %s: Previewing image. Media type is %s", self._alias, content_type)
        await self.local_meural.send_postcard(content_url, content_type)

    async def _async_gallery_fallback_thumbnail(self, gallery_id: Any) -> str | None:
        """Return the first item's image for a gallery the cloud lists without a cover.

        Looked up once per gallery and cached; a failure only costs the
        thumbnail, never the whole media browser.
        """
        # Start over whenever gallery data was refreshed (every 30 minutes and
        # after "synchronize"): a playlist's first item may have changed.
        stamp = self.cloud_coordinator.last_gallery_fetch
        if stamp != self._gallery_thumbnails_stamp:
            self._gallery_thumbnails.clear()
            self._gallery_thumbnails_stamp = stamp

        key = str(gallery_id)
        if key in self._gallery_thumbnails:
            return self._gallery_thumbnails[key]
        try:
            album_items = await self.local_meural.send_get_items_by_gallery(gallery_id)
            if not album_items:
                return None
            first_item = await self.meural.get_item(album_items[0]["id"])
            thumb = first_item["image"]
        except (
            aiohttp.ClientError,
            asyncio.TimeoutError,
            KeyError,
            IndexError,
            TypeError,
            HomeAssistantError,
        ) as err:
            _LOGGER.warning(
                "Meural device %s: Browsing media. Could not fetch a thumbnail for gallery %s: %s",
                self._alias,
                gallery_id,
                err,
            )
            return None
        if thumb:
            self._gallery_thumbnails[key] = thumb
        return thumb or None

    async def async_browse_media(self, media_content_type=None, media_content_id=None):
        """Implement the websocket media browsing helper."""
        _LOGGER.debug("Meural device %s: Browsing media. Media_content_type is %s, media_content_id is %s", self._alias, media_content_type, media_content_id)
        if media_content_id in (None, "") and media_content_type in (None, ""):
            response = BrowseMedia(
                title="Meural Canvas",
                media_class=MediaClass.DIRECTORY,
                media_content_id="",
                media_content_type="",
                can_play=False,
                can_expand=True,
                children=[BrowseMedia(
                    title="Media Source",
                    media_class=MediaClass.DIRECTORY,
                    media_content_id="",
                    media_content_type="localmediasource",
                    can_play=False,
                    can_expand=True),
                BrowseMedia(
                    title="Meural Playlists",
                    media_class=MediaClass.DIRECTORY,
                    media_content_id="",
                    media_content_type="meuralplaylists",
                    can_play=False,
                    can_expand=True),
                ]
            )
            return response

        elif media_source.is_media_source_id(media_content_id) or media_content_type=="localmediasource":
            response = await media_source.async_browse_media(
                self.hass,
                media_content_id,
                content_filter=lambda item: item.media_content_type in SUPPORTED_IMAGE_TYPES
            )
            return response

        elif media_content_type=="meuralplaylists":
            response = BrowseMedia(
                title="Meural Playlists",
                media_class=MediaClass.DIRECTORY,
                media_content_id="",
                media_content_type="",
                can_play=False,
                can_expand=True,
                children=[])

            # Get galleries from coordinators
            if not self.local_coordinator.data or not self.cloud_coordinator.data:
                _LOGGER.warning("Meural device %s: Browsing media. Coordinator data not available", self._alias)
                return response

            # Refresh gallery data if stale (lazy load on browser open)
            if self.cloud_coordinator.galleries_stale:
                await self.cloud_coordinator.async_refresh_galleries()

            local_galleries = self.local_coordinator.data.get("galleries", [])
            covers = {
                str(g["id"]): g.get("cover") for g in self._cloud_galleries()
            }

            _LOGGER.debug("Meural device %s: Browsing media. Has %d local galleries, %d remote galleries", self._alias, len(local_galleries), len(covers))

            for g in local_galleries:
                thumb = covers.get(str(g["id"]))
                if thumb is None and (int(g["id"]) > SD_CARD_FOLDER_MAX_ID):
                    thumb = await self._async_gallery_fallback_thumbnail(g["id"])

                response.children.append(BrowseMedia(
                    title=g["name"],
                    media_class=MediaClass.PLAYLIST,
                    media_content_id=str(g["id"]),
                    media_content_type=MediaType.PLAYLIST,
                    can_play=True,
                    can_expand=False,
                    thumbnail=thumb,
                    )
                )

            # Cloud-only galleries (not yet on device)
            for g in self._cloud_only_galleries():
                response.children.append(BrowseMedia(
                    title=g["name"],
                    media_class=MediaClass.PLAYLIST,
                    media_content_id=str(g["id"]),
                    media_content_type=MediaType.PLAYLIST,
                    can_play=True,
                    can_expand=False,
                    thumbnail=g.get("cover"),
                    )
                )
            return response

        else:
            raise BrowseError(
                f"Media not found: {media_content_type} / {media_content_id}"
            )
