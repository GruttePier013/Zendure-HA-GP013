"""1.7.3: the device wear log (device_wear_data) and the P1 recordings in p1_logging."""

from __future__ import annotations

import json
from datetime import date, timedelta
from types import SimpleNamespace
from typing import Any

from homeassistant.util import dt as dt_util

from custom_components.zendure_ha import entity as entity_module
from custom_components.zendure_ha import events
from custom_components.zendure_ha.p1record import migrate_folder
from custom_components.zendure_ha.wear import (
    INVERTER_COLUMNS,
    PACK_COLUMNS,
    CapacitySegment,
    Rainflow,
    StartTracker,
    WearLogger,
    backfill,
    backfill_day,
    deci_kelvin,
    dod_counts,
    signed16,
)


# ----------------------------------------------------------------------------------------------
# helpers without Home Assistant
# ----------------------------------------------------------------------------------------------
def test_conversions() -> None:
    assert deci_kelvin(2981) == 25.0
    assert deci_kelvin(2731) == 0.0
    assert deci_kelvin("x") is None
    assert deci_kelvin(9999) is None  # not plausible
    assert signed16(150, 10) == 15.0
    assert signed16(65536 - 150, 10) == -15.0


def test_rainflow_counts_closed_cycles_and_keeps_the_rest() -> None:
    flow = Rainflow()
    closed: list[float] = []
    for soc in (20, 60, 40, 90, 10):
        closed += flow.add(soc)
    assert 20 in closed  # 60 -> 40 -> back above 60: a cycle of 20 points
    counts = [0, 0, 0, 0]
    dod_counts([3, 12, 30, 60, 85], counts)
    assert counts == [1, 1, 1, 1]  # 3 points is noise
    assert len(flow.stack) <= 4


def test_rainflow_ignores_repeats_and_moves_the_reversal() -> None:
    flow = Rainflow()
    for soc in (50, 50, 55, 60, 60, 65):
        assert flow.add(soc) == []
    assert flow.stack == [50, 65]


def test_start_tracker_splits_reconnects_and_resumes() -> None:
    tracker = StartTracker()
    assert tracker.update(0, 0, 0.0) is None
    assert tracker.update(800, 0, 1.0) is None  # the start command
    for t in range(2, 10):
        assert tracker.update(800, 0, float(t)) is None
    assert tracker.update(800, 790, 10.0) == 9.0  # 9 s: a reconnect
    tracker = StartTracker()
    tracker.update(0, 0, 0.0)
    tracker.update(500, 0, 1.0)
    assert tracker.update(500, 480, 3.0) == 2.0  # 2 s: a resume
    tracker = StartTracker()
    tracker.update(0, 0, 0.0)
    tracker.update(500, 0, 1.0)
    assert tracker.update(0, 0, 2.0) is None  # stopped before it delivered: forgotten
    assert tracker.since is None


def test_capacity_segment_needs_40_soc_points() -> None:
    seg = CapacitySegment(-1, soc0=90, soc=45, wh=2400, seconds=7200, a_sum=7200 * 10.0)
    result = seg.result()
    assert result is not None
    assert result["kwh_per_100"] == round(2400 / 45 * 100 / 1000, 3)
    assert result["direction"] == "discharge"
    assert CapacitySegment(-1, soc0=90, soc=60, wh=1500).result() is None
    assert CapacitySegment(-1, soc0=90, soc=40, wh=2500, measured=False).result() is None


def test_migrate_moves_old_recordings_once(tmp_path) -> None:  # noqa: ANN001
    base = tmp_path / "zendure_ha"
    base.mkdir()
    for name in ("p1_2026-11-20.csv.gz", "p1_2026-11-20.meta.json", "events_2026-11-20.csv.gz", "simulation.csv"):
        (base / name).write_text("x")
    assert migrate_folder(base) == 3
    assert (base / "p1_logging" / "p1_2026-11-20.csv.gz").exists()
    assert (base / "simulation.csv").exists()  # not a recording: stays
    assert migrate_folder(base) == 0
    empty = tmp_path / "new" / "zendure_ha"
    empty.mkdir(parents=True)
    assert migrate_folder(empty) == 0
    assert (empty / "p1_logging").is_dir()  # created on a new installation too


# ----------------------------------------------------------------------------------------------
# backfill from a recording
# ----------------------------------------------------------------------------------------------
def _recording(folder, day: date) -> None:  # noqa: ANN001
    folder.mkdir(parents=True, exist_ok=True)
    meta = {"versions": [{"devices": [{"column": "d1", "name": "L1", "charge_limit": -2400, "discharge_limit": 2400, "kwh": 5.28}]}]}
    (folder / f"p1_{day.isoformat()}.meta.json").write_text(json.dumps(meta))
    lines = ["time;unix;p1_w;battery_w;source;d1_soc;d1_state;d1_pwr_w;d1_cmd_w;d1_ramp"]
    t0 = 1_795_000_000
    rows = [(60, "sleeping", 0, 0)] * 10 + [(60, "standby", 0, 1200)] * 9 + [(59, "discharging", 1200, 1200)] * 3600
    rows += [(40, "standby", 0, 0)] * 20 + [(40, "standby", 0, 600)] * 2 + [(40, "discharging", 600, 600)] * 100
    rows += [(40, "sleeping", 0, 0)] * 5
    for i, (soc, state, pwr, cmd) in enumerate(rows):
        lines.append(f"x;{t0 + i};0;0;homewizard;{soc};{state};{pwr};{cmd};")
    (folder / f"p1_{day.isoformat()}.csv").write_text("\n".join(lines) + "\n")
    events_lines = [
        "time;unix;type;device;detail",
        "x;1;cmd_sent;L1;power=1200 ac_mode=output",
        "x;2;cmd_sent;L1;power=-500 ac_mode=input",
        "x;3;cmd_sent;L1;power=600 ac_mode=output",
    ]
    (folder / f"events_{day.isoformat()}.csv").write_text("\n".join(events_lines) + "\n")


def test_backfill_day_from_a_recording(tmp_path) -> None:  # noqa: ANN001
    day = date(2026, 11, 22)
    _recording(tmp_path, day)
    inv_rows, pack_rows = backfill_day(tmp_path, day)
    assert len(inv_rows) == 1 and len(pack_rows) == 1
    row = dict(zip(INVERTER_COLUMNS, inv_rows[0], strict=True))
    assert row["unit"] == "L1" and row["backfilled"] == 1
    assert row["kwh_ac_out"] == round((1200 * 3600 + 600 * 100) / 3.6e6, 3)
    assert row["reconnects"] == 1 and row["resumes"] == 1  # 9 s and 2 s
    assert row["ac_switches"] == 2 and row["commands"] == 3
    assert row["sleeps"] == 1  # the first line is already asleep: only the second time counts
    assert row["flash_writes"] == ""  # not in a recording
    assert row["kwh_bat_in"] == ""
    pack = dict(zip(PACK_COLUMNS, pack_rows[0], strict=True))
    assert pack["device"] == "L1" and pack["backfilled"] == 1
    assert pack["temp_mean_c"] == ""  # pack values are not in a recording


def test_backfill_writes_once(tmp_path) -> None:  # noqa: ANN001
    p1, wear = tmp_path / "p1_logging", tmp_path / "device_wear_data"
    day = date(2026, 11, 22)
    _recording(p1, day)
    filled = backfill(p1, wear, date(2026, 11, 21), date(2026, 11, 23), {"L1": "SN1"})
    assert filled == ["2026-11-22"]
    lines = (wear / "inverter_daily_2026.csv").read_text().splitlines()
    assert lines[0] == ";".join(INVERTER_COLUMNS)
    assert lines[1].startswith("2026-11-22;L1;SN1;")
    assert backfill(p1, wear, date(2026, 11, 21), date(2026, 11, 23), {"L1": "SN1"}) == []  # already there
    assert len((wear / "inverter_daily_2026.csv").read_text().splitlines()) == 2


# ----------------------------------------------------------------------------------------------
# the logger with Home Assistant
# ----------------------------------------------------------------------------------------------
def _value(v: int) -> SimpleNamespace:
    return SimpleNamespace(asInt=v, asNumber=v)


def _device(name: str, sn: str) -> SimpleNamespace:
    bat = SimpleNamespace(name="I2400 12345", model="I2400", kWh=5.28)
    return SimpleNamespace(
        name=name, sn=sn, online=True, asleep=False, model="SolarFlow 2400 AC+",
        homeInput=_value(0), homeOutput=_value(0), batteryInput=_value(0), batteryOutput=_value(0),
        charge_limit=-2400, discharge_limit=2400, minSoc=_value(10), slew=SimpleNamespace(current=0),
        batteries={"PACK1": bat},
    )  # fmt: skip


def _logger(hass, devices: list[Any]) -> WearLogger:  # noqa: ANN001
    logger = WearLogger(hass, lambda: devices, "", "1.7.3")
    logger._map_units()
    return logger


async def test_sample_counts_energy_starts_and_pack_values(hass, tmp_path) -> None:  # noqa: ANN001
    hass.config.config_dir = str(tmp_path)
    d = _device("L1", "SN1")
    logger = _logger(hass, [d])
    bat = d.batteries["PACK1"]
    for key, value in (("socLevel", 60), ("maxTemp", 2981), ("totalVol", 5120), ("maxVol", 334), ("minVol", 331), ("soh", 985)):
        logger._raw_value(bat, key, value)
    logger._raw_value(d, "hyperTmp", 3231)  # 50 °C
    logger.sample([d], 0.0, 0.0)
    d.slew.current = 1000  # start command, nothing delivered yet
    for t in range(1, 10):
        logger.sample([d], 1.0, float(t))
    d.homeOutput, d.batteryOutput = _value(1000), _value(1050)
    logger._raw_value(bat, "batcur", 65536 - 205)  # -20.5 A
    for t in range(10, 3610):
        logger.sample([d], 1.0, float(t))
    acc = logger.inverters["SN1"]
    assert acc["reconnects"] == 1 and acc["lat"] == [9.0]
    assert round(acc["kwh_ac_out"], 2) == 1.0
    assert acc["s_dis"][2] > 3500  # 1000 of 2400 W: the 30-60 % band
    assert acc["s_45"] > 3500  # 50 °C
    pack = logger.packs["PACK1"]
    assert round(pack["ah_out"], 1) == 20.5
    assert round(pack["wh_out"]) == round(20.5 * 51.2)
    assert pack["soh"] == 98.5
    assert pack["dv_max"] == 30.0
    assert pack["t_max"] == 25.0
    assert pack["s_soc"][6] > 3600


async def test_raw_changes_become_events_and_the_day_is_written(hass, tmp_path) -> None:  # noqa: ANN001
    hass.config.config_dir = str(tmp_path)
    d = _device("L1", "SN1")
    logger = _logger(hass, [d])
    logger._raw_value(d, "acMode", 2)
    logger._raw_value(d, "acMode", 1)  # a switch
    logger._raw_value(d, "masterSoftVersion", "1.0")
    logger._raw_value(d, "masterSoftVersion", "1.1")  # an update
    logger._raw_value(d, "faultLevel", 0)
    logger._raw_value(d, "faultLevel", 2)
    logger._resolve_faults(force=True)  # 1.7.4: no socLimit 1 / 2 followed: a real fault
    logger._event("flash_write", "L1", {"key": "minSoc"})
    logger._event("sleep", "L1", {"soc": 40})
    logger._event("cmd_sent", "L1", {"power": 100})
    acc = logger.inverters["SN1"]
    assert acc["ac_switches"] == 1 and acc["flash_writes"] == 1 and acc["sleeps"] == 1 and acc["commands"] == 1 and acc["faults"] == 1
    assert logger._meta["units"]["SN1"]["firmware"]["masterSoftVersion"] == "1.1"
    logger.sample([d], 60.0 if False else 5.0, 0.0)
    await logger._flush_events()
    text = (tmp_path / "zendure_ha" / "device_wear_data" / f"wear_events_{dt_util.now().year}.csv").read_text()
    for event in ("ac_switch", "firmware", "fault", "flash_write", "sleep"):
        assert f";{event};" in text
    day = dt_util.now().date()
    await logger._write_day(day, logger.inverters, logger.packs, logger.room)
    lines = (tmp_path / "zendure_ha" / "device_wear_data" / f"inverter_daily_{day.year}.csv").read_text().splitlines()
    row = dict(zip(INVERTER_COLUMNS, lines[1].split(";"), strict=True))
    assert row["unit"] == "L1" and row["sn"] == "SN1" and row["flash_writes"] == "1" and row["backfilled"] == "0"


async def test_start_and_stop_create_the_folders_and_keep_the_totals(hass, tmp_path) -> None:  # noqa: ANN001
    hass.config.config_dir = str(tmp_path)
    (tmp_path / "zendure_ha").mkdir()
    (tmp_path / "zendure_ha" / "p1_2026-11-20.csv.gz").write_text("x")
    d = _device("L1", "SN1")
    logger = WearLogger(hass, lambda: [d], "", "1.7.3")
    await logger.async_start()
    assert (tmp_path / "zendure_ha" / "device_wear_data").is_dir()
    assert (tmp_path / "zendure_ha" / "p1_logging" / "p1_2026-11-20.csv.gz").exists()
    assert entity_module.raw_hook == logger._raw_value
    events.emit("flash_write", "L1", key="minSoc")
    assert logger.inverters["SN1"]["flash_writes"] == 1
    await logger.async_stop()
    assert entity_module.raw_hook is None
    assert (tmp_path / "zendure_ha" / "device_wear_data" / "wear_meta.json").exists()

    again = WearLogger(hass, lambda: [d], "", "1.7.3")
    await again._load()
    assert again.inverters["SN1"]["flash_writes"] == 1  # kept over a restart


async def test_a_stored_day_is_written_after_a_restart_on_another_day(hass, tmp_path) -> None:  # noqa: ANN001
    hass.config.config_dir = str(tmp_path)
    d = _device("L1", "SN1")
    logger = _logger(hass, [d])
    logger.sample([d], 0.0, 0.0)
    logger.sample([d], 5.0, 5.0)
    logger.day = dt_util.now().date() - timedelta(days=1)
    await logger._save()
    again = WearLogger(hass, lambda: [d], "", "1.7.3")
    await again._load()
    assert again.inverters == {}  # a new day
    yesterday = logger.day
    text = (tmp_path / "zendure_ha" / "device_wear_data" / f"inverter_daily_{yesterday.year}.csv").read_text()
    assert f"{yesterday.isoformat()};L1;SN1;" in text
