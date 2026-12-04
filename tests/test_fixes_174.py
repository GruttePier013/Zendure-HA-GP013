"""1.7.4: fixes from the logs of 29 November - 4 December 2026.

* a charge flip after sunset made by a discharger's own overshoot (settle guard with a stale command)
* charging started for 51-95 W at noon; a charger switched to output and back each time the discharger started
* one P1 value of a few hundred W was followed (spike hold)
* small changes every 1-7 s (small step hold)
* the wear log: battery energy, faults that were a full / empty battery, heat, writes at a stop of Home Assistant
"""

from __future__ import annotations

from datetime import datetime, timedelta
from time import monotonic
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.zendure_ha import events
from custom_components.zendure_ha.const import DeviceState, ManagerMode, ManagerState, SmartMode
from custom_components.zendure_ha.manager import ZendureManager
from custom_components.zendure_ha.wear import INVERTER_COLUMNS, WearLogger, backfill_day
from homeassistant.util import dt as dt_util
from tests.test_manager_dispatch import _FakeDevice, _make_manager_harness

T0 = datetime(2026, 12, 2, 16, 17, 4)


@pytest.fixture(autouse=True)
def _clean_events() -> None:
    events.reset()
    yield
    events.reset()


def _value(v: int) -> SimpleNamespace:
    return SimpleNamespace(asInt=v, asNumber=v)


def _unit(name: str, current: int, measured: int, age: float) -> SimpleNamespace:
    return SimpleNamespace(
        name=name, deviceId=name, state=DeviceState.INACTIVE, slew=SimpleNamespace(current=current, pending=False),
        homeOutput=_value(max(0, measured)), homeInput=_value(max(0, -measured)), command_time=monotonic() - age,
    )  # fmt: skip


# ----------------------------------------------------------------------------------------------
# 1: settle guard and the charge flip
# ----------------------------------------------------------------------------------------------
def test_a_stale_command_of_a_standby_device_does_not_count_in_the_hold() -> None:
    """2 December 16:17:04: L2 on its way at +180 W (reports 400 W), L3 standby with a stale -406 W command."""
    m = _make_manager_harness()
    m.operation = ManagerMode.MATCHING
    m.devices = [_unit("L2", 180, 400, 1.0), _unit("L3", -406, 0, 600.0)]
    # before: the commanded total was 180 - 406 = -226 W, a charge request while the house needed 372 W
    assert m._settle_guard(-239, 372) == 180


def test_a_hold_never_turns_the_direction() -> None:
    m = _make_manager_harness()
    m.operation = ManagerMode.MATCHING
    m.devices = [_unit("L1", -300, 0, 1.0)]  # on its way to charge, the measured setpoint asks for discharge
    assert m._settle_guard(-239, 372) == 0
    assert events.last["type"] == "settle_hold"


async def test_dischargers_ramp_down_while_a_charge_flip_waits() -> None:
    m = _make_manager_harness()
    d = _FakeDevice(pwr_max=2400, electric_level=50)
    m.discharge = [d]
    await m._drain_dischargers()
    assert d.discharge_calls == [0] and d.charge_calls == []
    assert m.operationstate.values == [ManagerState.IDLE.value]


async def test_no_sun_waits_a_minute_before_charging() -> None:
    m = _make_manager_harness()
    m.sun_low = True
    m.charge_last = T0 - timedelta(minutes=10)
    await m.power_charge(-1500, T0)
    assert m.charge_time == T0 + timedelta(seconds=SmartMode.SUN_LOW_CHARGE_DELAY)
    await m.power_charge(-1500, T0 + timedelta(seconds=4))  # a big export does not shorten it after sunset
    assert m.charge_time == T0 + timedelta(seconds=SmartMode.SUN_LOW_CHARGE_DELAY)


def _idle(level: int, room: int | None = None) -> _FakeDevice:
    d = _FakeDevice(pwr_max=-2400, electric_level=level)
    d.charge_limit, d.charge_optimal = -2400, -600
    d.discharge_limit, d.discharge_optimal = 2400, 600
    if room is not None:
        d.socSet = _value(level + room)
    return d


async def test_an_almost_full_charger_is_started_after_the_others() -> None:
    """2 December 16:17: L1 (95 %, the charge role) was woken for 406 W; L2 (88 %) had room."""
    m = _make_manager_harness()
    full, room = _idle(95, room=5), _idle(88)
    m.idle = [full, room]
    m.roles.charger = full.deviceId
    m.charge_time = m.charge_last = T0 - timedelta(seconds=1)  # the charge delay is over
    await m.power_charge(-500, T0)
    assert room.charge_calls and not full.charge_calls


# ----------------------------------------------------------------------------------------------
# 2: the start of charging and the AC mode of a charger
# ----------------------------------------------------------------------------------------------
async def test_a_small_surplus_does_not_start_charging() -> None:
    m = _make_manager_harness()
    d = _idle(40)
    m.idle = [d]
    m.charge_time = m.charge_last = T0 - timedelta(seconds=1)
    await m.power_charge(-100, T0)
    assert d.charge_calls == []
    assert m.operationstate.values[-1] == ManagerState.IDLE.value
    await m.power_charge(-SmartMode.CHARGE_START - 50, T0 + timedelta(seconds=1))
    assert d.charge_calls and d.charge_calls[-1] < 0


async def test_a_running_charger_keeps_a_small_surplus() -> None:
    m = _make_manager_harness()
    d = _FakeDevice(pwr_max=-2400, electric_level=40)
    m.charge = [d]
    m.charge_limit = -2400
    m.charge_weight = d.pwr_max * 60
    m.charge_time = m.charge_last = T0 - timedelta(seconds=1)
    await m.power_charge(-80, T0)
    assert d.charge_calls == [-80]


# ----------------------------------------------------------------------------------------------
# 3: spike hold
# ----------------------------------------------------------------------------------------------
def _spike_manager() -> ZendureManager:
    m = object.__new__(ZendureManager)
    m.operation = ManagerMode.MATCHING
    m.p1_target = 0
    m.devices = []
    return m


def test_one_p1_value_of_a_jump_waits_for_the_next() -> None:
    """3 December 21:54:44: -3 W, then +812 W, then +195 W."""
    m = _spike_manager()
    assert m._spike_hold(812, -3, 1.0) is True
    assert m._spike_hold(195, 812, 1.0) is False  # the next value is handled
    assert events.last["type"] == "p1_spike_end" and "result=gone" in events.last["detail"]


def test_a_real_load_is_followed_one_value_later() -> None:
    m = _spike_manager()
    assert m._spike_hold(2000, 0, 1.0) is True
    assert m._spike_hold(1990, 2000, 1.0) is False
    assert "result=load" in events.last["detail"]


@pytest.mark.parametrize(
    ("p1", "previous", "gap", "mode"),
    [
        (300, 0, 1.0, ManagerMode.MATCHING),  # below JUMP_W
        (-900, 0, 1.0, ManagerMode.MATCHING),  # export: followed at once
        (900, 0, 10.0, ManagerMode.MATCHING),  # a slow P1 sensor
        (900, 0, 1.0, ManagerMode.MANUAL),
        (900, None, None, ManagerMode.MATCHING),  # the first value
    ],
)
def test_no_spike_hold(p1: int, previous: int | None, gap: float | None, mode: ManagerMode) -> None:
    m = _spike_manager()
    m.operation = mode
    assert m._spike_hold(p1, previous, gap) is False


# ----------------------------------------------------------------------------------------------
# 4: small steps (a real zenSDK device)
# ----------------------------------------------------------------------------------------------
async def test_a_small_change_of_a_running_device_waits(zensdk_device) -> None:  # noqa: ANN001
    d = zensdk_device
    d.setLimits(-2400, 2400)
    d.acMode._attr_current_option = "output"
    await d.power_discharge(500)
    sent = len(d.mqtt_commands)
    d.homeOutput._attr_native_value = 500
    assert await d.power_discharge(560) == 500  # 60 W within SMALL_STEP_INTERVAL: waits
    assert len(d.mqtt_commands) == sent and d.slew.current == 500
    await d.power_discharge(700)  # a larger change goes at once
    assert len(d.mqtt_commands) == sent + 1
    d.command_time -= SmartMode.SMALL_STEP_INTERVAL
    d.homeOutput._attr_native_value = 700
    await d.power_discharge(760)  # after the interval a small change goes too
    assert len(d.mqtt_commands) == sent + 2


async def test_a_stop_is_never_held(zensdk_device) -> None:  # noqa: ANN001
    d = zensdk_device
    d.setLimits(-2400, 2400)
    d.slew.min_run = 0
    d.acMode._attr_current_option = "output"
    await d.power_discharge(80)
    d.homeOutput._attr_native_value = 80
    sent = len(d.mqtt_commands)
    await d.power_discharge(0)
    assert len(d.mqtt_commands) == sent + 1


# ----------------------------------------------------------------------------------------------
# 7: logging
# ----------------------------------------------------------------------------------------------
def test_residual_clears_a_large_command_that_is_not_delivered() -> None:
    class _Dev:
        def __init__(self, current: int, age: float, measured: int) -> None:
            self.name = self.deviceId = "L3"
            self.slew = SimpleNamespace(current=current, pending=False)
            self.command_time = monotonic() - age
            self.homeInput, self.homeOutput = _value(max(0, -measured)), _value(max(0, measured))
            self.limitInput, self.limitOutput = _value(406), _value(0)
            self.calls: list[str] = []

        async def power_charge(self, power: int) -> int:
            self.calls.append(f"power_charge {power}")
            self.slew.current = power
            return power

        async def charge(self, power: int) -> int:
            self.calls.append(f"charge {power}")
            return power

    stale, starting, running = _Dev(-406, 120, 0), _Dev(-406, 12, 0), _Dev(-406, 120, -400)
    m = object.__new__(ZendureManager)
    m.idle = [stale, starting, running]
    import asyncio

    asyncio.run(m._clear_residual())
    assert stale.calls == ["power_charge 0", "charge 0"]
    assert starting.calls == [] and running.calls == []


async def test_a_sleeping_device_is_not_prepared() -> None:
    m = _make_manager_harness()
    m.operation = ManagerMode.MATCHING
    calls: list[int] = []

    async def prepare(direction: int) -> bool:
        calls.append(direction)
        return True

    asleep = SimpleNamespace(deviceId="L1", state=DeviceState.INACTIVE, asleep=True, prepare=prepare)
    m.idle = [asleep]
    m.roles.charger = "L1"
    await m._prepare_roles()
    assert calls == []


def test_recording_columns_are_sorted_by_name() -> None:
    def dev(name: str) -> SimpleNamespace:
        return SimpleNamespace(name=name, deviceId=name)

    m = object.__new__(ZendureManager)
    m.devices = [dev("L3 SolarFlow 2400AC"), dev("L1 SolarFlow 2400AC"), dev("L2 SolarFlow 2400AC")]
    assert [d.name[:2] for d in m._record_devices()] == ["L1", "L2", "L3"]


def _device(name: str, sn: str) -> SimpleNamespace:
    bat1 = SimpleNamespace(name="I2400 1", model="I2400", kWh=2.4)
    bat2 = SimpleNamespace(name="AB3000L 2", model="AB3000L", kWh=2.88)
    return SimpleNamespace(
        name=name, sn=sn, online=True, asleep=False, model="SolarFlow 2400 AC",
        homeInput=_value(0), homeOutput=_value(0), batteryInput=_value(0), batteryOutput=_value(0),
        charge_limit=-2400, discharge_limit=2400, minSoc=_value(10), slew=SimpleNamespace(current=0),
        batteries={"P1": bat1, "P2": bat2},
    )  # fmt: skip


async def test_battery_energy_is_the_sum_of_the_packs(hass, tmp_path) -> None:  # noqa: ANN001
    """The inverter reports the same battery power as AC: the packs show the conversion loss."""
    hass.config.config_dir = str(tmp_path)
    d = _device("L1", "SN1")
    logger = WearLogger(hass, lambda: [d], "", "1.7.4")
    logger._map_units()
    for bat in d.batteries.values():
        logger._raw_value(bat, "totalVol", 5000)  # 50.0 V
        logger._raw_value(bat, "batcur", 0)
        logger._raw_value(bat, "batcur", 200)  # 20.0 A each: 2 x 1000 W into the packs
    d.homeInput, d.batteryInput = _value(2130), _value(2130)  # 2130 W from the grid
    for t in range(3600):
        logger.sample([d], 1.0, float(t))
    acc = logger.inverters["SN1"]
    assert round(acc["kwh_ac_in"], 2) == 2.13
    assert round(acc["kwh_bat_in"], 2) == 2.0  # not 2.13


async def test_a_fault_level_with_a_full_battery_is_no_fault(hass, tmp_path) -> None:  # noqa: ANN001
    """2 December 04:32:05 faultLevel 2, 04:32:09 socLimit 1 (full): a soc_limit event, not a fault."""
    hass.config.config_dir = str(tmp_path)
    d = _device("L2", "SN2")
    logger = WearLogger(hass, lambda: [d], "", "1.7.4")
    logger._map_units()
    logger._raw_value(d, "socLimit", 0)
    logger._raw_value(d, "faultLevel", 0)
    logger._raw_value(d, "faultLevel", 2)
    logger._raw_value(d, "socLimit", 1)
    logger._resolve_faults(force=True)
    assert logger._inverter("SN2", "L2")["faults"] == 0
    text = "".join(line for _, line in logger._events)
    assert ";soc_limit;" in text and "limit=full" in text and ";fault;" not in text
    # the battery is already empty when the fault level comes: at once a soc_limit
    logger._raw_value(d, "socLimit", 2)
    logger._raw_value(d, "faultLevel", 0)
    logger._raw_value(d, "faultLevel", 1)
    assert "limit=empty" in "".join(line for _, line in logger._events)
    assert logger._inverter("SN2", "L2")["faults"] == 0


async def test_heat_of_the_inverter_counts_for_its_packs(hass, tmp_path) -> None:  # noqa: ANN001
    hass.config.config_dir = str(tmp_path)
    d = _device("L1", "SN1")
    logger = WearLogger(hass, lambda: [d], "", "1.7.4")
    logger._map_units()
    logger._raw_value(d, "heatState", 0)
    logger._raw_value(d, "heatState", 1)
    for t in range(120):
        logger.sample([d], 1.0, float(t))
    assert logger.packs["P1"]["heat_known"] and round(logger.packs["P1"]["s_heat"]) == 120


async def test_a_stop_of_home_assistant_writes_the_totals_and_events(hass, tmp_path) -> None:  # noqa: ANN001
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP

    hass.config.config_dir = str(tmp_path)
    d = _device("L1", "SN1")
    logger = WearLogger(hass, lambda: [d], "", "1.7.4")
    await logger.async_start()
    logger._event("flash_write", "L1", {"key": "minSoc"})
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    text = (tmp_path / "zendure_ha" / "device_wear_data" / f"wear_events_{dt_util.now().year}.csv").read_text()
    assert ";flash_write;" in text
    stored = await logger._store.async_load()
    assert stored["inverters"]["SN1"]["flash_writes"] == 1
    await logger.async_stop()  # the stop listener already fired: no error


def test_backfill_takes_the_last_known_capacity(tmp_path) -> None:  # noqa: ANN001
    import json

    day = datetime(2026, 11, 4).date()
    meta = {
        "versions": [
            {"devices": [{"column": "d1", "name": "L1", "kwh": 5.28}]},
            {"devices": [{"column": "d1", "name": "L1", "kwh": 0}]},  # written while the devices were loading
        ]
    }
    (tmp_path / f"p1_{day.isoformat()}.meta.json").write_text(json.dumps(meta))
    head = "time;unix;p1_w;battery_w;source;d1_soc;d1_state;d1_pwr_w;d1_cmd_w;d1_ramp\n"
    rows = "".join(f"x;{1000 + i};0;0;hw;{50 - i // 60};discharging;300;300;0\n" for i in range(600))
    (tmp_path / f"p1_{day.isoformat()}.csv").write_text(head + rows)
    _inv, packs = backfill_day(tmp_path, day)
    assert packs[0][5] == 5.28  # kwh_nominal


def test_inverter_columns_unchanged() -> None:
    """The CSV format stays the same (only the values of kwh_bat_* change)."""
    assert INVERTER_COLUMNS[6:8] == ["kwh_bat_in", "kwh_bat_out"]


async def test_a_command_to_a_sleeping_device_reports_one_wake(zensdk_device) -> None:  # noqa: ANN001
    d = zensdk_device
    d.asleep = True
    seen: list[str] = []
    events.add_listener(lambda event, _device, _detail: seen.append(event))
    await d._power_command(1, 0, 0)  # e.g. a stop command: smartMode 1 wakes it
    assert seen.count("wake") == 1 and d.asleep is False
    d.asleep = True
    seen.clear()
    await d.wake()  # a ready hour: its own event, no second one
    assert seen.count("wake") == 1


def _any(*_args: Any) -> None:
    return None
