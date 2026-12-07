"""Python mirror of the C safety envelope. The math must match the target exactly."""

from __future__ import annotations

import math
from typing import Any, Iterable

V_MAX = 800.0
I_MAX = 400.0
P_MAX_KW = 350.0
GFCI_TRIP_MA = 30.0
IMD_MIN_OHM_V = 100.0
T_DERATE_C = 85.0
T_TRIP_C = 95.0

#: IEC 61851-1 control-pilot positive-state voltages.
CP_STATES: dict[str, float] = {
    "STATE_A": 12.0,
    "STATE_B": 9.0,
    "STATE_C": 6.0,
    "STATE_E": 0.0,
    "STATE_F": -12.0,
}

VECTOR_KEYS = (
    "voltage_v", "temp_c", "gfci_ma", "imd_ohm",
    "req_a", "limit_a", "clamped_a", "trip",
)

TOLERANCE = 1e-3


def thermal_factor(t: float) -> float:
    """Linear derate between T_DERATE_C and T_TRIP_C."""
    if t < T_DERATE_C:
        return 1.0
    if t >= T_TRIP_C:
        return 0.0
    return (T_TRIP_C - t) / (T_TRIP_C - T_DERATE_C)


def current_limit(v: float, t: float) -> float:
    """Allowed current in A for pack voltage v and temperature t."""
    lim = I_MAX
    if v > 0:
        lim = min(lim, (P_MAX_KW * 1000.0) / v)
    lim *= thermal_factor(t)
    return max(lim, 0.0)


def check_trip(v: float, gfci_ma: float, imd_ohm: float, t: float) -> str:
    """Return first trip reason in priority order, or "NONE"."""
    if gfci_ma > GFCI_TRIP_MA:
        return "GFCI"
    imd_v = v if v > 0 else V_MAX
    if imd_ohm < IMD_MIN_OHM_V * imd_v:
        return "IMD"
    if t >= T_TRIP_C:
        return "THERMAL"
    if v > V_MAX:
        return "OVERVOLT"
    return "NONE"


def clamp_setpoint(req: float, v: float, t: float) -> float:
    """Clamp a requested current to the envelope. NaN or negative -> 0."""
    if math.isnan(req) or req < 0:
        return 0.0
    return min(req, current_limit(v, t))


def _num(d: dict[str, Any], key: str) -> float | None:
    try:
        return float(d[key])
    except (KeyError, TypeError, ValueError):
        return None


def compare_vectors(vectors: Iterable[dict[str, Any]]) -> list[str]:
    """Recompute each target-printed vector; return human-readable mismatches."""
    mismatches: list[str] = []
    for idx, vec in enumerate(vectors):
        if not isinstance(vec, dict):
            mismatches.append(f"#{idx}: not an object")
            continue
        v, t = _num(vec, "voltage_v"), _num(vec, "temp_c")
        g, imd = _num(vec, "gfci_ma"), _num(vec, "imd_ohm")
        req = _num(vec, "req_a")
        if None in (v, t, g, imd, req):
            mismatches.append(f"#{idx}: missing input keys {sorted(vec)}")
            continue
        exp_limit = current_limit(v, t)
        exp_clamp = clamp_setpoint(req, v, t)
        exp_trip = check_trip(v, g, imd, t)
        got_limit, got_clamp = _num(vec, "limit_a"), _num(vec, "clamped_a")
        if got_limit is None or abs(got_limit - exp_limit) > TOLERANCE:
            mismatches.append(f"#{idx}: limit_a got {vec.get('limit_a')!r} expected {exp_limit:.4f}")
        if got_clamp is None or abs(got_clamp - exp_clamp) > TOLERANCE:
            mismatches.append(f"#{idx}: clamped_a got {vec.get('clamped_a')!r} expected {exp_clamp:.4f}")
        if vec.get("trip") != exp_trip:
            mismatches.append(f"#{idx}: trip got {vec.get('trip')!r} expected {exp_trip!r}")
    return mismatches
