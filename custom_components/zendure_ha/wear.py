"""Device wear log (1.7.3): what explains the lifetime and the degradation of the inverters and battery packs.

Switched on by default (*Configure → Logging, simulation and test data → Device wear log*), also on a new
installation. Everything is written to

    <config>/zendure_ha/device_wear_data/inverter_daily_<YYYY>.csv   one line per inverter per day
    <config>/zendure_ha/device_wear_data/pack_daily_<YYYY>.csv       one line per battery pack per day
    <config>/zendure_ha/device_wear_data/wear_events_<YYYY>.csv      one line per event (relay, flash, fault, ...)
    <config>/zendure_ha/device_wear_data/wear_meta.json              serial numbers, capacity, firmware history

CSV with ``;`` as separator, a header line, ``.`` as decimal sign, the unit in the column name. An empty field
means: not reported by the device (or not known in a backfilled line).

What it measures (sampled every second, from the values the integration receives anyway):

* per inverter: energy AC in / out and battery in / out, starts from 0 W split by their measured start time
  (``reconnects``: more than RECONNECT_S, the inverter connected to the grid again, most likely its relay;
  ``resumes``: faster), AC mode switches (direct ones apart), writes to the flash, sleeps, commands, hours idle
  awake / asleep, hours per power band, inverter temperature, faults, offline;
* per battery pack: Ah and Wh in / out, equivalent full cycles, depth of discharge per band (rainflow
  counting of the SoC), hours per SoC band and at full / minimum SoC, temperature, charging in the cold,
  current and C-rate, cell spread at rest at high and low SoC, the SoH it reports, heating;
* the room temperature (an optional sensor) per day;
* 1.7.4: battery energy in / out of an inverter is the sum of its packs (current x voltage): the inverter reports the
  same values for its battery as for AC, so its conversion losses did not show; a ``faultLevel`` that comes with
  ``socLimit`` 1 / 2 (the battery is full / empty) is logged as ``soc_limit``, not as a fault;
* opportunistic capacity tests: a continuous charge or discharge over at least CAPACITY_MIN_SOC % SoC gives the
  real kWh per 100 % (event ``capacity_test``).

To spare the SD card / SSD the running totals are kept in memory and in Home Assistant's own storage
(``.storage/zendure_ha.wear``, every hour and at shutdown, so restarts lose nothing); the CSV files are written
once a day (just after midnight) and the events every few minutes.

On the first start the days before are filled from the P1 recordings in ``p1_logging`` (from BACKFILL_FROM):
energy, starts, AC switches, sleeps, power bands, SoC bands and depth of discharge per inverter (pack values
such as temperature and cell voltage are not in those recordings). Such lines have ``backfilled=1``.
"""

from __future__ import annotations

import csv
import gzip
import io
import json
import logging
import statistics
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import Any

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers.event import async_track_point_in_time, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import entity as entity_module
from . import events
from .p1record import FOLDER, SUBFOLDER, _append, migrate_folder

_LOGGER = logging.getLogger(__name__)

WEAR_FOLDER = "device_wear_data"
STORE_KEY = "zendure_ha.wear"
STORE_VERSION = 1
TICK = timedelta(seconds=1)
SAVE_INTERVAL = 3600.0  # s: the running totals to .storage
EVENTS_FLUSH = 300.0  # s
BACKFILL_FROM = date(2026, 11, 1)
BACKFILL_DELAY = 60.0  # s after the start: the devices are loaded then

RECONNECT_S = 4.0  # s: a start from 0 W that takes longer connected the inverter to the grid again
START_TIMEOUT = 60.0  # s: a start that delivers nothing within this time is forgotten
IDLE_W = 25  # W: below this an inverter counts as idle
START_CMD_W = 50  # W: a command from (about) 0 W to at least this much is a start
DELIVER_W = 30  # W: the measured power of a started inverter
POWER_BANDS = (0.1, 0.3, 0.6)  # share of the limit: 0-10, 10-30, 30-60, 60-100 %
DOD_BANDS = (5, 20, 50, 80)  # SoC points: cycles 5-20, 20-50, 50-80, 80-100 (below 5: noise)
REST_A = 0.5  # A: a pack at rest
REST_S = 600.0  # s at rest before the cell spread is taken
HIGH_SOC, LOW_SOC = 90, 20
CAPACITY_MIN_SOC = 40  # SoC points for a capacity test
CAPACITY_PAUSE = 120.0  # s without current ends a capacity test segment
GAP_S = 30.0  # s: a longer pause between two samples is not counted (Home Assistant busy or stopped)
SETTING_KEYS = frozenset({"minSoc", "socSet", "inverseMaxPower", "chargeMaxLimit", "gridReverse", "gridOffMode", "socLimit"})
FAULT_KEYS = frozenset({"faultLevel", "is_error", "errorCode", "errCode"})
FAULT_LIMIT_S = 15.0  # s: a faultLevel that comes with socLimit 1 / 2 (full / empty) within this time is no fault (1.7.4)
SOC_LIMITS = {"1": "full", "2": "empty"}  # socLimit values

INVERTER_COLUMNS = [
    "date", "unit", "sn", "hours", "kwh_ac_in", "kwh_ac_out", "kwh_bat_in", "kwh_bat_out",
    "reconnects", "resumes", "start_s_median", "ac_switches", "ac_switches_direct", "flash_writes", "sleeps", "commands",
    "h_awake_idle", "h_asleep", "h_chg_0_10", "h_chg_10_30", "h_chg_30_60", "h_chg_60_100",
    "h_dis_0_10", "h_dis_10_30", "h_dis_30_60", "h_dis_60_100",
    "temp_inv_min_c", "temp_inv_mean_c", "temp_inv_max_c", "min_inv_above_45c", "min_inv_above_55c",
    "temp_room_min_c", "temp_room_mean_c", "temp_room_max_c", "faults", "offline_n", "backfilled",
]  # fmt: skip
PACK_COLUMNS = [
    "date", "device", "pack_sn", "pack_model", "hours", "kwh_nominal", "efc", "ah_in", "ah_out", "wh_in", "wh_out",
    "dod_5_20", "dod_20_50", "dod_50_80", "dod_80_100",
    *[f"h_soc_{i * 10}_{i * 10 + 10}" for i in range(10)], "h_soc_full", "h_soc_min",
    "temp_min_c", "temp_mean_c", "temp_max_c", "h_above_35c", "h_above_45c", "ah_chg_below_10c", "ah_chg_below_5c",
    "i_chg_max_a", "i_dis_max_a", "min_above_05c", "dv_high_soc_mv", "dv_low_soc_mv", "dv_max_mv", "soh_pct", "heat_min",
    "temp_room_mean_c", "backfilled",
]  # fmt: skip
EVENT_COLUMNS = ["time", "unit", "sn", "event", "detail"]


# ----------------------------------------------------------------------------------------------
# small helpers (no Home Assistant)
# ----------------------------------------------------------------------------------------------
def deci_kelvin(raw: Any) -> float | None:
    """A Zendure temperature (0.1 K, 2981 = 25.0 °C) in °C; None when not a number or not plausible."""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    celsius = (value - 2731) / 10 if value > 1000 else value
    return round(celsius, 1) if -40 <= celsius <= 120 else None


def signed16(raw: Any, scale: float) -> float | None:
    """A 16 bit two's complement value (Zendure batcur) divided by scale."""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    if value >= 32768:
        value -= 65536
    return value / scale


def number(raw: Any, scale: float = 1.0) -> float | None:
    try:
        return float(raw) / scale
    except (TypeError, ValueError):
        return None


def band(value: float, limits: Iterable[float]) -> int:
    """Index of the band value falls in (limits ascending)."""
    for i, limit in enumerate(limits):
        if value < limit:
            return i
    return len(tuple(limits))


class Rainflow:
    """Rainflow counting of a SoC series (3 point method); the residual is kept for the next day."""

    def __init__(self, stack: list[float] | None = None) -> None:
        self.stack: list[float] = list(stack or [])

    def add(self, value: float) -> list[float]:
        """Add a value; returns the ranges (SoC points) of the cycles that closed."""
        st = self.stack
        if st and value == st[-1]:
            return []
        if len(st) >= 2 and (st[-1] - st[-2]) * (value - st[-1]) > 0:
            st[-1] = value  # the same direction: the reversal moves on
        else:
            st.append(value)
        closed: list[float] = []
        while len(st) >= 3:
            x, y = abs(st[-1] - st[-2]), abs(st[-2] - st[-3])
            if x < y:
                break
            closed.append(y)
            del st[-3:-1]
        if len(st) > 200:  # cannot happen with SoC values 0-100, but never grow without limit
            del st[: len(st) - 200]
        return closed


    def residual(self) -> list[float]:
        """The ranges of the half cycles that are still open."""
        return [abs(b - a) for a, b in zip(self.stack, self.stack[1:], strict=False)]


def dod_counts(ranges: Iterable[float], counts: list[float], weight: float = 1.0) -> None:
    for r in ranges:
        if r >= DOD_BANDS[0]:
            counts[min(3, band(r, DOD_BANDS[1:]))] += weight


def _new_inverter() -> dict[str, Any]:
    return {
        "s": 0.0, "kwh_ac_in": 0.0, "kwh_ac_out": 0.0, "kwh_bat_in": 0.0, "kwh_bat_out": 0.0, "bat_known": False,
        "reconnects": 0, "resumes": 0, "lat": [], "ac_switches": 0, "ac_switches_direct": 0, "flash_writes": 0,
        "sleeps": 0, "commands": 0, "s_idle": 0.0, "s_asleep": 0.0, "s_chg": [0.0] * 4, "s_dis": [0.0] * 4,
        "t_min": None, "t_max": None, "t_sum": 0.0, "t_n": 0, "s_45": 0.0, "s_55": 0.0, "faults": 0, "offline_n": 0,
    }  # fmt: skip


def _new_pack() -> dict[str, Any]:
    return {
        "s": 0.0, "ah_in": 0.0, "ah_out": 0.0, "wh_in": 0.0, "wh_out": 0.0, "cur_known": False, "dod": [0.0] * 4,
        "s_soc": [0.0] * 10, "s_full": 0.0, "s_min": 0.0, "soc_known": False,
        "t_min": None, "t_max": None, "t_sum": 0.0, "t_n": 0, "s_35": 0.0, "s_45": 0.0, "ah_cold10": 0.0, "ah_cold5": 0.0,
        "i_chg_max": None, "i_dis_max": None, "s_05c": 0.0, "dv_high": None, "dv_low": None, "dv_max": None,
        "soh": None, "s_heat": 0.0, "heat_known": False,
    }  # fmt: skip


def _new_room() -> dict[str, Any]:
    return {"min": None, "max": None, "sum": 0.0, "n": 0}


def _temp(acc: dict[str, Any], celsius: float, dt: float, hot: tuple[tuple[str, float], ...]) -> None:
    acc["t_min"] = celsius if acc["t_min"] is None else min(acc["t_min"], celsius)
    acc["t_max"] = celsius if acc["t_max"] is None else max(acc["t_max"], celsius)
    acc["t_sum"] += celsius * dt
    acc["t_n"] += dt
    for key, limit in hot:
        if celsius > limit:
            acc[key] += dt


def _r(value: float | None, digits: int = 3) -> Any:
    return "" if value is None else round(value, digits)


def inverter_row(day: date, unit: str, sn: str, acc: dict[str, Any], room: dict[str, Any], backfilled: bool = False) -> list[Any]:
    lat = acc.get("lat") or []
    h = 3600.0
    bat = acc.get("bat_known", False)
    return [
        day.isoformat(), unit, sn, _r(acc["s"] / h, 2),
        _r(acc["kwh_ac_in"]), _r(acc["kwh_ac_out"]), _r(acc["kwh_bat_in"]) if bat else "", _r(acc["kwh_bat_out"]) if bat else "",
        acc["reconnects"], acc["resumes"], _r(statistics.median(lat), 1) if lat else "",
        acc["ac_switches"], acc["ac_switches_direct"], "" if backfilled and acc["flash_writes"] is None else acc["flash_writes"],
        acc["sleeps"], acc["commands"], _r(acc["s_idle"] / h, 2), _r(acc["s_asleep"] / h, 2),
        *[_r(v / h, 2) for v in acc["s_chg"]], *[_r(v / h, 2) for v in acc["s_dis"]],
        _r(acc["t_min"], 1), _r(acc["t_sum"] / acc["t_n"], 1) if acc["t_n"] else "", _r(acc["t_max"], 1),
        _r(acc["s_45"] / 60, 1) if acc["t_n"] else "", _r(acc["s_55"] / 60, 1) if acc["t_n"] else "",
        _r(room["min"], 1), _r(room["sum"] / room["n"], 1) if room["n"] else "", _r(room["max"], 1),
        acc["faults"], acc["offline_n"], 1 if backfilled else 0,
    ]  # fmt: skip


def pack_row(day: date, device: str, sn: str, model: str, kwh: float | None, acc: dict[str, Any], room: dict[str, Any], backfilled: bool = False) -> list[Any]:
    h = 3600.0
    cur = acc.get("cur_known", False)
    efc = (acc["wh_in"] + acc["wh_out"]) / 2 / (kwh * 1000) if kwh and (acc["wh_in"] or acc["wh_out"]) else acc.get("efc")
    temp = acc["t_n"] > 0
    soc = acc.get("soc_known", False)
    return [
        day.isoformat(), device, sn, model, _r(acc["s"] / h, 2), _r(kwh, 2), _r(efc, 3),
        _r(acc["ah_in"], 2) if cur else "", _r(acc["ah_out"], 2) if cur else "",
        _r(acc["wh_in"], 1) if cur else "", _r(acc["wh_out"], 1) if cur else "",
        *([_r(v, 1) for v in acc["dod"]] if soc else [""] * 4),
        *([_r(v / h, 2) for v in acc["s_soc"]] if soc else [""] * 10),
        _r(acc["s_full"] / h, 2) if soc else "", _r(acc["s_min"] / h, 2) if soc else "",
        _r(acc["t_min"], 1), _r(acc["t_sum"] / acc["t_n"], 1) if temp else "", _r(acc["t_max"], 1),
        _r(acc["s_35"] / h, 2) if temp else "", _r(acc["s_45"] / h, 2) if temp else "",
        _r(acc["ah_cold10"], 2) if temp and cur else "", _r(acc["ah_cold5"], 2) if temp and cur else "",
        _r(acc["i_chg_max"], 1), _r(acc["i_dis_max"], 1), _r(acc["s_05c"] / 60, 1) if cur else "",
        _r(acc["dv_high"], 0), _r(acc["dv_low"], 0), _r(acc["dv_max"], 0), _r(acc["soh"], 1),
        _r(acc["s_heat"] / 60, 1) if acc.get("heat_known") else "",
        _r(room["sum"] / room["n"], 1) if room["n"] else "", 1 if backfilled else 0,
    ]  # fmt: skip


def csv_line(values: list[Any]) -> str:
    return ";".join("" if v is None else str(v).replace(";", ",").replace("\n", " ") for v in values) + "\n"


@dataclass
class StartTracker:
    """A start from 0 W: the command rose from (about) 0 W while the inverter delivered nothing."""

    prev_cmd: int = 0
    since: float | None = None  # monotonic time of the start command

    def update(self, cmd: int, measured: int, now: float) -> float | None:
        """Returns the start time (s) when a started inverter delivers; None otherwise."""
        result = None
        if self.since is not None:
            if abs(measured) >= DELIVER_W:
                result, self.since = now - self.since, None
            elif abs(cmd) < 10 or now - self.since > START_TIMEOUT:
                self.since = None
        elif abs(self.prev_cmd) < 10 and abs(cmd) >= START_CMD_W and abs(measured) < 10:
            self.since = now
        self.prev_cmd = cmd
        return result


@dataclass
class CapacitySegment:
    direction: int  # 1 charge, -1 discharge
    soc0: float
    soc: float
    wh: float = 0.0
    t_sum: float = 0.0
    a_sum: float = 0.0
    seconds: float = 0.0
    last: float = 0.0
    measured: bool = True

    def result(self) -> dict[str, Any] | None:
        dsoc = abs(self.soc - self.soc0)
        if dsoc < CAPACITY_MIN_SOC or self.wh <= 0 or not self.measured:
            return None
        return {
            "kwh_per_100": round(self.wh / dsoc * 100 / 1000, 3),
            "direction": "charge" if self.direction > 0 else "discharge",
            "soc_from": round(self.soc0),
            "soc_to": round(self.soc),
            "wh": round(self.wh),
            "minutes": round(self.seconds / 60),
            "temp_c": round(self.t_sum / self.seconds, 1) if self.seconds and self.t_sum else None,
            "current_a": round(self.a_sum / self.seconds, 1) if self.seconds else None,
        }


@dataclass
class PackState:
    """Transient state of a pack (not stored): rest time, capacity segment, last SoC."""

    rest_since: float | None = None
    segment: CapacitySegment | None = None
    last_soc: float | None = None
    heat: bool | None = None


# ----------------------------------------------------------------------------------------------
# backfill from the P1 recordings (no Home Assistant; runs in the executor)
# ----------------------------------------------------------------------------------------------
def _open_text(path: Path) -> io.TextIOBase:
    if path.suffix == ".gz":
        return io.TextIOWrapper(gzip.open(path, "rb"), encoding="utf-8")
    return path.open(encoding="utf-8")


def _recording_files(folder: Path, prefix: str, day: date) -> list[Path]:
    stamp = day.isoformat()
    files = [f for f in folder.glob(f"{prefix}_{stamp}*.csv*") if f.name.endswith((".csv", ".csv.gz"))]
    return sorted(files)


def backfill_day(folder: Path, day: date) -> tuple[list[list[Any]], list[list[Any]]]:
    """Inverter and pack lines (one pack line per inverter: the SoC of the inverter) of one recorded day."""
    meta_path = folder / f"p1_{day.isoformat()}.meta.json"
    devices: list[dict[str, Any]] = []
    kwh_by_name: dict[str, float] = {}
    try:
        versions = json.loads(meta_path.read_text(encoding="utf-8")).get("versions", [])
        if versions:
            devices = versions[-1].get("devices", [])
        for version in versions:  # 1.7.4: the last known capacity (a version written while loading had kWh 0)
            for d in version.get("devices", []):
                if d.get("kwh"):
                    kwh_by_name[d.get("name")] = d["kwh"]
    except (OSError, ValueError):
        pass
    columns = {d.get("column"): d for d in devices}

    inverters: dict[str, dict[str, Any]] = {}
    packs: dict[str, dict[str, Any]] = {}
    flows: dict[str, Rainflow] = {}
    trackers: dict[str, StartTracker] = {}
    last_state: dict[str, str] = {}
    last_soc: dict[str, float] = {}
    soc_moved: dict[str, float] = {}
    any_rows = False
    for path in _recording_files(folder, "p1", day):
        with _open_text(path) as f:
            reader = csv.DictReader(f, delimiter=";")
            if not reader.fieldnames or "d1_pwr_w" not in reader.fieldnames:
                continue  # a recording without the control state
            prev_t: float | None = None
            for row in reader:
                try:
                    t = float(row["unix"])
                except (KeyError, TypeError, ValueError):
                    continue
                dt = 0.0 if prev_t is None else t - prev_t
                prev_t = t
                if dt > GAP_S or dt < 0:
                    dt = 0.0
                dt = min(dt, 5.0)
                any_rows = True
                k = 1
                while f"d{k}_pwr_w" in row:
                    col = f"d{k}"
                    k += 1
                    name = columns.get(col, {}).get("name", col)
                    state = row.get(f"{col}_state") or ""
                    if state in ("", "offline"):
                        continue
                    pwr = int(number(row.get(f"{col}_pwr_w")) or 0)
                    cmd = int(number(row.get(f"{col}_cmd_w")) or 0)
                    soc = number(row.get(f"{col}_soc"))
                    acc = inverters.setdefault(name, _new_inverter())
                    acc["flash_writes"] = None  # not in the recordings
                    acc["s"] += dt
                    acc["kwh_ac_in"] += max(0, -pwr) * dt / 3.6e6
                    acc["kwh_ac_out"] += max(0, pwr) * dt / 3.6e6
                    if abs(pwr) < IDLE_W:
                        acc["s_asleep" if state == "sleeping" else "s_idle"] += dt
                    else:
                        info = columns.get(col, {})
                        limit = abs(info.get("discharge_limit" if pwr > 0 else "charge_limit") or 2400) or 2400
                        (acc["s_dis"] if pwr > 0 else acc["s_chg"])[band(abs(pwr) / limit, POWER_BANDS)] += dt
                    if state == "sleeping" and last_state.get(name) not in (None, "sleeping"):
                        acc["sleeps"] += 1
                    last_state[name] = state
                    tracker = trackers.setdefault(name, StartTracker())
                    if (started := tracker.update(cmd, pwr, t)) is not None:
                        acc["reconnects" if started > RECONNECT_S else "resumes"] += 1
                        acc["lat"].append(round(started, 1))
                    if soc is not None:
                        pack = packs.setdefault(name, _new_pack())
                        pack["soc_known"] = True
                        pack["s"] += dt
                        pack["s_soc"][min(9, int(soc // 10))] += dt
                        if soc >= 99:
                            pack["s_full"] += dt
                        flow = flows.setdefault(name, Rainflow())
                        dod_counts(flow.add(soc), pack["dod"])
                        if name in last_soc:
                            soc_moved[name] = soc_moved.get(name, 0.0) + abs(soc - last_soc[name])
                        last_soc[name] = soc
    if not any_rows:
        return [], []

    # commands and AC mode switches from the events of that day
    modes: dict[str, str] = {}
    for path in _recording_files(folder, "events", day):
        with _open_text(path) as f:
            for row in csv.DictReader(f, delimiter=";"):
                name = row.get("device") or ""
                if row.get("type") == "cmd_sent" and name in inverters:
                    inverters[name]["commands"] += 1
                    detail = dict(part.split("=", 1) for part in (row.get("detail") or "").split() if "=" in part)
                    mode = detail.get("ac_mode")
                    if mode in ("input", "output"):
                        if modes.get(name) not in (None, mode):
                            inverters[name]["ac_switches"] += 1
                        modes[name] = mode
                elif row.get("type") == "dir_direct" and name in inverters:
                    inverters[name]["ac_switches_direct"] += 1

    room = _new_room()
    inv_rows = [inverter_row(day, name, "", acc, room, backfilled=True) for name, acc in inverters.items()]
    pack_rows = []
    for name, acc in packs.items():
        # a recording covers part of a day: the cycles that are still open count as half cycles
        dod_counts(flows[name].residual() if name in flows else [], acc["dod"], 0.5)
        acc["efc"] = soc_moved.get(name, 0.0) / 200  # the SoC moved up and down: 200 points = one full cycle
        pack_rows.append(pack_row(day, name, "", "inverter total (backfill)", kwh_by_name.get(name), acc, room, backfilled=True))
    return inv_rows, pack_rows


def _days_in(path: Path) -> set[tuple[str, str]]:
    """(date, unit) pairs already in a daily file."""
    found: set[tuple[str, str]] = set()
    if not path.exists():
        return found
    with path.open(encoding="utf-8") as f:
        for row in csv.reader(f, delimiter=";"):
            if len(row) >= 2 and row[0] != "date":
                found.add((row[0], row[1]))
    return found


def backfill(p1_folder: Path, wear_folder: Path, start: date, end: date, serials: dict[str, str]) -> list[str]:
    """Fill the days start..end (inclusive) from the recordings that exist; returns the filled days."""
    filled: list[str] = []
    day = start
    while day <= end:
        inv_path = wear_folder / f"inverter_daily_{day.year}.csv"
        pack_path = wear_folder / f"pack_daily_{day.year}.csv"
        present = _days_in(inv_path)
        try:
            inv_rows, pack_rows = backfill_day(p1_folder, day)
        except (OSError, ValueError, csv.Error) as err:
            _LOGGER.warning("Wear log backfill of %s skipped: %s", day, err)
            inv_rows, pack_rows = [], []
        inv_rows = [r for r in inv_rows if (r[0], r[1]) not in present]
        if inv_rows:
            for r in inv_rows:
                r[2] = serials.get(r[1], "")
            _append(inv_path, csv_line(INVERTER_COLUMNS), [csv_line(r) for r in inv_rows])
            if pack_rows:
                _append(pack_path, csv_line(PACK_COLUMNS), [csv_line(r) for r in pack_rows])
            filled.append(day.isoformat())
        day += timedelta(days=1)
    return filled


def write_rows(folder: Path, inverter_rows: list[list[Any]], pack_rows: list[list[Any]]) -> None:
    for rows, prefix, columns in ((inverter_rows, "inverter_daily", INVERTER_COLUMNS), (pack_rows, "pack_daily", PACK_COLUMNS)):
        by_year: dict[str, list[str]] = {}
        for r in rows:
            by_year.setdefault(str(r[0])[:4], []).append(csv_line(r))
        for year, lines in by_year.items():
            _append(folder / f"{prefix}_{year}.csv", csv_line(columns), lines)


def write_events(folder: Path, lines: list[tuple[str, str]]) -> None:
    by_year: dict[str, list[str]] = {}
    for year, line in lines:
        by_year.setdefault(year, []).append(line)
    for year, chunk in by_year.items():
        _append(folder / f"wear_events_{year}.csv", csv_line(EVENT_COLUMNS), chunk)


def write_meta(path: Path, meta: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def read_meta(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


# ----------------------------------------------------------------------------------------------
# the logger
# ----------------------------------------------------------------------------------------------
@dataclass
class _Unit:
    kind: str  # "inverter" or "pack"
    sn: str
    name: str  # inverter name; for a pack the name of its inverter
    device: Any = None


@dataclass
class WearLogger:
    """Collects the wear data of all devices; see the module description."""

    hass: HomeAssistant
    devices: Callable[[], list[Any]]  # the inverters of the manager
    room_sensor: str = ""
    version: str = "?"
    inverters: dict[str, dict[str, Any]] = field(default_factory=dict)
    packs: dict[str, dict[str, Any]] = field(default_factory=dict)
    room: dict[str, Any] = field(default_factory=_new_room)
    flows: dict[str, Rainflow] = field(default_factory=dict)
    day: date = field(default_factory=lambda: dt_util.now().date())
    backfilled: list[str] | None = None

    def __post_init__(self) -> None:
        self.folder = Path(self.hass.config.path(FOLDER, WEAR_FOLDER))
        self.p1_folder = Path(self.hass.config.path(FOLDER, SUBFOLDER))
        self._store: Store[dict[str, Any]] = Store(self.hass, STORE_VERSION, STORE_KEY)
        self._raw: dict[int, dict[str, Any]] = {}
        self._units: dict[int, _Unit] = {}
        self._by_name: dict[str, _Unit] = {}
        self._starts: dict[str, StartTracker] = {}
        self._pack_state: dict[str, PackState] = {}
        self._direct: dict[str, float] = {}
        self._events: list[tuple[str, str]] = []
        self._meta: dict[str, Any] = {}
        self._meta_dirty = False
        self._last: float | None = None
        self._last_save = monotonic()
        self._last_events = monotonic()
        self._unsubs: list[Callable[[], None]] = []
        self._room_next = 0.0
        self._faults: dict[str, tuple[float, datetime, str, str, str, Any]] = {}  # sn -> pending faultLevel (1.7.4)
        self._stop_unsub: Callable[[], None] | None = None
        self.running = False

    # --- life cycle ------------------------------------------------------------------------
    async def async_start(self) -> None:
        try:
            moved = await self.hass.async_add_executor_job(migrate_folder, Path(self.hass.config.path(FOLDER)))
            if moved:
                _LOGGER.info("Moved %s P1 recording files to %s", moved, self.p1_folder)
            await self.hass.async_add_executor_job(lambda: self.folder.mkdir(parents=True, exist_ok=True))
        except OSError as err:
            _LOGGER.error("Cannot create %s: %s", self.folder, err)
        self._meta = await self.hass.async_add_executor_job(read_meta, self.folder / "wear_meta.json")
        if not self._meta:
            self._meta = {"created": dt_util.now().isoformat(timespec="seconds"), "units": {}, "settings": [], "backfill": None}
            self._meta_dirty = True
        await self._load()
        entity_module.raw_hook = self._raw_value
        events.add_listener(self._event)
        self._unsubs.append(async_track_time_interval(self.hass, self._tick, TICK))
        self._schedule_midnight()
        if self._meta.get("backfill") is None:
            self._unsubs.append(self._call_later(BACKFILL_DELAY, self._backfill))
        # 1.7.4: Home Assistant does not unload the integration when it stops: without this the totals since the last hourly
        # save and the events of the last minutes were lost at every restart (days of 22.5 h, flash writes missing)
        if (bus := getattr(self.hass, "bus", None)) is not None:
            self._stop_unsub = bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._ha_stop)
        self.running = True
        _LOGGER.info("Device wear log in %s", self.folder)

    def _call_later(self, delay: float, job: Callable[[], Any]) -> Callable[[], None]:
        handle = self.hass.loop.call_later(delay, lambda: self.hass.async_create_task(job()))
        return handle.cancel

    async def _ha_stop(self, _event: Event | None = None) -> None:
        """Home Assistant stops: store the totals and write the pending events now."""
        self._stop_unsub = None
        if not self.running:
            return
        self._resolve_faults(force=True)
        await self._save()
        await self._flush_events()
        await self._write_meta()

    async def async_stop(self) -> None:
        if not self.running:
            return
        if self._stop_unsub is not None:
            self._stop_unsub()
            self._stop_unsub = None
        self._resolve_faults(force=True)
        self.running = False
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if entity_module.raw_hook == self._raw_value:
            entity_module.raw_hook = None
        events.remove_listener(self._event)
        await self._save()
        await self._flush_events()
        await self._write_meta()

    def set_room_sensor(self, entity_id: str) -> None:
        if entity_id != self.room_sensor:
            self.room_sensor = entity_id
            self._setting_event("room_temp_sensor", entity_id or "-")

    # --- storage ---------------------------------------------------------------------------
    async def _load(self) -> None:
        data = await self._store.async_load() or {}
        self.flows = {sn: Rainflow(stack) for sn, stack in (data.get("rainflow") or {}).items()}
        stored_day = data.get("day")
        inverters, packs, room = data.get("inverters") or {}, data.get("packs") or {}, data.get("room") or _new_room()
        if stored_day == self.day.isoformat():
            self.inverters, self.packs, self.room = inverters, packs, room
        elif stored_day:
            # Home Assistant was not running at midnight: write the stored day now
            try:
                await self._write_day(date.fromisoformat(stored_day), inverters, packs, room)
            except ValueError:
                pass

    async def _save(self) -> None:
        self._last_save = monotonic()
        data = {
            "day": self.day.isoformat(),
            "inverters": self.inverters,
            "packs": self.packs,
            "room": self.room,
            "rainflow": {sn: flow.stack for sn, flow in self.flows.items()},
        }
        try:
            await self._store.async_save(data)
        except (OSError, TypeError, ValueError) as err:
            _LOGGER.warning("Cannot store the wear log totals: %s", err)

    async def _write_day(self, day: date, inverters: dict[str, Any], packs: dict[str, Any], room: dict[str, Any]) -> None:
        inv_rows = [inverter_row(day, acc.get("name", sn), sn, acc, room) for sn, acc in inverters.items() if acc.get("s")]
        pack_rows = [
            pack_row(day, acc.get("device", ""), sn, acc.get("model", ""), acc.get("kwh"), acc, room) for sn, acc in packs.items() if acc.get("s")
        ]
        if not inv_rows and not pack_rows:
            return
        try:
            await self.hass.async_add_executor_job(write_rows, self.folder, inv_rows, pack_rows)
        except OSError as err:
            _LOGGER.error("Cannot write the wear log of %s: %s", day, err)

    def _schedule_midnight(self) -> None:
        midnight = dt_util.start_of_local_day() + timedelta(days=1, seconds=5)
        self._unsubs.append(async_track_point_in_time(self.hass, self._midnight, midnight))

    async def _midnight(self, _now: datetime) -> None:
        day, inverters, packs, room = self.day, self.inverters, self.packs, self.room
        self.day = dt_util.now().date()
        self.inverters, self.packs, self.room = {}, {}, _new_room()
        for sn, acc in inverters.items():  # names and capacity stay known
            self._inverter(sn, acc.get("name", sn))
        await self._write_day(day, inverters, packs, room)
        await self._save()
        await self._flush_events()
        await self._write_meta()
        self._schedule_midnight()

    async def _flush_events(self) -> None:
        self._last_events = monotonic()
        if not self._events:
            return
        lines, self._events = self._events, []
        try:
            await self.hass.async_add_executor_job(write_events, self.folder, lines)
        except OSError as err:
            _LOGGER.error("Cannot write the wear events: %s", err)

    async def _write_meta(self) -> None:
        if not self._meta_dirty:
            return
        self._meta_dirty = False
        self._meta["integration_version"] = self.version
        self._meta["updated"] = dt_util.now().isoformat(timespec="seconds")
        try:
            await self.hass.async_add_executor_job(write_meta, self.folder / "wear_meta.json", json.loads(json.dumps(self._meta, default=str)))
        except (OSError, TypeError, ValueError) as err:
            _LOGGER.warning("Cannot write wear_meta.json: %s", err)

    async def _backfill(self) -> None:
        serials = {d.name: self._sn(d) for d in self.devices()}
        end = self.day - timedelta(days=1)
        try:
            filled = await self.hass.async_add_executor_job(backfill, self.p1_folder, self.folder, BACKFILL_FROM, end, serials)
        except (OSError, ValueError) as err:
            _LOGGER.warning("Wear log backfill failed: %s", err)
            return
        self.backfilled = filled
        self._meta["backfill"] = {"from": BACKFILL_FROM.isoformat(), "to": end.isoformat(), "days": filled, "source": "p1_logging"}
        self._meta_dirty = True
        await self._write_meta()
        _LOGGER.info("Wear log: %s days filled from the P1 recordings", len(filled))

    # --- units ---------------------------------------------------------------------------
    @staticmethod
    def _sn(d: Any) -> str:
        return str(getattr(d, "sn", None) or getattr(d, "snNumber", None) or getattr(d, "deviceId", None) or d.name)

    def _inverter(self, sn: str, name: str) -> dict[str, Any]:
        acc = self.inverters.get(sn)
        if acc is None:
            acc = self.inverters[sn] = _new_inverter()
        acc["name"] = name
        return acc

    def _map_units(self) -> None:
        self._units.clear()
        self._by_name.clear()
        units = self._meta.setdefault("units", {})
        for d in self.devices():
            sn = self._sn(d)
            unit = _Unit("inverter", sn, d.name, d)
            self._units[id(d)] = unit
            self._by_name[d.name] = unit
            if sn not in units:
                units[sn] = {"type": "inverter", "name": d.name, "model": getattr(d, "model", ""), "first_seen": dt_util.now().isoformat(timespec="seconds"), "firmware": {}}
                self._meta_dirty = True
            for psn, bat in (getattr(d, "batteries", None) or {}).items():
                if bat is None:
                    continue
                self._units[id(bat)] = _Unit("pack", str(psn), d.name, bat)
                if str(psn) not in units:
                    units[str(psn)] = {
                        "type": "pack", "inverter": d.name, "model": getattr(bat, "model", ""), "kwh_nominal": getattr(bat, "kWh", None),
                        "first_seen": dt_util.now().isoformat(timespec="seconds"), "firmware": {},
                    }  # fmt: skip
                    self._meta_dirty = True

    # --- events ----------------------------------------------------------------------------
    def _add_event(self, unit: str, sn: str, event: str, when: datetime | None = None, **detail: Any) -> None:
        now = when or dt_util.now()
        text = events.detail_text(detail)
        self._events.append((str(now.year), csv_line([now.isoformat(timespec="seconds"), unit, sn, event, text])))

    def _setting_event(self, key: str, value: Any) -> None:
        self._meta.setdefault("settings", []).append({"time": dt_util.now().isoformat(timespec="seconds"), key: value})
        self._meta_dirty = True
        self._add_event("manager", "", "setting", key=key, value=value)

    def _event(self, event: str, device: str, detail: dict[str, Any]) -> None:
        """A control event (events.emit)."""
        unit = self._by_name.get(device)
        if unit is None and device:
            self._map_units()
            unit = self._by_name.get(device)
        if unit is None:
            if event in ("mode_change", "p1_stale", "p1_back"):
                self._add_event("manager", "", event, **detail)
            return
        acc = self._inverter(unit.sn, unit.name)
        match event:
            case "cmd_sent":
                acc["commands"] += 1
            case "sleep":
                acc["sleeps"] += 1
                self._add_event(unit.name, unit.sn, "sleep", **detail)
            case "wake":
                self._add_event(unit.name, unit.sn, "wake", **detail)
            case "flash_write":
                acc["flash_writes"] += 1
                self._add_event(unit.name, unit.sn, "flash_write", **detail)
            case "dir_direct":
                self._direct[unit.sn] = monotonic()
            case "bms_limit" | "bms_limit_end":
                self._add_event(unit.name, unit.sn, "bms_cap" if event == "bms_limit" else "bms_cap_end", **detail)
            case "offline":
                acc["offline_n"] += 1
                self._add_event(unit.name, unit.sn, "offline", **detail)
            case "online" | "foreign_write":
                self._add_event(unit.name, unit.sn, event, **detail)

    def _raw_value(self, obj: Any, key: str, value: Any) -> None:
        """A raw property value of a device or pack (entity.raw_hook)."""
        raw = self._raw.setdefault(id(obj), {})
        before = raw.get(key)
        raw[key] = value
        if before == value:
            return
        unit = self._units.get(id(obj))
        if unit is None:
            self._map_units()
            unit = self._units.get(id(obj))
            if unit is None:
                return
        label = unit.name if unit.kind == "inverter" else f"{unit.name}/{getattr(obj, 'name', unit.sn)}"
        if isinstance(key, str) and key.lower().endswith("version"):
            firmware = self._meta.setdefault("units", {}).setdefault(unit.sn, {"type": unit.kind}).setdefault("firmware", {})
            if firmware.get(key) != value:
                if key in firmware:
                    self._add_event(label, unit.sn, "firmware", key=key, old=firmware[key], new=value)
                firmware[key] = value
                self._meta_dirty = True
            return
        if before is None:
            return  # the first value after a start is no change
        if key == "acMode" and unit.kind == "inverter":
            acc = self._inverter(unit.sn, unit.name)
            direct = monotonic() - self._direct.get(unit.sn, -1e9) < 30
            acc["ac_switches"] += 1
            acc["ac_switches_direct"] += 1 if direct else 0
            self._add_event(label, unit.sn, "ac_switch", frm=before, to=value, direct=int(direct))
        elif key in FAULT_KEYS:
            if str(value) not in ("0", "", "None", "False", "false"):
                limit = SOC_LIMITS.get(str(raw.get("socLimit")))
                if key == "faultLevel" and unit.kind == "inverter" and limit is not None:
                    self._add_event(label, unit.sn, "soc_limit", limit=limit, key=key, value=value)
                elif key == "faultLevel" and unit.kind == "inverter":
                    # 1.7.4: wait a moment: the device reports faultLevel 1 / 2 up to ~7 s before socLimit 2 / 1 (all 13
                    # "faults" from 30 November to 4 December were an empty or a full battery)
                    self._faults[unit.sn] = (monotonic(), dt_util.now(), label, unit.name, key, value)
                else:
                    self._fault(unit, label, key, value)
        elif key == "heatState":
            self._add_event(label, unit.sn, "heat_on" if str(value) not in ("0", "False", "false") else "heat_off")
        elif key == "lowTemperature" and str(value) not in ("0", "False", "false"):
            self._add_event(label, unit.sn, "low_temp")
        elif key in SETTING_KEYS and unit.kind == "inverter":
            if key == "socLimit" and (limit := SOC_LIMITS.get(str(value))) is not None and (pending := self._faults.pop(unit.sn, None)) is not None:
                self._add_event(pending[2], unit.sn, "soc_limit", when=pending[1], limit=limit, key=pending[4], value=pending[5])
            self._add_event(label, unit.sn, "setting", key=key, old=before, new=value)

    def _fault(self, unit: _Unit, label: str, key: str, value: Any, when: datetime | None = None) -> None:
        if unit.kind == "inverter":
            self._inverter(unit.sn, unit.name)["faults"] += 1
        self._add_event(label, unit.sn, "fault", when=when, key=key, value=value)

    def _resolve_faults(self, now: float | None = None, force: bool = False) -> None:
        """A pending faultLevel without socLimit 1 / 2 within FAULT_LIMIT_S is a fault."""
        now = monotonic() if now is None else now
        for sn, (since, when, label, name, key, value) in list(self._faults.items()):
            if force or now - since >= FAULT_LIMIT_S:
                del self._faults[sn]
                self._fault(_Unit("inverter", sn, name), label, key, value, when)

    # --- sampling --------------------------------------------------------------------------
    async def _tick(self, _now: datetime | None = None) -> None:
        now = monotonic()
        dt = 0.0 if self._last is None else now - self._last
        self._last = now
        if dt > GAP_S:
            dt = 0.0
        dt = min(dt, 5.0)
        devices = self.devices()
        if len(self._by_name) != len(devices):
            self._map_units()
        try:
            self.sample(devices, dt, now)
        except Exception:  # noqa: BLE001 - the wear log must never disturb the integration
            _LOGGER.exception("Wear log sample failed")
        if self._faults:
            self._resolve_faults(now)
        if self.room_sensor and now >= self._room_next:
            self._room_next = now + 60
            self._sample_room()
        if now - self._last_events >= EVENTS_FLUSH:
            await self._flush_events()
        if now - self._last_save >= SAVE_INTERVAL:
            await self._save()
            await self._write_meta()

    def _sample_room(self) -> None:
        state = self.hass.states.get(self.room_sensor)
        value = number(state.state) if state is not None else None
        if value is None or not -40 <= value <= 80:
            return
        r = self.room
        r["min"] = value if r["min"] is None else min(r["min"], value)
        r["max"] = value if r["max"] is None else max(r["max"], value)
        r["sum"] += value
        r["n"] += 1

    def sample(self, devices: list[Any], dt: float, now: float) -> None:
        """One sample of all inverters and packs (dt seconds since the last one)."""
        for d in devices:
            if not getattr(d, "online", True):
                continue
            sn = self._sn(d)
            acc = self._inverter(sn, d.name)
            hin, hout = d.homeInput.asInt, d.homeOutput.asInt
            bin_, bout = d.batteryInput.asInt, d.batteryOutput.asInt
            power = hout - hin
            acc["s"] += dt
            acc["kwh_ac_in"] += hin * dt / 3.6e6
            acc["kwh_ac_out"] += hout * dt / 3.6e6
            if abs(power) < IDLE_W:
                acc["s_asleep" if getattr(d, "asleep", False) else "s_idle"] += dt
            else:
                limit = abs(getattr(d, "discharge_limit" if power > 0 else "charge_limit", 2400) or 2400) or 2400
                (acc["s_dis"] if power > 0 else acc["s_chg"])[band(abs(power) / limit, POWER_BANDS)] += dt
            raw = self._raw.get(id(d), {})
            if (celsius := deci_kelvin(raw.get("hyperTmp"))) is not None and dt:
                _temp(acc, celsius, dt, (("s_45", 45), ("s_55", 55)))
            command = int(getattr(getattr(d, "slew", None), "current", 0) or 0)
            tracker = self._starts.setdefault(sn, StartTracker())
            if (started := tracker.update(command, power, now)) is not None:
                kind = "reconnect" if started > RECONNECT_S else "resume"
                acc["reconnects" if kind == "reconnect" else "resumes"] += 1
                acc["lat"].append(round(started, 1))
                if len(acc["lat"]) > 2000:
                    del acc["lat"][:1000]
                self._add_event(d.name, sn, kind, start_s=round(started, 1), direction="discharge" if power > 0 else "charge")
            charging, discharging = bin_ > bout + 10, bout > bin_ + 10
            packs = [(str(psn), bat) for psn, bat in (getattr(d, "batteries", None) or {}).items() if bat is not None]
            share = (bout - bin_) / len(packs) if packs else 0
            min_soc = number(getattr(getattr(d, "minSoc", None), "asNumber", None))
            pack_in = pack_out = 0.0
            measured = bool(packs)
            for psn, bat in packs:
                watts = self._sample_pack(d, psn, bat, dt, now, charging, discharging, share, min_soc)
                if watts is None:
                    measured = False
                elif charging:
                    pack_in += watts
                elif discharging:
                    pack_out += watts
            if measured:
                # 1.7.4: the battery side is what the packs measure (current x voltage). The inverter reports the same
                # values for its battery as for AC (on 2 December kwh_bat_in = kwh_ac_in to the Wh): no losses visible
                acc["kwh_bat_in"] += pack_in * dt / 3.6e6
                acc["kwh_bat_out"] += pack_out * dt / 3.6e6
                acc["bat_known"] = True
            elif not packs:
                acc["kwh_bat_in"] += bin_ * dt / 3.6e6
                acc["kwh_bat_out"] += bout * dt / 3.6e6
                acc["bat_known"] = True

    def _sample_pack(self, d: Any, psn: str, bat: Any, dt: float, now: float, charging: bool, discharging: bool, share: float, min_soc: float | None) -> float | None:  # noqa: PLR0912, PLR0915
        """Sample one pack; returns its measured power (W, magnitude) or None when it reports no current and voltage."""
        acc = self.packs.get(psn)
        if acc is None:
            acc = self.packs[psn] = _new_pack()
        kwh = number(getattr(bat, "kWh", None))
        acc.update({"device": d.name, "model": getattr(bat, "model", ""), "kwh": kwh})
        state = self._pack_state.setdefault(psn, PackState())
        raw = self._raw.get(id(bat), {})
        acc["s"] += dt
        soc = number(raw.get("socLevel"))
        current = signed16(raw.get("batcur"), 10)
        volt = number(raw.get("totalVol"), 100)
        celsius = deci_kelvin(raw.get("maxTemp"))
        amps = abs(current) if current is not None else None
        if amps is not None and volt:
            watts, measured = amps * volt, True
            acc["cur_known"] = True
        else:
            watts, measured = abs(share), False
        if dt:
            if charging:
                acc["wh_in"] += watts * dt / 3600
                if amps is not None:
                    acc["ah_in"] += amps * dt / 3600
                    acc["i_chg_max"] = amps if acc["i_chg_max"] is None else max(acc["i_chg_max"], amps)
                    if celsius is not None and celsius < 10:
                        acc["ah_cold10"] += amps * dt / 3600
                        if celsius < 5:
                            acc["ah_cold5"] += amps * dt / 3600
            elif discharging:
                acc["wh_out"] += watts * dt / 3600
                if amps is not None:
                    acc["ah_out"] += amps * dt / 3600
                    acc["i_dis_max"] = amps if acc["i_dis_max"] is None else max(acc["i_dis_max"], amps)
            if kwh and (charging or discharging) and watts / (kwh * 1000) > 0.5:
                acc["s_05c"] += dt
            if celsius is not None:
                _temp(acc, celsius, dt, (("s_35", 35), ("s_45", 45)))
        if soc is not None:
            acc["soc_known"] = True
            acc["s_soc"][min(9, max(0, int(soc // 10)))] += dt
            if soc >= 99:
                acc["s_full"] += dt
            if min_soc is not None and soc <= min_soc + 1:
                acc["s_min"] += dt
            if soc != state.last_soc:
                dod_counts(self.flows.setdefault(psn, Rainflow()).add(soc), acc["dod"])
                state.last_soc = soc
        if (soh := number(raw.get("soh"), 10)) is not None and 0 < soh <= 100:
            acc["soh"] = soh
        # 1.7.4: the SolarFlow reports heatState for the inverter, not per pack: then that value counts for its packs
        heat = raw.get("heatState", self._raw.get(id(d), {}).get("heatState"))
        if heat is not None:
            acc["heat_known"] = True
            if str(heat) not in ("0", "False", "false"):
                acc["s_heat"] += dt
        vmax, vmin = number(raw.get("maxVol"), 100), number(raw.get("minVol"), 100)
        if vmax and vmin and vmax >= vmin:
            spread = round((vmax - vmin) * 1000, 1)
            acc["dv_max"] = spread if acc["dv_max"] is None else max(acc["dv_max"], spread)
            resting = (amps is not None and amps < REST_A) or (amps is None and not charging and not discharging)
            if resting:
                state.rest_since = state.rest_since or now
                if now - state.rest_since >= REST_S and soc is not None:
                    if soc >= HIGH_SOC:
                        acc["dv_high"] = spread
                    elif soc <= LOW_SOC:
                        acc["dv_low"] = spread
            else:
                state.rest_since = None
        self._capacity(d, psn, bat, state, soc, watts, amps, celsius, charging, discharging, measured, dt, now)
        return watts if measured else None

    def _capacity(self, d: Any, psn: str, bat: Any, state: PackState, soc: float | None, watts: float, amps: float | None, celsius: float | None, charging: bool, discharging: bool, measured: bool, dt: float, now: float) -> None:  # noqa: PLR0913
        if soc is None:
            return
        direction = 1 if charging else -1 if discharging else 0
        seg = state.segment
        if seg is not None and ((direction and direction != seg.direction) or (not direction and now - seg.last > CAPACITY_PAUSE)):
            if (result := seg.result()) is not None:
                self._add_event(f"{d.name}/{getattr(bat, 'name', psn)}", psn, "capacity_test", **result)
            state.segment = seg = None
        if not direction:
            return
        if seg is None:
            state.segment = seg = CapacitySegment(direction, soc, soc, last=now)
        seg.soc = soc
        seg.last = now
        seg.wh += watts * dt / 3600
        seg.seconds += dt
        seg.measured &= measured
        if celsius is not None:
            seg.t_sum += celsius * dt
        if amps is not None:
            seg.a_sum += amps * dt

    # --- diagnostics -----------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        return {
            "folder": str(self.folder),
            "day": self.day.isoformat(),
            "inverters": {acc.get("name", sn): {"hours": round(acc["s"] / 3600, 2), "reconnects": acc["reconnects"], "flash_writes": acc["flash_writes"]} for sn, acc in self.inverters.items()},
            "packs": len(self.packs),
            "room_sensor": self.room_sensor or None,
            "pending_events": len(self._events),
            "backfill": self._meta.get("backfill"),
        }
