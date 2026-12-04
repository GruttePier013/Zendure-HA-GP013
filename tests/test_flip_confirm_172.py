"""1.7.2: a change of direction waits for a second P1 value; the end of the charge delay starts a cycle."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

from custom_components.zendure_ha.const import ManagerMode, SmartMode
from tests.test_manager_dispatch import _make_manager_harness

T0 = datetime(2026, 11, 28, 10, 53, 19)


def _dev(home_in: int = 0, home_out: int = 0) -> SimpleNamespace:
    return SimpleNamespace(homeInput=SimpleNamespace(asInt=home_in), homeOutput=SimpleNamespace(asInt=home_out), slew=SimpleNamespace(pending=False))


def _manager(charging: int = 0, discharging: int = 0):  # noqa: ANN202
    m = _make_manager_harness()
    m.operation = ManagerMode.MATCHING
    m.charge = [_dev(home_in=charging)] if charging else []
    m.discharge = [_dev(home_out=discharging)] if discharging else []
    m.devices = [*m.charge, *m.discharge]
    m._flip_first = None
    return m


def test_a_single_import_spike_while_charging_changes_nothing() -> None:
    """28 November 10:53:19: L1 charged 458 W, one P1 value of 713 W (setpoint +255 W), the next value 114 W."""
    m = _manager(charging=458)
    assert m._flip_guard(713, 255, T0) is True  # the first value: the commands stay
    assert m.followup_needed(0)  # a cycle follows after RAMP_INTERVAL
    assert m._flip_guard(114, -344, T0 + timedelta(seconds=1)) is False  # back to charging: nothing to do
    assert m._flip_first is None


def test_a_real_load_changes_direction_one_second_later() -> None:
    m = _manager(charging=458)
    assert m._flip_guard(2100, 1640, T0) is True
    assert m._flip_guard(2080, 1620, T0 + timedelta(seconds=0.5)) is True  # too soon: still one value
    assert m._flip_guard(2090, 1630, T0 + timedelta(seconds=1)) is False  # confirmed
    assert m._flip_first is None


def test_an_export_spike_while_discharging_waits_too() -> None:
    """1.7.4: discharge -> charge waits FLIP_CONFIRM_CHARGE s (the overshoot of a discharger lasts 4-6 s)."""
    m = _manager(discharging=900)
    assert m._flip_guard(-800, -300, T0) is True
    assert m._flip_guard(-820, -320, T0 + timedelta(seconds=1)) is True
    m.discharge[0].homeOutput.asInt = 0  # it ramped down during the wait: the request stays
    assert m._flip_guard(-820, -320, T0 + timedelta(seconds=3)) is True
    assert m._flip_guard(-820, -320, T0 + timedelta(seconds=SmartMode.FLIP_CONFIRM_CHARGE)) is False


def test_no_wait_when_the_current_direction_delivers_nothing() -> None:
    """A turn back while the new direction is still starting (measured 0 W) is not held."""
    m = _manager()
    assert m._flip_guard(713, 255, T0) is False
    m = _manager(charging=SmartMode.FLIP_MIN_W - 1)
    assert m._flip_guard(713, 255, T0) is False


def test_a_forgotten_first_value_starts_again() -> None:
    m = _manager(charging=458)
    assert m._flip_guard(713, 255, T0) is True
    later = T0 + timedelta(seconds=SmartMode.FLIP_CONFIRM_MAX + 1)
    assert m._flip_guard(713, 255, later) is True  # too old: this value is a new first one
    assert m._flip_first[1] == later


def test_manual_mode_is_not_held() -> None:
    m = _manager(charging=458)
    m.operation = ManagerMode.MANUAL
    assert m._flip_guard(713, 255, T0) is False


def test_the_charge_delay_asks_for_a_followup_cycle() -> None:
    """28 November 11:08:12: the charge delay ended at 572 W export, the next cycle came 1 s later (watchdog)."""
    m = _manager()
    m.charge_waiting = True
    assert m.followup_needed(0)
    m.charge_waiting = False
    assert not m.followup_needed(0)
