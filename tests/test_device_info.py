"""DeviceInfo is a dict up to Home Assistant 2026.10 and a dataclass from 2026.11.

The dict style (`info["x"]`, `info.get("x")`) still works on the dataclass with a warning, until 2027.12.
These tests run with both kinds, whatever Home Assistant version is installed.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.zendure_ha import entity as entity_module
from custom_components.zendure_ha import manager as manager_module
from custom_components.zendure_ha.const import DOMAIN
from custom_components.zendure_ha.device import ZendureBattery, ZendureDevice, ZendureLegacy
from custom_components.zendure_ha.diagnostics import _device as device_diagnostics
from custom_components.zendure_ha.entity import EntityDevice, info_get, info_set
from custom_components.zendure_ha.manager import ZendureManager
from custom_components.zendure_ha.sensor import ZendureCalcSensor
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant.common import MockConfigEntry

COMPONENT = Path(entity_module.__file__).parent


class _Undefined:
    """A field that is not set: not None, and not iterable."""


class _StrictInfo:
    """The DeviceInfo of Home Assistant 2027.12: attributes only, no dict access."""

    __slots__ = ("connections", "hw_version", "identifiers", "manufacturer", "model", "model_id", "name", "serial_number", "sw_version", "via_device", "via_device_id")

    def __init__(self, **fields: Any) -> None:
        for name in self.__slots__:
            setattr(self, name, fields.get(name, _Undefined))

    def as_dict(self) -> dict[str, Any]:
        return {name: value for name in self.__slots__ if (value := getattr(self, name)) is not _Undefined}


@pytest.fixture(params=[dict, _StrictInfo, None], ids=["dict", "attributes_only", "installed"])
def info_type(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Build the devices with a dict, with a class without dict access, and with the installed DeviceInfo."""
    if request.param is not None:
        monkeypatch.setattr(entity_module, "DeviceInfo", request.param)
    return entity_module.DeviceInfo


def test_set_and_get(info_type: Any) -> None:
    info = info_type(name="L1")
    assert info_get(info, "name") == "L1"
    assert info_get(info, "connections") is None  # not set: None, not Undefined
    assert info_get(info, "model", "?") == "?"
    info_set(info, "sw_version", "1.0")
    assert info_get(info, "sw_version") == "1.0"


async def test_device_and_battery_fields(hass, info_type: Any) -> None:  # noqa: ANN001, ARG001
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    registered = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, "SN1")}, connections={("bluetooth", "aa:bb")})

    device = EntityDevice(hass, "dev1", "L1", "SolarFlow 2400 AC", "id", "SN1")
    assert info_get(device.attr_device_info, "hw_version") == "dev1"
    assert info_get(device.attr_device_info, "serial_number") == "SN1"
    assert info_get(device.attr_device_info, "connections") == registered.connections
    assert info_get(device.attr_device_info, "via_device_id") is None

    battery = ZendureBattery(hass, "CO4HTEST12345", device)
    assert info_get(battery.attr_device_info, "serial_number") == "CO4HTEST12345"
    assert info_get(battery.attr_device_info, "hw_version") is None
    if hasattr(dr.async_get(hass), "async_get_device_by_identifier"):
        assert info_get(battery.attr_device_info, "via_device_id") == registered.id
    else:
        assert info_get(battery.attr_device_info, "via_device") == (DOMAIN, "SN1")


def test_ble_mac(info_type: Any) -> None:
    device = SimpleNamespace(attr_device_info=info_type(name="L1"))
    assert ZendureDevice.bleMac.fget(device) is None  # connections not set
    info_set(device.attr_device_info, "connections", {("mac", "11:22"), ("bluetooth", "aa:bb")})
    assert ZendureDevice.bleMac.fget(device) == "aa:bb"


async def test_bluetooth_address_is_linked(hass, info_type: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001
    """An error here would be swallowed (`except Exception: continue`) and the address silently not linked."""
    device = ZendureLegacy.__new__(ZendureLegacy)
    device.attr_device_info = info_type(name="Hub")
    device.snNumber = "HO1TEST12345"
    device.name = "Hub"
    device.kWh = 0
    found = SimpleNamespace(manufacturer_data={1: b"TEST12345\x00"}, address="aa:bb")
    monkeypatch.setattr(manager_module.bluetooth, "async_discovered_service_info", lambda *_: [found])
    manager = SimpleNamespace(
        hass=None, devices=[device], update_count=0, totalKwh=SimpleNamespace(update_value=lambda _: None), _check_mqtt=lambda: None, _search_lost_devices=lambda: None
    )  # fmt: skip
    await ZendureManager._async_update_data(manager)
    assert device.bleMac == "aa:bb"


def test_version_is_only_updated_when_it_changed(info_type: Any) -> None:
    updates: list[str] = []
    info = info_type(name="L1")
    sensor = SimpleNamespace(_attr_native_value=None, _attr_translation_key="soft_version", device_info=info, device=SimpleNamespace(updateVersion=updates.append))
    assert ZendureCalcSensor.calculate_version(sensor, 0x1234) == "v1.2.52"
    info_set(info, "sw_version", "v1.2.52")
    ZendureCalcSensor.calculate_version(sensor, 0x1234)
    assert updates == ["v1.2.52"]


async def test_diagnostics_show_the_model(zensdk_device: Any) -> None:
    assert device_diagnostics(zensdk_device)["model"] == "SolarFlow 2400 AC"


def test_no_dict_access_left() -> None:
    """The dict style of DeviceInfo stops working in Home Assistant 2027.12."""
    dict_style = re.compile(r"device_info(\[|\.(get|items|keys|update)\()")
    found = [f"{path.name}: {line.strip()}" for path in COMPONENT.rglob("*.py") for line in path.read_text(encoding="utf-8").splitlines() if dict_style.search(line)]
    assert found == []
