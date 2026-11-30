"""Verify device removal cascades to its entities in real HA, without a bridge."""
import asyncio
from tempfile import TemporaryDirectory
from types import MappingProxyType

from homeassistant.config_entries import ConfigEntries, ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components.ksx4506_ew11 import DOMAIN, async_remove_config_entry_device


async def main():
    with TemporaryDirectory() as directory:
        hass = HomeAssistant(directory)
        hass.config_entries = ConfigEntries(hass, {})
        entry = ConfigEntry(domain=DOMAIN, title="Test bridge", data={}, options={},
                            source="user", version=1, minor_version=1, unique_id="test",
                            discovery_keys=MappingProxyType({}), subentries_data=None)
        hass.config_entries._entries[entry.entry_id] = entry
        await dr.async_load(hass)
        await er.async_load(hass)
        devices, entities = dr.async_get(hass), er.async_get(hass)
        members = []
        for address in ("361F", "362F"):
            key = address + "_climate_ch1"
            d = devices.async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, key)})
            e = entities.async_get_or_create("climate", DOMAIN, key, config_entry=entry, device_id=d.id)
            members.append((d, e))
        active, keep = members[0]
        old, drop = members[1]
        assert not await async_remove_config_entry_device(hass, entry, active)
        old = devices.async_update_device(old.id, disabled_by=dr.DeviceEntryDisabler.USER)
        assert old is not None
        assert await async_remove_config_entry_device(hass, entry, old)
        devices.async_remove_device(old.id)
        await hass.async_block_till_done()
        assert devices.async_get(old.id) is None and entities.async_get(drop.entity_id) is None
        assert devices.async_get(active.id) and entities.async_get(keep.entity_id)
        print("PASS: disabled device and its entity removed; active sibling retained")


if __name__ == "__main__":
    asyncio.run(main())
