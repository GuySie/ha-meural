"""Run the integration inside Home Assistant against a fake Canvas."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er


async def test_setup_creates_named_entities(hass, entry) -> None:
    assert entry.state is ConfigEntryState.LOADED

    player = hass.states.get("media_player.hallway_canvas")
    assert player is not None
    assert player.name == "Hallway Canvas"
    assert player.state != "unavailable"

    light = hass.states.get("light.hallway_canvas_backlight")
    assert light is not None
    assert light.name == "Hallway Canvas Backlight"
    assert light.state == "on"

    lux = hass.states.get("sensor.hallway_canvas_ambient_light")
    assert float(lux.state) == 42
    assert lux.name == "Hallway Canvas Ambient Light"

    player_entry = er.async_get(hass).async_get("media_player.hallway_canvas")
    device = dr.async_get(hass).async_get(player_entry.device_id)
    assert ("meural", "product-key-7") in device.identifiers
    assert device.name == "Hallway Canvas"
    assert device.manufacturer == "NETGEAR"
    assert device.sw_version == "2.3.5"

    entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    assert {e.device_id for e in entities} == {device.id}
    assert all(e.has_entity_name for e in entities)


async def test_source_list_includes_cloud_only_playlists(hass, entry) -> None:
    player = hass.states.get("media_player.hallway_canvas")

    assert player.attributes["source"] == "Favourites"
    assert set(player.attributes["source_list"]) == {"Favourites", "Cloud Only"}


async def test_turn_off_and_on_reach_the_canvas(hass, entry, canvas) -> None:
    await hass.services.async_call(
        "media_player",
        "turn_off",
        {"entity_id": "media_player.hallway_canvas"},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert canvas["commands"] == ["suspend"]
    assert hass.states.get("media_player.hallway_canvas").state == "off"
    assert hass.states.get("light.hallway_canvas_backlight").state == "off"

    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": "light.hallway_canvas_backlight"},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert canvas["commands"] == ["suspend", "resume"]
    assert hass.states.get("media_player.hallway_canvas").state != "off"


async def test_pause_updates_every_entity_of_the_canvas(
    hass, entry, meural_api
) -> None:
    await hass.services.async_call(
        "media_player",
        "media_pause",
        {"entity_id": "media_player.hallway_canvas"},
        blocking=True,
    )
    await hass.async_block_till_done()

    meural_api["update_device"].assert_awaited_once_with("7", {"imageDuration": 0})
    assert hass.states.get("media_player.hallway_canvas").state == "paused"


async def test_diagnostics_hide_credentials_and_identifiers(hass, entry) -> None:
    from custom_components.meural.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    text = str(await async_get_config_entry_diagnostics(hass, entry))

    for secret in (
        "access-token",
        "refresh-token",
        "user@example.com",
        "192.0.2.10",
        "product-key-7",
        "SERIAL7",
        "00000000-0000-4000-8000-000000000000",
        "Favourites",
    ):
        assert secret not in text
    assert "Canvas II" in text


async def test_unload_and_reload(hass, entry) -> None:
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert hass.states.get("media_player.hallway_canvas").state == "unavailable"

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


async def test_upgrade_keeps_existing_entity_ids(hass, meural_api) -> None:
    """Entities registered before the naming change keep their entity IDs."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    config_entry = MockConfigEntry(
        domain="meural",
        unique_id="user@example.com",
        data={
            "email": "user@example.com",
            "token": "access-token",
            "refresh_token": "refresh-token",
            "expires_at": 4102444800.0,
            "trust_id": "00000000-0000-4000-8000-000000000000",
        },
    )
    config_entry.add_to_hass(hass)
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "light",
        "meural",
        "7_backlight",
        suggested_object_id="my_old_backlight_id",
        config_entry=config_entry,
        original_name="Hallway Canvas Backlight",
    )
    registry.async_get_or_create(
        "media_player",
        "meural",
        "product-key-7",
        suggested_object_id="my_old_player_id",
        config_entry=config_entry,
        original_name="Hallway Canvas",
    )

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    light = hass.states.get("light.my_old_backlight_id")
    assert light is not None
    assert light.name == "Hallway Canvas Backlight"
    player = hass.states.get("media_player.my_old_player_id")
    assert player is not None
    assert player.name == "Hallway Canvas"
    assert hass.states.get("light.hallway_canvas_backlight") is None
