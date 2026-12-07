import json
from pathlib import Path
import subprocess
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer

import pytest

from voltcage import cockpit
from voltcage.bridge import BridgeError, QnxBridge
from voltcage.verifier import render_html, write_report


class FakeBridge:
    def __init__(self, telemetry=None, delay=0.0, offline=False):
        self._t = telemetry if telemetry is not None else {"rm": {"state": "STATE_C"}, "uptime_s": 1}
        self.delay, self.offline, self.calls = delay, offline, []

    def telemetry(self):
        time.sleep(self.delay)
        if self.offline:
            raise ConnectionRefusedError("down")
        return self._t

    def run_cli(self, args, timeout=120):
        self.calls.append(list(args))
        return {"scenario": args[0], "pass": True}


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


def req(url, method="GET"):
    r = urllib.request.Request(url, method=method, data=b"" if method == "POST" else None)
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def test_server_is_threading(serve):
    srv, _ = serve(FakeBridge())
    assert isinstance(srv, ThreadingHTTPServer)


def test_concurrent_requests(serve):
    _, base = serve(FakeBridge(delay=0.3))
    t0 = time.time()
    with ThreadPoolExecutor(8) as ex:
        res = list(ex.map(lambda _: req(base + "/api/telemetry"), range(8)))
    assert time.time() - t0 < 1.5
    assert all(r[0] == 200 for r in res)


def test_xss_strings_json_encoded_and_page_has_no_innerhtml(serve):
    evil = {"rm": {"state": "<script>alert(1)</script>", "trip": '"><img src=x onerror=alert(1)>'}}
    _, base = serve(FakeBridge(telemetry=evil))
    code, hdr, body = req(base + "/api/telemetry")
    assert code == 200 and hdr["Content-Type"].startswith("application/json")
    data = json.loads(body)
    assert data["online"] is True and data["rm"]["state"] == "<script>alert(1)</script>"
    _, _, page = req(base + "/")
    text = page.decode()
    assert "innerHTML" not in text and "document.write" not in text and "eval(" not in text
    assert "http://" not in text.replace("http://www.w3.org", "") and "https://" not in text


def test_page_and_security_headers(serve):
    _, base = serve(FakeBridge())
    code, hdr, body = req(base + "/")
    assert code == 200 and hdr["Content-Type"].startswith("text/html")
    assert "default-src 'self'" in hdr["Content-Security-Policy"]
    assert hdr["X-Content-Type-Options"] == "nosniff"
    assert b"simulated ADC" in body and b"OFFLINE" in body


def test_unknown_scenario_400_and_get_405(serve):
    fb = FakeBridge()
    _, base = serve(fb)
    assert req(base + "/api/scenario/rm-rf", "POST")[0] == 400
    assert req(base + "/api/scenario/gfci", "GET")[0] == 405
    assert fb.calls == []
    code, _, body = req(base + "/api/scenario/gfci", "POST")
    assert code == 200 and json.loads(body)["scenario"] == "gfci" and fb.calls == [["gfci"]]


def test_scenario_failure_is_502(serve):
    class Bad(FakeBridge):
        def run_cli(self, args, timeout=120):
            raise BridgeError("boom")
    _, base = serve(Bad())
    assert req(base + "/api/scenario/ab", "POST")[0] == 502


def test_offline_bridge(serve):
    _, base = serve(FakeBridge(offline=True))
    code, _, body = req(base + "/api/telemetry")
    d = json.loads(body)
    assert code == 200 and d["online"] is False and "error" in d
    assert json.loads(req(base + "/api/health")[2])["ok"] is True


def test_report_escapes_malicious_strings(tmp_path):
    evil = "<script>alert(1)</script>"
    report = {"timestamp_utc": evil, "host": {"platform": evil}, "qemu_accel": evil, "reason": evil,
              "honesty_note": evil, "binaries": {evil: True},
              "status_labels": {"HOST_UNIT_VERIFIED": None, "QNX_CROSS_COMPILED": True,
                                "QNX_LIVE_QEMU_VERIFIED": False},
              "steps": [{"name": evil, "status": "FAIL", "data": {evil: evil}, "raw": evil, "error": evil},
                        {"name": "ab", "status": "PASS", "data": {"unsafe": {"missed_cycles": evil},
                                                                  "hardened": {"missed_cycles": 0}},
                         "raw": "", "error": None}],
              "evidence": {"uname": evil, "pidin": evil, "slog2info": evil, "audit_tip": evil}}
    jp, hp = write_report(report, tmp_path)
    html = hp.read_text(encoding="utf-8")
    assert "<script>alert" not in html and "&lt;script&gt;" in html
    assert "<script" not in html.lower()
    assert json.loads(jp.read_text(encoding="utf-8"))["status_labels"]["QNX_CROSS_COMPILED"] is True
    assert "NOT TESTED" in html and "PASS" in html and "FAIL" in html


def test_verifier_unreachable_never_fabricates(tmp_path):
    from voltcage.verifier import run_live_verification

    def runner(argv, timeout):
        return subprocess.CompletedProcess(argv, 255, "", "refused")

    b = QnxBridge(tmp_path, runner=runner)
    rep = run_live_verification(b, tmp_path, tmp_path / "none")
    assert rep["status_labels"]["QNX_LIVE_QEMU_VERIFIED"] is False
    assert rep["status_labels"]["QNX_CROSS_COMPILED"] is False
    assert all(s["status"] == "NOT TESTED" for s in rep["steps"])
    assert "NOT TESTED" in render_html(rep)


def test_verifier_full_pass_with_fake_target(tmp_path):
    from voltcage import audit, envelope
    from voltcage.verifier import BINARIES, run_live_verification

    bins = tmp_path / "bin"
    bins.mkdir()
    for n in BINARIES:
        (bins / n).write_bytes(b"\x7fELF" + b"\0" * 8)
    vec = {"voltage_v": 800.0, "temp_c": 88.0, "gfci_ma": 0.0, "imd_ohm": 1e9, "req_a": 480.0,
           "limit_a": envelope.current_limit(800, 88), "clamped_a": envelope.clamp_setpoint(480, 800, 88),
           "trip": "NONE"}
    outs = {"envelope": {"vectors": [vec], "sha256_abc": audit.SHA256_ABC,
                         "known_chain_tip": audit.known_chain_tip()}}
    for s in ("gfci", "hijack", "hang", "crash", "ab"):
        outs[s] = {"scenario": s, "pass": True}
    outs["status"] = {"audit_seq": 3, "audit_tip": audit.known_chain_tip()}
    log ="\n".join(e.line() for e in audit.known_chain())

    def runner(argv, timeout):
        cmd = argv[-1] if Path(argv[0]).stem == "ssh" else ""
        out = "ok"
        for name, obj in outs.items():
            if f"evse_fault_cli {name} --json" in cmd:
                out = "noise\n" + json.dumps(obj)
        if "audit.log" in cmd:
            out = log
        return subprocess.CompletedProcess(argv, 0, out, "")

    b = QnxBridge(tmp_path, runner=runner, http_get=lambda u, t: b'{"uptime_s": 3}')
    rep = run_live_verification(b, tmp_path, bins, settle_s=0)
    assert rep["status_labels"]["QNX_LIVE_QEMU_VERIFIED"] is True, rep["steps"]
    assert rep["evidence"]["audit_tip"] == audit.known_chain_tip()


def test_audit_step_detects_truncated_tail(tmp_path):
    """A chain with its last entry deleted still self-verifies; the live anchor must catch it."""
    from voltcage import audit
    from voltcage.verifier import _audit_step

    chain = audit.known_chain()
    truncated = "\n".join(e.line() for e in chain[:-1])

    def runner(argv, timeout):
        cmd = argv[-1]
        if "evse_fault_cli status --json" in cmd:
            return subprocess.CompletedProcess(argv, 0, json.dumps(
                {"audit_seq": 3, "audit_tip": audit.known_chain_tip()}), "")
        return subprocess.CompletedProcess(argv, 0, truncated, "")

    step = _audit_step(QnxBridge(tmp_path, runner=runner))
    assert step["status"] == "FAIL"
    assert step["data"]["anchored_to_live_tip"] is False


def test_setup_key_skips_install_when_key_login_works(tmp_path):
    key = tmp_path / "k"
    key.write_text("x")
    calls = []

    def runner(argv, timeout):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    import os
    os.environ["VOLTCAGE_SSH_KEY"] = str(key)
    try:
        assert QnxBridge(tmp_path, runner=runner).setup_key() == "present"
    finally:
        del os.environ["VOLTCAGE_SSH_KEY"]
    assert len(calls) == 1 and Path(calls[0][0]).stem == "ssh" and calls[0][-1] == "true"
