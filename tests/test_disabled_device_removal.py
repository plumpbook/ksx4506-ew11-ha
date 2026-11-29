import asyncio
from types import SimpleNamespace as NS

import pytest

from ._integration_loader import load_integration_module
from .ha_stubs import install_homeassistant_stubs


@pytest.fixture
def context():
    install_homeassistant_stubs()
    integration = load_integration_module("__init__")
    devices = {"361F_climate": NS(state={"zones": [{"channel": 1}, {"channel": 2}]}),
               "369F_climate": NS(state={})}
    entry = NS(entry_id="entry")
    hass = NS(data={integration.DOMAIN: {"entry": NS(registry=NS(devices=devices))}})

    def remove(key, *, disabled="user", owners=("entry",), domain=integration.DOMAIN, ids=None):
        device = NS(disabled_by=disabled, config_entries=set(owners),
                    identifiers={(domain, key)} if ids is None else ids)
        return asyncio.run(integration.async_remove_config_entry_device(hass, entry, device))

    return remove, devices


@pytest.mark.parametrize("key,kwargs", [
    ("369F_climate", {"disabled": None}), ("369F_climate", {"disabled": "integration"}),
    ("369F_climate", {"owners": ("other",)}), ("369F_climate", {"owners": ("entry","other")}),
    ("entry", {}), ("369F_climate", {"domain": "unrelated"}), ("369F_climate", {"ids": set()}),
])
def test_refuse_without_modifying_runtime(context, key, kwargs):
    remove, devices = context
    assert not remove(key, **kwargs)
    assert len(devices) == 2


def test_remove_only_disabled_identity_and_leave_other_zones(context):
    remove, devices = context
    assert remove("361F_climate_ch2")
    assert devices["361F_climate"].state["zones"] == [{"channel": 1}]
    assert remove("361F_climate_ch1")
    assert list(devices) == ["369F_climate"]
    assert remove("369F_climate")
    assert not devices
    assert remove("362F_climate_ch1")  # HA registry only, not heard this run.
