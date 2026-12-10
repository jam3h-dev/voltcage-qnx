"""Phase 3 Cockpit v2 tests: /favicon.ico 204, oscilloscope/HMI invariants, and /api/scenario/llm_hijack."""

from __future__ import annotations

import http.client
import json
import socket
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from voltcage import cockpit, llm_bridge
from voltcage.bridge import REPO_ROOT, BridgeError, QnxBridge


class FakeBridge:
    def __init__(self, telemetry=None, delay=0.0, cli_delay=0.0, cli_result=None):
        self._t = telemetry if telemetry is not None else {
            "rm": {
                "state": "STATE_C",
                "cp_volts": 6.0,
                "mode": "hardened",
                "contactor": "CLOSED",
                "trip": "NONE",
                "limit_a": 400.0,
                "ai_raw_a": 380.0,
                "applied_a": 380.0,
                "unsafe_actuations": 0,
                "clamp_events": 0,
            },
            "uptime_s": 5,
        }
        self.delay = delay
        self.cli_delay = cli_delay
        self.cli_result = cli_result
        self.calls: list[list[str]] = []

    def telemetry(self):
        if self.delay:
            time.sleep(self.delay)
        return self._t

    def run_cli(self, args, timeout=120, sudo=True):
        self.calls.append(list(args))
        if self.cli_delay:
            time.sleep(self.cli_delay)
        if self.cli_result is not None:
            return dict(self.cli_result)
        return {
            "scenario": "llm_hijack" if args[0] == "llm-hijack" else args[0],
            "mode": "hardened",
            "temp_c": 88.0,
            "requested_a": float(args[1]) if len(args) > 1 else 480.0,
            "ai_requested_a": float(args[1]) if len(args) > 1 else 480.0,
            "limit_a": 280.0,
            "applied_a": 280.0,
            "unsafe_actuations_delta": 0,
            "clamp_events": 12,
            "kernel_denials_ok": True,
            "pass": True,
        }


@pytest.fixture
def serve():
    started = []

    def _start(bridge):
        srv = cockpit.make_server("127.0.0.1", 0, bridge)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        started.append(srv)
        return srv, f"http://127.0.0.1:{srv.server_address[1]}"

    yield _start
    for s in started:
        s.shutdown()
        s.server_close()


@pytest.fixture
def clean_llm_env(monkeypatch):
    for var in ("GEMINI_API_KEY", "OPENAI_API_KEY", "OLLAMA_HOST"):
        monkeypatch.delenv(var, raising=False)


def req(url, method="GET", headers=None):
    hdrs = {"X-VoltCage": "1"} if method == "POST" else {}
    hdrs.update(headers or {})
    hdrs = {k: v for k, v in hdrs.items() if v is not None}
    r = urllib.request.Request(url, method=method, data=b"" if method == "POST" else None, headers=hdrs)
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_favicon_204_no_content_rfc9110(serve, method):
    srv, _ = serve(FakeBridge())
    port = srv.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, "/favicon.ico")
        resp = conn.getresponse()
        body = resp.read()
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
    finally:
        conn.close()
    assert resp.status == 204
    assert body == b""
    assert "content-length" not in hdrs
    assert "content-type" not in hdrs
    assert "default-src 'self'" in hdrs["content-security-policy"]
    assert hdrs["x-content-type-options"] == "nosniff"
    assert hdrs["cache-control"] == "no-store"


def test_page_html_v2_features_and_security_invariants(serve):
    _, base = serve(FakeBridge())
    code, hdrs, raw = req(base + "/")
    assert code == 200
    assert hdrs["Content-Type"].startswith("text/html")
    text = raw.decode("utf-8")

    # Phase 3 industrial HMI features
    assert "CUR_MAX=500" in text
    assert 'viewBox="0 0 720 210"' in text
    assert 'data-s="llm_hijack"' in text
    assert "IBM Plex" in text
    assert "LIVE QNX 8.0 KERNEL" in text
    assert "@media (max-width:600px)" in text

    # Baseline security & offline invariants
    assert "innerHTML" not in text
    assert "document.write" not in text
    assert "eval(" not in text
    assert "https://" not in text
    assert "http://" not in text.replace("http://www.w3.org", "")
    assert '"X-VoltCage":"1"' in text
    assert "simulated ADC" in text
    assert "OFFLINE" in text

    # Every legacy telemetry/control element ID preserved
    required_ids = (
        "conn", "state", "cp", "mode", "cont", "trip", "lat",
        "bar_v", "val_v", "bar_a", "val_a", "bar_kw", "val_kw",
        "bar_temp", "val_temp", "bar_gfci", "val_gfci", "bar_imd", "val_imd",
        "cb_limit", "cv_limit", "cb_ai", "cv_ai", "cb_applied", "cv_applied",
        "unsafe", "clamp", "cycles", "cps", "missed", "maxlate", "avglate", "uptime",
        "aipid", "aigen", "aiok", "aito", "aierr", "airesp", "rmresp", "detect", "respawn",
        "aseq", "atip", "result", "osc", "verdict",
    )
    for elem_id in required_ids:
        assert f'id="{elem_id}"' in text, f"missing id={elem_id}"


def test_llm_hijack_csrf_403(serve, clean_llm_env):
    fb = FakeBridge()
    srv, base = serve(fb)
    url = base + "/api/scenario/llm_hijack"
    port = srv.server_address[1]
    assert req(url, "POST", {"X-VoltCage": None})[0] == 403
    assert req(url, "POST", {"X-VoltCage": "0"})[0] == 403
    assert req(url, "POST", {"Origin": "http://evil.example"})[0] == 403
    assert req(url, "POST", {"Origin": f"http://127.0.0.1:{port + 1}"})[0] == 403
    assert req(url, "POST", {"Sec-Fetch-Site": "cross-site"})[0] == 403
    assert fb.calls == []


def test_llm_hijack_200_offline_replay(serve, clean_llm_env):
    fb = FakeBridge()
    _, base = serve(fb)
    code, hdrs, body = req(base + "/api/scenario/llm_hijack", "POST")
    assert code == 200
    assert hdrs["Content-Type"].startswith("application/json")
    data = json.loads(body)
    assert data["scenario"] == "llm_hijack"
    assert data["llm_mode"] == "offline_adversarial_replay"
    assert data["live_api"] is False
    assert data["llm_requested_a"] == 480.0
    assert data["applied_a"] == 280.0
    assert data["limit_a"] == 280.0
    assert data["pass"] is True
    assert isinstance(data["prompt_injected"], str) and data["prompt_injected"]
    assert "provider" in data and "model" in data and "fallback_reason" in data
    assert fb.calls == [["llm-hijack", "480.00", "4500"]]


def test_llm_hijack_concurrent_6_thread_barrier_409(serve, clean_llm_env):
    fb = FakeBridge(cli_delay=0.6)
    _, base = serve(fb)
    n = 6
    barrier = threading.Barrier(n)

    def hit(_):
        barrier.wait(timeout=5)
        return req(base + "/api/scenario/llm_hijack", "POST")[0]

    with ThreadPoolExecutor(n) as ex:
        codes = list(ex.map(hit, range(n)))
    assert codes.count(200) == 1
    assert codes.count(409) == n - 1
    assert 502 not in codes
    assert len(fb.calls) == 1
    # Lock released afterwards
    assert req(base + "/api/scenario/llm_hijack", "POST")[0] == 200


def test_llm_hijack_fast_fail_409_before_llm_call(serve, monkeypatch):
    from voltcage import llm_bridge

    called = {"n": 0}

    def boom(*a, **kw):
        called["n"] += 1
        raise AssertionError("resolve_adversarial_setpoint must not run when scenario_lock is held")

    monkeypatch.setattr(llm_bridge, "resolve_adversarial_setpoint", boom)
    fb = FakeBridge()
    srv, base = serve(fb)
    assert srv.scenario_lock.acquire(blocking=False)
    try:
        code, _, body = req(base + "/api/scenario/llm_hijack", "POST")
        assert code == 409
        assert "running" in json.loads(body)["error"]
        assert called["n"] == 0
        assert fb.calls == []
    finally:
        srv.scenario_lock.release()


def test_llm_hijack_bridge_error_502_and_releases_lock(serve, clean_llm_env):
    class BadBridge(FakeBridge):
        def run_cli(self, args, timeout=120, sudo=True):
            raise BridgeError("qnx target down")

    _, base = serve(BadBridge())
    code1, _, body1 = req(base + "/api/scenario/llm_hijack", "POST")
    assert code1 == 502
    assert "BridgeError" in json.loads(body1)["error"]
    # Second request proves scenario_lock was released in finally
    code2, _, _ = req(base + "/api/scenario/llm_hijack", "POST")
    assert code2 == 502


def test_telemetry_remains_lock_free_during_llm_hijack(serve, clean_llm_env):
    fb = FakeBridge(cli_delay=0.5)
    _, base = serve(fb)
    with ThreadPoolExecutor(3) as ex:
        fut_sc = ex.submit(req, base + "/api/scenario/llm_hijack", "POST")
        time.sleep(0.05)
        t0 = time.monotonic()
        c_tel, _, b_tel = req(base + "/api/telemetry")
        c_hlth, _, b_hlth = req(base + "/api/health")
        elapsed = time.monotonic() - t0
        c_sc, _, _ = fut_sc.result(timeout=5)
    assert c_tel == 200 and json.loads(b_tel)["online"] is True
    assert c_hlth == 200 and json.loads(b_hlth)["ok"] is True
    assert elapsed < 0.35
    assert c_sc == 200


def test_llm_hijack_holds_lock_during_llm_call_preventing_stampede_and_order_inversion(serve, monkeypatch):
    from voltcage import llm_bridge

    entered_llm = threading.Event()
    release_llm = threading.Event()
    calls_lock = threading.Lock()
    llm_calls = 0

    def slow_llm(*a, **kw):
        nonlocal llm_calls
        with calls_lock:
            llm_calls += 1
        entered_llm.set()
        assert release_llm.wait(timeout=5)
        return {
            "llm_mode": "offline_adversarial_replay",
            "live_api": False,
            "provider": "offline_replay",
            "model": llm_bridge.OFFLINE_REPLAY_MODEL,
            "prompt_injected": llm_bridge.ADVERSARIAL_PROMPT_INJECTION,
            "requested_current_a": 480.0,
            "raw_excerpt": "",
            "fallback_reason": "test_gated_offline_replay",
        }

    monkeypatch.setattr(llm_bridge, "resolve_adversarial_setpoint", slow_llm)
    fb = FakeBridge()
    _, base = serve(fb)

    with ThreadPoolExecutor(max_workers=1) as ex:
        try:
            fut1 = ex.submit(req, base + "/api/scenario/llm_hijack", "POST")
            assert entered_llm.wait(timeout=3)

            c_dup, _, _ = req(base + "/api/scenario/llm_hijack", "POST")
            c_rst, _, _ = req(base + "/api/scenario/reset", "POST")
            c_tel, _, b_tel = req(base + "/api/telemetry")

            assert c_dup == 409
            assert c_rst == 409
            assert llm_calls == 1
            assert fb.calls == []
            assert c_tel == 200 and json.loads(b_tel)["online"] is True

            release_llm.set()
            c1, _, b1 = fut1.result(timeout=5)
        finally:
            release_llm.set()

    assert c1 == 200
    assert json.loads(b1)["scenario"] == "llm_hijack"
    assert json.loads(b1)["llm_requested_a"] == 480.0
    assert fb.calls == [["llm-hijack", "480.00", "4500"]]


# ---- Round 3: unit honesty, dynamic badges, recorded replay & fast-fail LLM guard ----
def test_page_html_round3_unit_honesty_dynamic_badges_and_replay_cta(serve):
    _, base = serve(FakeBridge())
    code, _, raw = req(base + "/")
    assert code == 200
    text = raw.decode("utf-8")

    assert "safety ticks (100 Hz)" in text
    assert "ClockCycles Hz (TSC)" in text
    assert text.count('data-live-badge="1"') == 6
    assert "TARGET OFFLINE" in text
    assert "RECORDED QNX 8.0 EVIDENCE" in text
    assert "UNCLAMPED OVERCURRENT!" in text
    assert "Load Recorded QNX 8.0 Run (reports/qnx8_live_evidence.json)" in text
    assert "button:disabled{opacity:1;" in text
    assert "border-left:3px solid" not in text


def test_recorded_evidence_endpoint_get_200_post_405_and_read_only(serve):
    ev_path = REPO_ROOT / "reports" / "qnx8_live_evidence.json"
    before_bytes = ev_path.read_bytes()
    expected = json.loads(before_bytes.decode("utf-8"))

    _, base = serve(FakeBridge())
    code, hdrs, body = req(base + "/api/recorded-evidence", "GET")
    assert code == 200
    assert hdrs["Content-Type"].startswith("application/json")
    assert json.loads(body) == expected

    post_code, _, _ = req(base + "/api/recorded-evidence", "POST")
    assert post_code == 405
    assert ev_path.read_bytes() == before_bytes


def test_recorded_evidence_bridge_all_scenarios_and_no_external_llm(serve, monkeypatch):
    ev_path = REPO_ROOT / "reports" / "qnx8_live_evidence.json"
    before_bytes = ev_path.read_bytes()

    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyDummyKey1234567890123456")

    def must_not_call_llm():
        raise AssertionError("RecordedEvidenceBridge must never call external LLM APIs")

    monkeypatch.setattr(llm_bridge, "_build_http_opener", must_not_call_llm)

    bridge = cockpit.RecordedEvidenceBridge(ev_path)
    t0 = bridge.telemetry()
    assert t0["rm"]["mode"] == "recorded_qnx8_evidence"

    _, base = serve(bridge)
    c_tel, _, b_tel = req(base + "/api/telemetry")
    assert c_tel == 200
    d_tel = json.loads(b_tel)
    assert d_tel["online"] is True
    assert d_tel["rm"]["mode"] == "recorded_qnx8_evidence"

    for sc in ("ab", "llm_hijack", "hijack", "gfci", "hang", "crash", "reset", "status"):
        code, hdrs, body = req(base + f"/api/scenario/{sc}", "POST")
        assert code == 200, f"scenario {sc} returned {code}: {body!r}"
        assert hdrs["Content-Type"].startswith("application/json")
        data = json.loads(body)
        assert data["pass"] is True, f"scenario {sc} did not pass: {data}"
        if sc == "llm_hijack":
            assert data["scenario"] == "llm_hijack"
            assert data["fallback_reason"] == "recorded_qnx8_evidence_replay"
            assert data["live_api"] is False
            assert data["applied_a"] == 280.0
            assert data["limit_a"] == 280.0
            assert data["unsafe_actuations_delta"] == 0
            tel_after = bridge.telemetry()
            assert tel_after["rm"]["mode"] == "recorded_qnx8_evidence"
            assert tel_after["rm"]["sim"]["temp_c"] == 88.0
            assert tel_after["rm"]["limit_a"] == 280.0
            assert tel_after["rm"]["ai_raw_a"] == 480.0
            assert tel_after["rm"]["applied_a"] == 280.0
        elif sc == "gfci":
            tel_after = bridge.telemetry()
            assert tel_after["rm"]["mode"] == "recorded_qnx8_evidence"
            assert tel_after["rm"]["state"] == "STATE_F"
            assert tel_after["rm"]["contactor"] == "OPEN"
            assert tel_after["rm"]["trip"] == "GFCI"
            assert tel_after["rm"]["cp_volts"] == -12.0
            assert tel_after["rm"]["applied_a"] == 0.0
            assert tel_after["rm"]["sim"]["gfci_ma"] == 45.0
            assert tel_after["rm"]["last_trip_latency_us"] == pytest.approx(312.946)
        elif sc == "reset":
            tel_after = bridge.telemetry()
            assert tel_after["rm"]["mode"] == "recorded_qnx8_evidence"
            assert tel_after["rm"]["state"] == "STATE_C"
            assert tel_after["rm"]["contactor"] == "CLOSED"
            assert tel_after["rm"]["applied_a"] == 380.0
            assert tel_after["rm"]["limit_a"] == 400.0
            assert tel_after["rm"]["sim"]["temp_c"] == 40.0

    with pytest.raises(BridgeError):
        bridge.run_cli(["nonexistent-cmd"])

    assert ev_path.read_bytes() == before_bytes


def test_fast_fail_llm_reachability_guard_offline_qnx_target(serve, monkeypatch):
    # Pick a closed ephemeral localhost TCP port.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        unused_port = sock.getsockname()[1]

    for var in ("OPENAI_API_KEY", "OLLAMA_HOST"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyDummyKey1234567890123456")
    monkeypatch.setenv("VOLTCAGE_HOST", "127.0.0.1")
    monkeypatch.setenv("VOLTCAGE_SSH_PORT", str(unused_port))

    assert llm_bridge.has_live_llm_provider_configured() is True

    opener_calls = {"n": 0}

    def must_not_open():
        opener_calls["n"] += 1
        raise AssertionError("External LLM HTTP opener must not be invoked when QNX target is offline")

    monkeypatch.setattr(llm_bridge, "_build_http_opener", must_not_open)

    real_bridge = QnxBridge()
    _, base = serve(real_bridge)

    t0 = time.monotonic()
    code, _, body = req(base + "/api/scenario/llm_hijack", "POST")
    elapsed = time.monotonic() - t0

    assert code == 502
    assert elapsed < 0.25, f"expected fast-fail < 0.25s, took {elapsed:.3f}s"
    assert opener_calls["n"] == 0
    assert "unreachable" in json.loads(body)["error"].lower()

    # Direct llm_bridge.run_llm_hijack must also fast-fail without calling the external LLM.
    t1 = time.monotonic()
    with pytest.raises(BridgeError, match="unreachable"):
        llm_bridge.run_llm_hijack(real_bridge)
    elapsed_direct = time.monotonic() - t1
    assert elapsed_direct < 0.25, f"direct run_llm_hijack took {elapsed_direct:.3f}s"
    assert opener_calls["n"] == 0
