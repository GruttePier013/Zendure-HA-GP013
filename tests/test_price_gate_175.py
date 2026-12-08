"""1.7.5 price gate: smart at or above a price threshold, a cheaper mode below it."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.zendure_ha.const import ManagerMode
from custom_components.zendure_ha.manager import ZendureManager
from custom_components.zendure_ha.pricegate import (
    STATE_BELOW,
    STATE_FALLBACK,
    STATE_NO_DATA,
    STATE_NORMAL,
    PriceGate,
    to_eur_per_kwh,
)


def test_units() -> None:
    assert to_eur_per_kwh("0.31", "€/kWh") == pytest.approx(0.31)
    assert to_eur_per_kwh("31", "ct/kWh") == pytest.approx(0.31)
    assert to_eur_per_kwh("unavailable", None) is None
    assert to_eur_per_kwh(None, None) is None


def test_hysteresis_and_hold() -> None:
    gate = PriceGate(hysteresis=0.005, min_hold_s=900)
    assert gate.evaluate(0.30, 0.40, 0) is True and gate.state == STATE_BELOW
    # inside the band: keep
    assert gate.evaluate(0.402, 0.40, 300) is True
    # above the band but within the hold time
    assert gate.evaluate(0.45, 0.40, 600) is True
    # after the hold time
    assert gate.evaluate(0.45, 0.40, 901) is False and gate.state == STATE_NORMAL


def test_fallback_then_no_data() -> None:
    gate = PriceGate(min_hold_s=0, fallback_s=600)
    gate.evaluate(0.30, 0.40, 0)
    assert gate.evaluate(0.30, None, 300) is True and gate.state == STATE_FALLBACK
    # threshold gone too long: the chosen mode runs
    assert gate.evaluate(0.30, None, 1000) is False and gate.state == STATE_NO_DATA


def test_no_price_releases_at_once() -> None:
    gate = PriceGate(min_hold_s=3600)
    gate.evaluate(0.30, 0.40, 0)
    assert gate.evaluate(None, 0.40, 10) is False


@pytest.mark.parametrize(
    ("user", "below_option", "below", "expected"),
    [
        (ManagerMode.MATCHING, 1, True, ManagerMode.MATCHING_CHARGE),
        (ManagerMode.MATCHING, 2, True, ManagerMode.STORE_SOLAR),
        (ManagerMode.MATCHING, 3, True, ManagerMode.OFF),
        (ManagerMode.MATCHING, 1, False, ManagerMode.MATCHING),
        (ManagerMode.MATCHING, 0, True, ManagerMode.MATCHING),  # gate off
        (ManagerMode.MANUAL, 1, True, ManagerMode.MANUAL),  # only smart is gated
        (ManagerMode.MATCHING_DISCHARGE, 1, True, ManagerMode.MATCHING_DISCHARGE),
    ],
)
def test_gated_operation(user: ManagerMode, below_option: int, below: bool, expected: ManagerMode) -> None:
    fake = SimpleNamespace(user_operation=user, gate=PriceGate(below=below), priceGate=SimpleNamespace(value=below_option))
    assert ZendureManager._gated_operation(fake) == expected  # type: ignore[arg-type]
