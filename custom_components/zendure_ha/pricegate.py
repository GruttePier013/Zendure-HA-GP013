"""Price gate (1.7.5): smart mode only at or above a price threshold.

The manager compares the current import price with a threshold (EUR/kWh). At or above the threshold the selected
smart mode runs as usual (the batteries cover the house). Below it the manager switches to a cheaper mode:
charge only, store solar or off. The integration decides nothing about the value of energy: the threshold comes
from the number entity "Price threshold" or from any entity (sensor, input_number, an attribute), set by hand,
by an automation or by an external forecaster.

The logic below is pure (no Home Assistant) so that it can be tested.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# below modes (select "price_gate"); "off" = the gate is not used
GATE_OPTIONS = {0: "off", 1: "charge", 2: "store_solar", 3: "standby"}

STATE_OFF = "off"  # gate not used, or the selected mode is not smart
STATE_NORMAL = "normal"  # price at or above the threshold: the selected mode runs
STATE_BELOW = "below"  # price below the threshold: the below mode runs
STATE_FALLBACK = "fallback"  # threshold source unavailable, the last threshold is used
STATE_NO_DATA = "no_data"  # no price or no threshold: the selected mode runs

GATE_DEFAULTS = {
    "hysteresis": 0.005,  # EUR/kWh around the threshold
    "min_hold": 15,  # minutes in one state before it may change
    "fallback": 90,  # minutes the last threshold is used when the source is unavailable
}


def to_eur_per_kwh(value: Any, unit: str | None) -> float | None:
    """A price as EUR/kWh; ct/kWh (or c/kWh, cent/kWh) is divided by 100. None when it is not a number."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:  # NaN
        return None
    u = (unit or "").lower().replace(" ", "")
    if u.startswith(("ct", "c/", "cent")):
        number /= 100
    return number


@dataclass
class PriceGate:
    """Hysteresis, minimum hold time and fall back around a price threshold."""

    hysteresis: float = GATE_DEFAULTS["hysteresis"]
    min_hold_s: float = GATE_DEFAULTS["min_hold"] * 60
    fallback_s: float = GATE_DEFAULTS["fallback"] * 60
    below: bool = False
    since: float | None = None  # time of the last change (monotonic seconds)
    last_threshold: float | None = None
    last_threshold_time: float | None = None
    state: str = STATE_NO_DATA
    threshold: float | None = None  # the threshold of the last evaluation

    def evaluate(self, price: float | None, threshold: float | None, now: float) -> bool:
        """Return True when the below mode should run."""
        fallback = False
        if threshold is not None:
            self.last_threshold, self.last_threshold_time = threshold, now
        elif self.last_threshold is not None and self.last_threshold_time is not None and now - self.last_threshold_time <= self.fallback_s:
            threshold, fallback = self.last_threshold, True
        self.threshold = threshold

        if price is None or threshold is None:
            # no data: the selected mode runs (never keep the batteries from the house on missing data)
            self._set(below=False, now=now, force=True)
            self.state = STATE_NO_DATA
            return False

        want = self.below
        if price >= threshold + self.hysteresis:
            want = False
        elif price < threshold - self.hysteresis:
            want = True
        self._set(want, now)
        self.state = STATE_FALLBACK if fallback else (STATE_BELOW if self.below else STATE_NORMAL)
        return self.below

    def _set(self, below: bool, now: float, force: bool = False) -> None:
        if below == self.below:
            return
        if not force and self.since is not None and now - self.since < self.min_hold_s:
            return
        self.below, self.since = below, now
