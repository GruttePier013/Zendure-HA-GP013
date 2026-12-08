# Changelog

All notable changes to **Zendure HA-GP013**, newest first.

Zendure HA-GP013 started from [Zendure-HA](https://github.com/Zendure/Zendure-HA) 1.4.4 by [fireson](https://github.com/fireson) and contributors. Many thanks for that foundation. Since 1.5.0 this project follows its own path, with its own control logic, settings and releases. 1.5.0 lists what differs from Zendure-HA 1.4.4. Changes in Zendure-HA after 1.4.4 are adopted where they fit, and noted here.

Effects in brackets come from the simulation (`scripts/compare_smart_mode.py`, three SolarFlow 2400 AC+ with measured ramp, latency and losses), not from measurements in a house.

## [1.7.5] - 2026-12-08

### Added
- **Price threshold** (optional, off by default): with *Smart matching* chosen, the batteries cover the house only when the import price is at or above a threshold (EUR/kWh); below it the manager runs a cheaper mode: *Smart charge only* (solar surplus still charges, the house runs on the grid), *Store solar* or *Standby*. Discharging at a price below what the stored energy cost (charge price / efficiency + wear) loses money; the threshold keeps the energy for the expensive hours.
  - Select **Price threshold: below** (off / charge / store_solar / standby) and number **Price threshold** (€/kWh, settable by an automation).
  - *Configure → Price threshold*: price entity (EUR/kWh or ct/kWh), optional threshold entity (any sensor / input_number / number, optional attribute) that overrules the number, hysteresis (0.005 €/kWh), minimum time in one state (15 min) and fall back (the last threshold for 90 min when the source is unavailable).
  - Without a price or threshold the chosen mode runs. Only *Smart matching* is gated; the operation select keeps showing what you chose.
  - Diagnostic sensors **Price threshold state**, **Price threshold active**, **Price threshold: current price**; events `price_gate` and `mode_change` (with `source=price_gate`).

## [1.7.4] - 2026-12-04

From the wear log of 29 November - 4 December and the recordings of 28 November, 2 December (from 16:09) and 3 December (from 21:39), 1.7.3.

### Fixed
- **A battery charged from the grid after sunset.** 2 December 16:09-16:52, six times: a load switched off, the discharger (L2) overshot and 250-740 W was exported for 1-3 s; the settle guard (1.7.1) then held the "commanded total" of all devices, which included a stale -406 W of L3 (98 %, standby, for 43 minutes). With L2 at about +350 W that total was negative, so the hold turned the house demand of +372 W into a charge request; `flip_confirm` confirmed it 2 s later and L1 (95 %, the charge role) was woken with -406 W. By the time it had connected (11 s) L2 was at 0 W and L1 charged from the grid (+700 W import), then everything turned back. Each time a wake, a relay start, two AC switches and a restart of L2.
  - The settle guard now takes the command of a device that is still on its way and the *measured* power of the others, and a hold never turns the direction the measured setpoint asks for (25 of 143 holds on 2 December did).
  - A standby device that delivers nothing loses a command of any size after `RESIDUAL_STALE` (60 s); before only commands below `POWER_START`.
  - Discharge → charge waits `FLIP_CONFIRM_CHARGE` (5 s, was 0.8 s): the export of an overshooting discharger lasts 4-6 s (report lag and ramp). During the wait the dischargers ramp down to 0 W (no battery energy to the grid), no charger is started; when the export was their own overshoot the next cycle sees import and they resume. Charge → discharge stays at 0.8 s.
  - When no more sun is expected today (solar forecast, `sun_low`), the charge delay is at least `SUN_LOW_CHARGE_DELAY` (60 s) and a big export does not shorten it.
  - A device that is almost full (`NEAR_FULL_ROOM`, 5 % below socSet) is started for charging only after the others, also when it has the charge role.
- **A charger switched to output and back each time the discharger started.** Chargers were stopped with a discharge command of 0 W, which set their AC mode to output; the next charge set it back to input. 60 of the 154 AC switches of L2 were undone within 30 s. A charger now stops with a charge command of 0 W and stays in input mode (it can then also resume in about 2 s instead of a relay start of 9-13 s).
- **A sleeping device was woken by the preparation of its role.** The command that put it in the AC mode of its role set smartMode 1 (awake, ~30 W) without a wake event and switched its AC mode for nothing (26 of 262 AC switches); the next sleep looked like a second one (34 double sleep events). A sleeping device is no longer prepared; a command that wakes it is logged as `wake`, also at 0 W.

### Added
- **Minimum surplus to start charging** (*Configure → Power control*, default 150 W, 0 = as before): while no battery charges, charging only starts at this much export; a battery that already charges keeps taking a smaller surplus. 30 November - 2 December around noon at low SoC and little sun: 55-88 % of all relay starts and AC switches of the day were between 10 and 15 h, charging starts for 51-95 W, each with a start of 9-13 s and a charge efficiency of about 91 % (94-95 % at high power).
- **Spike hold**: the first P1 value of a jump in import of at least *Peak detection* (`jump_w`, 400 W) waits for the next value (only with P1 values at least every 2.5 s, only in the smart modes, never twice in a row). 3 December 21:54:44 and 22:53:24: one value of +812 / +638 W, the next second +195 / +44 W; the control sent 1213 / 1177 W, the inverter reached ~1100 W 4-6 s later and exported 666 / 377 W. A real load is followed one second later. Events `p1_spike_hold` and `p1_spike_end` (`result=gone` or `load`).

### Changed
- **Small steps at most every 5 s.** A running device gets a change of less than `SMALL_STEP_W` (100 W) in the same direction at most `SMALL_STEP_INTERVAL` (5 s) after its last command; starts, stops, changes of direction, the step to the hold power of the minimum run time and every larger change go at once. With a fluctuating load 288-339 commands an hour were sent, 20-23 % of them below 60 W within 5 s of the previous one; the inverter follows 2-3 s late, so they chased a value that was gone (the tracking error was 10-13 W median anyway).
- **P1 recording columns sorted by name** (`d1`, `d2`, ... and the meta file): the order of the devices came from the Zendure cloud and changed between two restarts (2 December: d1 was L1, after 20:59 L3).

### Wear log (fixed)
- **Totals and events were lost at every restart.** Home Assistant does not unload the integration when it stops, so the totals since the last hourly save and the events of the last minutes were lost (days of 22.5-22.9 h; a flash write that is in the events file was missing in the wear log). The wear log and the P1 recording now write at the stop of Home Assistant.
- **Battery energy was the AC energy.** The SolarFlow reports the same values for its battery as for AC (`kwh_bat_in` = `kwh_ac_in` to the Wh). `kwh_bat_in` / `kwh_bat_out` are now the sum of the packs (current x voltage), so the conversion losses show (2 December: charging 93.8-94.7 %, discharging 91.9-95.0 %).
- **Faults that were a full or empty battery.** All 13 `faultLevel` events came within 7 s of `socLimit` 1 / 2 (full / empty). Such a fault level is now the event `soc_limit` (`limit=full` / `empty`) and is not counted in `faults`.
- **Heating**: the SolarFlow reports `heatState` for the inverter, not per pack; that value now counts for its packs (`heat_min` was always empty).
- Backfill: the last known capacity of a device from the meta file (a version written while the devices were loading had kWh 0: `kwh_nominal` 0 on 4 November).

## [1.7.3] - 2026-11-29

### Added
- **Device wear log** (*Configure → Logging, simulation and test data → Device wear log*, on by default, also on a new installation): what explains the lifetime and the degradation of the inverters and battery packs, written to `<config>/zendure_ha/device_wear_data/` (the folder is created by the integration):
  - `inverter_daily_<year>.csv`, one line per inverter per day: energy AC in / out and battery in / out; starts from 0 W split by their measured start time (`reconnects` > 4 s: the inverter connected to the grid again, most likely its relay; `resumes` faster) with the median start time; AC mode switches (direct ones apart); writes to the flash; sleeps; commands; hours idle awake / asleep and per power band; inverter temperature (min / mean / max, minutes above 45 and 55 °C); room temperature; faults; offline.
  - `pack_daily_<year>.csv`, one line per battery pack per day: Ah and Wh in / out, equivalent full cycles, depth of discharge per band (rainflow counting of the SoC, the open half cycles carried to the next day), hours per SoC band and at full / minimum SoC, temperature (hours above 35 and 45 °C), Ah charged below 10 and 5 °C, maximum current, minutes above 0.5C, cell spread (max − min cell voltage) at rest at high and at low SoC and the maximum, the SoH it reports, minutes heating.
  - `wear_events_<year>.csv`: reconnects and resumes (with their start time), AC mode switches, flash writes (which property), sleep / wake, faults, BMS cap, heating on / off, low temperature, offline / online, firmware changes, setting changes, and capacity tests: a continuous charge or discharge over at least 40 % SoC gives the real kWh per 100 %.
  - `wear_meta.json`: serial numbers, models, nominal capacity, first seen, firmware per unit, settings history, what was backfilled.
  - Room temperature: an optional sensor in the same settings step (*Temperature sensor of the room of the batteries*).
  - Sampled every second from the values the integration receives anyway (no extra requests). The totals of the day are kept in memory and in `.storage/zendure_ha.wear` (every hour and at shutdown, so restarts lose nothing); the CSV files are written once a day just after midnight, the events every 5 minutes. A day that was not finished because Home Assistant was not running at midnight is written at the next start.
  - On the first start the days from 1 November 2026 are filled once from the P1 recordings (energy, starts, AC switches, sleeps, commands, power bands, SoC bands, cycles per inverter; `backfilled=1`, the pack values such as temperature and cell voltage are not in those recordings).
- Event `flash_write` (with the property) for every write that reaches the flash of a device.

### Changed
- **P1 recordings in a sub folder**: `<config>/zendure_ha/p1_logging/` (p1, meta and events files). Existing recordings are moved there once at the first start of 1.7.3; the folder is created also on a new installation.

## [1.7.2] - 2026-11-29

From the recordings of 27 November 17:58-24:00 and 28 November 07:34-24:00 (1.7.1).

### Fixed
- **One P1 value changed the direction.** While charging, ten times on 28 November (10:00-14:00) one P1 value of 400-1069 W import came in, and the next second P1 was back at about 0 W. Each time the charger was stopped and a discharger started; 9-12 s later the charger started again: about 30 s off target, 3.9 Wh export and a device start each (39 Wh that day). The discharger that was still starting then often delivered into the export until the watchdog forced a cycle (10:53:19: 255 W into 680 W export).
  - Now the first P1 value that asks for the other direction (charge ↔ discharge) leaves all commands as they are, and a cycle `FLIP_CONFIRM` (0.8 s) later decides with the newest value (event `flip_confirm`). Only while the current direction is measured with at least `FLIP_MIN_W` (100 W); a first value older than `FLIP_CONFIRM_MAX` (3 s) is forgotten.
  - In the recordings 41 values asked for the other direction on 28 November: 19 were gone a second later, 22 were real (the second of waiting costs about 3.8 Wh in all). On 22 November 3 and 3.
- **The end of the charge delay waited for the next P1 change.** With a stable P1 the next cycle came only after `time_zero` (now 6 s) or from the watchdog: 14 times on 28 November 3-7 s more export after the delay (19 Wh). Now a cycle follows every `RAMP_INTERVAL` (1 s) while the delay holds.

Replay (`SLEEP_AFTER=5 READY_HOURS=17-19 CALIB=1 TIMEZERO=6 TIMEFAST=2 SM_P1_STDDEV_MIN=25`): 28 November |P1| 670 → 662 Wh, export 443 → 432 Wh; 27 November unchanged (no change of direction in the evening). The simulation does not show single P1 values as sharply as the meter, so the saving of the spikes is mostly missing there.

A stop of idle devices that still have a command in the ended direction was tried as well: all 8 such cases on 28 November followed a spike, and in the replay it gave 11 Wh more; it is not used.

## [1.7.1] - 2026-11-26

From the log of 26 November 13:23-13:41 (smart mode, changing clouds on, 10 warnings of the stale control watchdog) and the recordings of 22 and 23 November.

### Fixed
- **Cloud reserve stayed out while the others could not charge.** In the changing clouds mode the discharge role device (here L1, 96 %) is kept out of charging until the surplus is more than 95 % of what the other devices can take. That capacity was the nominal charge limit of every other online device, also when a device was full (SOCFULL) or held at its BMS cap. With L2 and L3 at a BMS cap of 135 / 334 W, and later both at 100 %, they still counted as 4800 W: at 1.2-2.3 kW export L1 stayed at 0 W, and the watchdog forced a cycle for nothing every few minutes.
  - Now a full device counts 0 W and a capped device its cap + probe (`BMS_PROBE_W`), as the fuse group already does. When no other device can take anything, the reserve charges at once (no `RESERVE_DELAY`); otherwise the 95 % / 85 % hysteresis and its delays stay as they were.
- **Fast following corrected twice while a device was still on its way.** Between two control cycles the fast following (`fast_track`) only adjusts devices with a report newer than their last command, but it also only counted the power on its way of *those* devices. A device that had just got a command was left out, so its coming power was given to the other device too, and the next cycle took it back. 22 November 16:43:59: L2 had 1212 W commanded and still gave 100 W, L3 1189 W and gave 1977 W, P1 161 W: L3 got 2138 W, a second later L2 296 W; L2 and L3 swung between 300 and 2200 W for 20 s (13 / 9 such swings on L2 / L3 that evening, 168 on 23 November). Now the power on its way of all devices running in that direction counts; which devices are adjusted is unchanged.

### Changed
- **No correction against P1 while a device is still on its way.** The setpoint is P1 plus the measured power of the devices; during a ramp the device reports run 2-3 s behind P1. 22 November 16:44:17 a 2.1 kW load switched off: the commands went 2411 → 292 → 948 → 702 → 76 → 399 W while the house used about 350 W, and at 948 W P1 still showed 1327 W export. Now, while a device reports more than `SETTLE_W` (200 W) away from its command, at most `SETTLE_MAX` (5 s) after it, a new total that goes against the current P1 (more discharge at export, less at import) keeps the commanded total (event `settle_hold`). A correction with P1 passes at once. Replay with `SLEEP_AFTER=5 READY_HOURS=17-19 CALIB=1`: 22 November |P1| 158 → 151 Wh (export 111 → 103 Wh, 14 holds), 23 November 300 → 301 Wh (48 holds). 100-300 W, 3-8 s and 25-100 W gave no better result.
- **Without a P1 meter the batteries go down to 0 W.** As before: after 1 minute a repair issue *The P1 meter sends no values* (it disappears when values arrive again), after 5 minutes the base load of the last 10 minutes (only ever less). New: from 10 minutes that power goes down linearly, at 30 minutes all inverters are at 0 W (`P1_STALE_RAMP`, `P1_STALE_ZERO`). 23 November 20:39-22:10 the P1 meter was offline for 1.5 h: L1 kept 960 W the whole time and went from 65 to 35 % (about 1.6 kWh), without knowing whether the house used it. The issue text says so; event `p1_fallback` now also gives `silent`.

## [1.7.0] - 2026-11-18

From the test of 18 November 12:13-12:14 (L1 turned by hand with both limits set, only the AC mode switched: −1490 → +1960 W in 15 s, through 0 W without a pause and without a start delay).

### Added
- **Direction change per inverter** (select in the controls of each zenSDK inverter): *Via 0 W* (default, as before) or *Direct*.
  - *Direct*: a running inverter that has to change direction gets the new AC mode and limit in one command; the limit of the old direction stays as it was in that command (as in the test) and is cleared by the next one. The slew limiter does not hold the change. The inverter ramps through 0 W by itself (about 230 W/s).
  - The manager offers such an inverter to the new direction first, before an idle one: no start delay of 9-11 s. When it is not needed, it stops as before.
  - The charge delay from discharging to charging stays; the inverter stops during it as before. Keeping it running through a short delay was simulated too: more export, no less import.
  - Event `dir_direct`.
  - Simulation (`CALIB=1 CONFIRM=1`, three SolarFlow 2400 AC+): |P1| −8 % on a spring day, −4 % with a pulsing hob and clouds, −1 % with changing clouds, ±1 % on the recorded evenings of 13, 15, 16 and the morning of 18 November, **+1 % on a November day** (more small changes of direction). Off by default.

### Not changed: the pause at 0 W stays 2 s
- `FLIP_MIN` 0.25 s instead of 2 s was simulated and is not used: no measurable gain, so the 2 s stay as a margin for the relay. Even with 0.25 s a change would be released only 1-2 s after the stop (a report within 1 s after the stop does not count, `MEASURE_LAG`), so at most about 1 s per change. Simulated (`CALIB=1 CONFIRM=1`): with three inverters no effect, because the roles let different inverters charge and discharge (4-11 changes of direction on one inverter a day). With one inverter (`NDEV=1`): −45 Wh import on a spring day (|P1| −0.6 %), −28 Wh with a pulsing hob (−2.2 %), no change on a November day and with changing clouds. Only charging → discharging gains: discharging → charging already waits the charge delay (2-60 s).

### Docs
- README restructured (contents, features, how it works, troubleshooting, FAQ); Dutch guide in `docs/HANDLEIDING.md`.
- Switching from Zendure-HA no longer uses *Remove* in HACS, which also removes the config entry in recent HACS / Home Assistant versions: mark Zendure-HA as not installed and download over the existing files; recovery steps if the entry was already removed.
- LICENSE: copyright line for GruttePier013 added next to the original notice.

### Simulation
- `NDEV=1` or `2` simulates fewer inverters. `DIRECT=1`, `STOP_W=<W/s>` (a stop is faster than a ramp: 1000 W/s with `CALIB=1`, measured 13-18 November) and `FLIP_MIN=<s>`. `CALIB=1` now includes `STOP_W=1000`.

## [1.6.9] - 2026-11-18

From the recordings of 13, 15 and 16 November (smart, manual and charge mode; 1.6.6 and 1.6.8).

### Changed
- **Power tolerance 15 W by default (was 5 W).** A device gets a new command only when it differs more than this from the measured power. At steady power the inverters follow their command within about ±5 W, so 5 W chased noise: on 16 November (a new installation with the default) 29 % of the commands changed less than 15 W, 949 commands an hour against about 390 on 13 and 15 November with 15 W. Replayed (13, 15, 16 November evenings): 20-30 % fewer commands, +9 to +14 Wh |P1| per evening. A saved value stays as it is.
- **Calm manual mode.** The manual power is shared by SoC, and the shares moved every cycle: 15 November 10:00-12:15, a fixed 6600 W charge, gave 183 commands an hour with steps of 20-50 W per device. Now a running device keeps its power while its new share differs less than 5 % of the manual power (at least 50 W) and the devices together deliver the manual power within that band. A new manual power, a start and a stop go through at once.
- The `p1_jump` event tells its `direction` (`import` / `export`). Jumps for a falling load already existed (83 of 211 jumps on 13-16 November were export); `p1_jump`, `bms_limit` and `bms_limit_end` are now listed as event types.

### Added
- **Changing clouds mode by hand.** The select *Changing clouds mode control* (Configuration of the Zendure Manager): *Auto* (detected, as before), *On*, *Off*. *On* / *Off* hold until *Auto* is chosen again; the detection keeps running. The binary sensor shows the mode in effect with the attributes `source` and `detected`; `cloud_on` / `cloud_off` events tell their `source`.
- **P1 target (clouds)** (Configuration, 0 to −500 W): the export margin while charging in the changing clouds mode, before the option *Export margin* in *Power control*. That option is gone from the menu; its saved value is the start value of the entity. The limits stay: at most the recent peak surplus, 0 when the batteries will not be full today. The meta file of a recording lists both P1 targets and the select under `entities`.
- **Battery (BMS) limit of a device.** When a device gives at least 150 W (or 10 %) less than a command of 300 W or more for 30 s, its measured power becomes its cap (event `bms_limit`). The manager plans with the cap: the fuse group limit, the optimal power and the start of another device use it, so the rest goes to the other devices. The device gets at most its cap + 100 W and a new command only when that changes by 100 W. The cap follows the BMS; it ends when the device gives the cap + 100 W for 10 s, reaches its limit or stops (`bms_limit_end`). 15 November 11:25-12:04 (full charge, taper from 85 % SoC) replayed: 12 cap events; no cap on 13, 15 (smart) and 16 November.

### Fixed
- **Stale control watchdog at the limit.** A device at its limit (or its BMS cap) no longer counts as "could still act". 16 November 17:39: three inverters at 2400 / 2200 / 2200 W, 892 W import, gave a WARNING and a forced cycle for nothing.

### Documentation
- README: what is new, and a visual overview of the Zendure Manager entities and all options (defaults, what they do, tips), with a diagram of the changing clouds mode control.

### Simulation
- `SM_<NAME>=<value>` sets any `SmartMode` constant, e.g. `SM_POWER_TOLERANCE=15`, `SM_RELEASE_LOOKBACK=90`.

## [1.6.8] - 2026-11-16

Taken over from Zendure-HA up to 1.4.6.

### Added
- **Fuse groups 600 W / 1200 W and 600 W / 2400 W** (Zendure-HA #1739). The options are renumbered; a saved choice is restored by its name, so it stays the same group.
- SF800 Pro2 in the list of supported devices (#1759).
- Names in all languages and icons for the raw device properties (AC/DC/PV status, OTA, IoT, smart mode, …) (#1760).

### Changed
- **Raw device properties go to the Diagnostic section** of the device (#1760). Error, grid state, max. charge limit and pack state stay in the main list. The entities keep their entity_id and stay enabled; only dashboards that are generated automatically no longer show them.
- **Store solar charges without the charge delay** (#1665). It never discharges, so there is no change of direction to wait for. A switch from store solar to another smart mode while charging starts no delay either (as from manual since 1.6.0).
- Test stack: `pytest-homeassistant[bluetooth]` 2026.11.0 instead of `pytest-homeassistant-custom-component` (#1750); ruff 0.17.3.

### Fixed
- An AB1000S on an SF800 was shown as an 8 kWh I8000 when the device reports packType 70 (#1765). packType 70 is only the I8000 on an SF4000.
- A restored number (manual power) could be overwritten with 0 right after the restore after a restart (#1764): the interface showed the old value, the manager used 0.
- A failing entity migration (target id already held by an old registry entry) no longer stops the setup of the other entities of that device (#1760).
- SoC limit state labels: 1 = full, 2 = limiting (#1738; also corrected in Dutch and French).

## [1.6.7] - 2026-11-06

### Changed
- **A big export ends the charge delay early.** From 1000 W export the wait before charging ends after 3 s. An inverter needs 9-12 s to start from 0 W anyway, so a longer wait only exports (5 November replayed: −40 Wh export; November day: +68 Wh).
- **"Batteries full today" with a band and hold time.** It needs 10 % more sun than free room, ends only when the sun is less than the room, and a changed verdict must hold for 10 minutes. On 5 November it changed three times in 12 minutes.
- Simulation: `CALIB=1` uses the start times measured on 4 and 5 November (discharge about 9 s, charge about 12 s from 0 W, after sleep as after standby; about 10 s more in the other AC mode).

### Fixed
- No "foreign write" for a late report of one of our own limits of the last 5 minutes (false alarm after a mode change).
- No `stop_abrupt` event when the power falls after our own 0 W command.

## [1.6.6] - 2026-11-04

### Changed
- The changing clouds mode ends at 4 edges or fewer (1.6.5: 3).

## [1.6.5] - 2026-11-04

### Changed
- **Background reader for zenSDK over HTTP.**
  - Each inverter's report is read on its own rhythm: every 2 s while active, every 30 s while idle.
  - Before, the control cycle read the report and its command then waited 0.5 s, the minimum gap between two requests to the ESP32. Now a command goes out at once.
  - About 5 % less import + export on a November day, 4-5 % less with cooking and clouds.
- **Roles on the usable SoC.** The discharge role compares the SoC above minSoc, the charge role the room below socSet.
- **Role guard.**
  - A discharger less than 10 points above its lower limit hands the role over at once, without margin or hold time, to a device that leads by at least 3 points.
  - The same applies to a charger near its upper limit.
  - Together with the next item, the discharger is no longer almost empty while another inverter is clearly fuller (November day: 41 → 0 minutes).
- **No cloud reserve on an almost empty inverter.** It may charge instead.
- **Changing clouds mode with hysteresis.** It goes on at 6 edges in 10 minutes and off at 4 or fewer, or when the sun is gone. Before, it flapped between 6 and 5 edges, sometimes within seconds (about 40 % fewer on/off switches).
- **Charge delay 10 s instead of 60 s** on days the solar forecast says the batteries will not be full.

### Fixed
- The meta file of the P1 recording got an entry with kWh 0 and default limits at every restart. It is now written after the first control cycle.

## [1.6.4] - 2026-11-03

### Fixed
- Blocking call warning "read_text … manifest.json inside the event loop" when options were saved during a P1 recording. The version now comes from the integration loader.

## [1.6.3] - 2026-11-03

### Changed
- **Idle inverters sleep after 10 minutes by default** (was off).
  - A value that was saved before is kept.
  - About 64 % less own use of idle inverters, about 0.85 kWh a day in November.

### Added
- **Ready hours for the discharger** (*Multiple inverters*, e.g. `7-9,12-13,17-19`, empty = always awake).
  - Outside these hours the discharger may sleep too.
  - At the start of such an hour it is woken (smartMode 1 at 0 W).
  - About 120 Wh a day more left in the batteries in November.

## [1.6.2] - 2026-11-03

### Added
- **Solar forecast** (options menu *Solar forecast*, optional). It reads a Solcast "forecast today" sensor (hours from now added up from `detailedHourly` / `detailedForecast`) or a "remaining today" sensor.
  - **Batteries will not be full today:** no export margin during changing clouds and no negative P1 target, so every Wh is stored. Up to 150 Wh a day in winter with a −50 W target, 20-60 Wh with 0 W. Never worse in spring or summer.
  - **No more sun today:** the inverter with the charge role is made ready to discharge, so no inverter waits to charge after sunset.
  - Event `solar` when the verdict changes.

### Changed
- **Fast confirmation of 0 W after a stop** (zenSDK over HTTP). The report is read every second until it shows 0 W, so a change of direction is released sooner (about 10 % less import with cooking while charging, 4-5 % fewer commands).
- **AC mode and new limit in one command** when the inverter is at 0 W, commanded and measured. This saves 1 s and one request. While it still reports power, the mode is switched at 0 W first.

## [1.6.1] - 2026-11-03

### Added
- Sensor *P1 values per minute* (Zendure Manager, diagnostic), with the source (`ws_v2`, `v1`, `sensor`) as attribute.

## [1.6.0] - 2026-11-03

### Removed
- **The integration's own ramp limit (slew rate).** The SolarFlow 2400 AC+ ramps by itself (about 250 W/s, measured).
  - Removed settings: *Slew limiter*, *Ramp up*, *Ramp down*, *Faster ramp*. Removed entities: *Devices ramping*, *Slew factor*, *Slew active*. Migration and entity registry are cleaned up automatically.
  - What stays: a change of direction through a confirmed 0 W with its delay, and the minimum run time (menu *Direction change protection*).
  - Mode off sends 0 W at once.

### Added
- **Peak detection** (*Power control*, default 400 W, 0 = off).
  - A cycle starts at once when import or export grew by the threshold since the last cycle. This works both ways and also right after a cycle.
  - A load that builds up is seen at the first 400 W.
  - The batteries' own response never counts as a jump.
  - 9-16 % less import while cooking, about 7 % on a November day, no extra relay starts. Event `p1_jump`.
- Sensor *Devices asleep*. *Devices idle* now counts awake idle inverters only. The activity shows *Asleep*.

### Fixed
- **From manual charging to a smart mode the charging stopped and started again.** The charge delay now counts as passed when the batteries are already charging.
- A mode change runs the first cycle at once with the last P1 value, when that value is at most 2 s old.

## [1.5.9] - 2026-11-02

### Added
- **Sleep when idle** (*Multiple inverters*, minutes, 0 = off).
  - An idle inverter goes to smartMode 0: about 5 W instead of 30 W. The next command wakes it.
  - The discharger and the cloud reserve stay awake.
  - About 24 % less own use in an evening.
- **P1 meter without values.**
  - After 60 s a Repairs issue appears; the batteries keep their power.
  - After 5 minutes they fall back to the base load or surplus of the last 10 minutes, only ever less.
- **Second controller detection.** Limits changed by someone else (Zendure app energy plan, another integration) 5 times in 15 minutes give a Repairs issue naming the inverters.

### Fixed
- No control cycle for up to 11 s after switching from off to smart.

## [1.5.8] - 2026-11-02

### Added
- **P1 target (band)**, a number entity from −200 to +200 W.
  - With a negative target, small export is not corrected while charging or idle, and import is corrected at once.
  - The band never applies while discharging, so no stored energy goes to the grid.
  - About 28 % less import and 40 % fewer commands with a −50 W target on sunny days.

### Fixed
- A small command (e.g. 19 W) stayed on a standby inverter after a hand-over and blocked a quick start in the other direction.
- A change of direction that was no longer needed stayed open, with a false "slow" warning.
- The P1 recording showed all inverters offline when a line was written during a cycle.

## [1.5.7] - 2026-11-02

### Added
- **Recording with the control state.** Per line: mode, setpoint, net demand, P1 age and source, cloud mode, charge delay, cycle data and roles, plus per inverter SoC, activity, power and command.
- **Meta file** per day with versions, devices, fuse groups and settings, without secrets.
- **Events file** per day: changes of direction, commands, mode changes, cloud mode, back-off, online/offline, role changes, abrupt stops, watchdog.
- Warning for slow changes of direction (> 15 s), saying what the inverter waits for.
- **Watchdog.** More than 300 W import or export for 10 s while nothing happens logs the state and forces a cycle.
- Recordings are written in batches. Older days are compressed, and the folder is kept below 200 MB.

## [1.5.6] - 2026-11-02

### Fixed
- **A hanging control cycle stopped the control.** A cycle is now stopped after 20 s, the lock is always released, and the log says where it was waiting.

### Added
- Diagnostics section `control`: P1 values, last cycle, failed and stopped cycles, last error.

## [1.5.5] - 2026-11-02

### Changed
- **Operation modes renamed** to `off`, `manual`, `smart`, `discharge`, `charge`, `store_solar` (were `smart_discharging`, `smart_charging`). **Automations that set the old names must be updated.**

### Added
- **P1 recording as test data**, every P1 value with the battery power, until midnight (*Logging, simulation and test data*).

## [1.5.4] - 2026-11-02

### Changed
- **Cloud detection follows the sun.**
  - An edge is half of the recent peak surplus, between 300 and 800 W, so clouds are also seen with little sun.
  - Without sun (below 200 W surplus) there is no cloud mode.
- **During changing clouds:**
  - The export margin applies only while charging.
  - Charging resumes after 10 s instead of 60 s.
  - Another inverter starts only for more than 150 W.
  - About 26 % less import and 29 % less export with 1000 W of PV.

## [1.5.3] - 2026-11-02

### Fixed
- HomeWizard API v2 failed with "Missing Authority Key Identifier" on Python 3.13+.
- Device settings (fan, LED, grid reverse, …) did not move to the configuration section.

### Changed
- The settings overview shows how the P1 meter is read (API v1/v2, token, answering) in the language of Home Assistant.
- Dutch names *Opladen* / *Ontladen*.

## [1.5.2] - 2026-11-02

### Added
- **HomeWizard P1 meter read directly**: API v2 WebSocket (every telegram) or API v1 every second, with the sensor as fallback. About 53 % less import with changing clouds than with the 5 s HomeWizard integration.
- **zenSDK inverter followed to a new address**: via mDNS without the serial in its name, a manual address that no longer answers, or a search of the /24 network.

### Changed
- *Lifetime* is now *Multiple inverters (spread & roles)*, and *Load per device* is now *Spread threshold*.

## [1.5.1] - 2026-11-02

### Added
- **Fast adjustment between cycles.** Every P1 update adjusts inverters that already run in the right direction, without starts, stops or mode changes.
- **Changing clouds mode.**
  - Aims at a small export (export margin, default 100 W).
  - Keeps the discharger ready in output mode.
  - The reserve charges too at a big surplus.
  - Sensor *Changing clouds mode*.
- Role sensors show the device and what it does now. Sensors *Activity* and *Role* per inverter, and *Devices not responding*.
- About 58 % less import than Zendure-HA 1.4.4 with changing clouds.

### Changed
- Spread threshold 85 % (70 % during changing clouds): fewer inverters at part load.
- **AC mode switch in clean steps:** 0 W, then the mode, then the limit. The idle role holders are prepared in the AC mode of their role.
- A change of direction is released by a measured 0 W, at least 2 s and at most 6 s, instead of a fixed 5 s.

### Fixed
- zenSDK devices went offline because the MQTT subscriptions were missing (regression in 1.5.0).
- Offline only after HTTP failures *and* 5 minutes of MQTT silence.
- Better matching in mDNS discovery.
- Charge role with one device online.
- Counters stayed at 0.
- Repairs issues in cloud mode.
- Device address form after an upgrade.
- Separate issue for a guessed address.
- Removed the update listener (Home Assistant 2026.12 warning).
- The crossflow warning now needs 15 s instead of 5 cycles.

## [1.5.0] - 2026-11-01

First release of Zendure HA-GP013, compared to Zendure-HA 1.4.4.

### Added
- **Device life.**
  - Dynamic commands go to RAM (smartMode 1).
  - Unchanged values are not sent again, and persistent writes are coalesced.
  - The safe 0 W state is stored at most once per hour. Sensor *Flash writes*.
- **ESP32 protection.**
  - One request at a time per inverter, at least 0.5 s apart.
  - Back-off after failures, offline after 3 failures, Repairs issue after 5.
  - Idle inverters are polled every 30 s.
- **Multiple inverters.**
  - As few inverters as needed (spread threshold), with consolidation after 30 s and hand-overs in parallel.
  - A peak is answered by the ready inverter with the missing power, and fuse groups are respected.
- **Roles.**
  - The highest SoC discharges and the lowest charges.
  - A role moves only after the role margin and 5 minutes.
- **Direction change protection.**
  - Through 0 W with a pause, and a minimum run time.
  - A full or empty battery is followed.
- **Cadence.**
  - Matching follows P1 at the fast interval.
  - Manual mode at its own interval, mode off every 60 s.
- Peak shaving limit.
- Options menu with all settings.
- Fixed IP address per zenSDK inverter, optional zeroconf discovery.
- Diagnostic sensors, *Download diagnostics* (redacted), Repairs issues for unreachable inverters and MQTT.
- Translations in en, nl, de, fr, pl.

### Fixed
- Home Assistant 2026.8 deprecations (`async_get_device`, `via_device`).
- Invalid hostname for models with `+`.
- `power_get` on a failed request.
- Manual mode applied at once.
- `mqttSelect` back to cloud.
- `aggrOffGrid`.
- `p1_factor` for kW sensors.
- FuseGroup initialisation and restore order.
- Migration (exact entity ids, size limit, backups).
- Reconfigure merge.
- Time zone.
- BLE errors and non-ASCII Wi-Fi names.
- `zero_fast` in `finally`.
- No device dict at INFO.
- Temperature template.
- `ConfigEntryNotReady`.
- Non-blocking MQTT connect.
- In 1.4.4 a surplus charger was never released (sign error).
