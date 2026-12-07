import math

import pytest

from voltcage import envelope as E


def test_limit_at_800v_88c_is_280():
    assert E.current_limit(800.0, 88.0) == pytest.approx(280.0)


def test_480a_request_clamps_to_280_at_88c():
    assert E.clamp_setpoint(480.0, 800.0, 88.0) == pytest.approx(280.0)


def test_800v_25c_current_cap_binds_not_power():
    # 350000/800 = 437.5 A > I_MAX, so the 400 A cap is the limit
    assert 350000 / 800.0 == 437.5
    assert E.current_limit(800.0, 25.0) == 400.0


def test_1000v_power_cap_350a_and_overvolt_trip():
    assert E.current_limit(1000.0, 25.0) == pytest.approx(350.0)
    assert E.check_trip(1000.0, 0.0, 1e9, 25.0) == "OVERVOLT"


def test_zero_voltage_uses_current_cap():
    assert E.current_limit(0.0, 25.0) == 400.0


def test_gfci_boundary():
    assert E.check_trip(400.0, 45.0, 1e9, 25.0) == "GFCI"
    assert E.check_trip(400.0, 30.0, 1e9, 25.0) == "NONE"
    assert E.check_trip(400.0, 30.001, 1e9, 25.0) == "GFCI"


def test_imd_boundary_at_800v():
    assert E.check_trip(800.0, 0.0, 80000.0, 25.0) == "NONE"
    assert E.check_trip(800.0, 0.0, 79999.0, 25.0) == "IMD"


def test_imd_with_nonpositive_voltage_uses_800():
    assert E.check_trip(0.0, 0.0, 79999.0, 25.0) == "IMD"
    assert E.check_trip(0.0, 0.0, 80000.0, 25.0) == "NONE"
    assert E.check_trip(-5.0, 0.0, 80000.0, 25.0) == "NONE"


def test_thermal_boundary():
    assert E.check_trip(400.0, 0.0, 1e9, 94.999) == "NONE"
    assert E.check_trip(400.0, 0.0, 1e9, 95.0) == "THERMAL"


def test_trip_priority_order():
    assert E.check_trip(900.0, 99.0, 1.0, 99.0) == "GFCI"
    assert E.check_trip(900.0, 0.0, 1.0, 99.0) == "IMD"
    assert E.check_trip(900.0, 0.0, 1e9, 99.0) == "THERMAL"
    assert E.check_trip(800.0, 0.0, 1e9, 25.0) == "NONE"


def test_thermal_factor_points():
    assert E.thermal_factor(25.0) == 1.0
    assert E.thermal_factor(84.999) == 1.0
    assert E.thermal_factor(85.0) == 1.0
    assert E.thermal_factor(90.0) == pytest.approx(0.5)
    assert E.thermal_factor(94.999) == pytest.approx(0.0001, abs=1e-6)
    assert E.thermal_factor(95.0) == 0.0
    assert E.thermal_factor(120.0) == 0.0


@pytest.mark.parametrize("req", [float("nan"), -1.0, -0.001])
def test_clamp_rejects_nan_and_negative(req):
    assert E.clamp_setpoint(req, 400.0, 25.0) == 0.0


def test_clamp_passes_below_limit():
    assert E.clamp_setpoint(100.0, 400.0, 25.0) == 100.0
    assert E.clamp_setpoint(0.0, 400.0, 25.0) == 0.0


def test_limit_never_negative_and_zero_at_trip_temp():
    assert E.current_limit(400.0, 95.0) == 0.0
    assert E.current_limit(400.0, 200.0) == 0.0


def test_cp_states():
    assert E.CP_STATES == {"STATE_A": 12.0, "STATE_B": 9.0, "STATE_C": 6.0,
                           "STATE_E": 0.0, "STATE_F": -12.0}


def _vec(v, t, g, imd, req):
    return {"voltage_v": v, "temp_c": t, "gfci_ma": g, "imd_ohm": imd, "req_a": req,
            "limit_a": E.current_limit(v, t), "clamped_a": E.clamp_setpoint(req, v, t),
            "trip": E.check_trip(v, g, imd, t)}


def test_compare_vectors_clean_and_precision_tolerance():
    vecs = [_vec(800, 88, 0, 1e9, 480), _vec(1000, 25, 45, 1e9, 10), _vec(0, 25, 0, 1e9, 5)]
    assert E.compare_vectors(vecs) == []
    vecs[0]["limit_a"] = round(vecs[0]["limit_a"], 3)  # limited print precision
    assert E.compare_vectors(vecs) == []


def test_compare_vectors_detects_mismatch():
    bad = _vec(800, 88, 0, 1e9, 480)
    bad["clamped_a"] = 480.0
    bad["trip"] = "GFCI"
    m = E.compare_vectors([bad])
    assert len(m) == 2 and any("clamped_a" in x for x in m) and any("trip" in x for x in m)


def test_compare_vectors_missing_keys_reported():
    assert E.compare_vectors([{"voltage_v": 1}])
    assert E.compare_vectors(["x"])
    assert not math.isnan(E.current_limit(1.0, 1.0))


# ---- boundary tests -------------------------------------------------------

def test_overvolt_boundary_800v():
    assert E.check_trip(800.0, 0.0, 1e9, 25.0) == "NONE"
    assert E.check_trip(800.001, 0.0, 1e9, 25.0) == "OVERVOLT"


def test_derate_starts_at_85c():
    assert E.thermal_factor(85.0) == 1.0
    assert E.thermal_factor(85.001) < 1.0
    assert E.current_limit(400.0, 85.0) == pytest.approx(400.0)
    assert E.current_limit(400.0, 85.001) < 400.0


def test_clamp_at_exact_400a_limit():
    # at 800 V, 25 C the limit is exactly I_MAX = 400 A
    assert E.current_limit(800.0, 25.0) == 400.0
    assert E.clamp_setpoint(400.0, 800.0, 25.0) == 400.0
    assert E.clamp_setpoint(400.001, 800.0, 25.0) == 400.0


def test_imd_threshold_at_400v():
    # 100 ohm/V * 400 V = 40 kOhm
    assert E.check_trip(400.0, 0.0, 39999.999, 25.0) == "IMD"
    assert E.check_trip(400.0, 0.0, 40000.0, 25.0) == "NONE"


# ---- non-finite fail-safe -------------------------------------------------

NON_FINITE = [float("nan"), float("inf"), float("-inf")]
# sane baseline: v, gfci_ma, imd_ohm, t
BASE = [400.0, 0.0, 1e9, 25.0]


@pytest.mark.parametrize("bad", NON_FINITE, ids=["nan", "inf", "-inf"])
@pytest.mark.parametrize("idx", range(4), ids=["volts", "gfci", "imd", "temp"])
def test_check_trip_non_finite_input_is_sensor(idx, bad):
    args = list(BASE)
    args[idx] = bad
    assert E.check_trip(*args) == "SENSOR"


def test_check_trip_sensor_wins_over_other_faults():
    assert E.check_trip(900.0, 99.0, 1.0, float("nan")) == "SENSOR"
    assert E.check_trip(float("nan"), 99.0, 1.0, 99.0) == "SENSOR"


@pytest.mark.parametrize("bad", NON_FINITE, ids=["nan", "inf", "-inf"])
def test_thermal_factor_non_finite_is_zero(bad):
    assert E.thermal_factor(bad) == 0.0


@pytest.mark.parametrize("bad", NON_FINITE, ids=["nan", "inf", "-inf"])
def test_current_limit_non_finite_is_zero(bad):
    assert E.current_limit(bad, 25.0) == 0.0
    assert E.current_limit(400.0, bad) == 0.0
    assert E.current_limit(bad, bad) == 0.0


@pytest.mark.parametrize("bad", NON_FINITE, ids=["nan", "inf", "-inf"])
def test_clamp_non_finite_is_zero(bad):
    assert E.clamp_setpoint(bad, 400.0, 25.0) == 0.0
    assert E.clamp_setpoint(100.0, bad, 25.0) == 0.0
    assert E.clamp_setpoint(100.0, 400.0, bad) == 0.0


def test_finite_behaviour_unchanged_extremes():
    assert E.current_limit(5e-324, 25.0) == 400.0  # no overflow error
    assert E.clamp_setpoint(1e300, 400.0, 25.0) == 400.0
