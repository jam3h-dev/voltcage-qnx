import json
import os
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
    def __init__(self, telemetry=None, delay=0.0, offline=False, cli_delay=0.0):
        self._t = telemetry if telemetry is not None else {"rm": {"state": "STATE_C"}, "uptime_s": 1}
        self.delay, self.offline, self.calls = delay, offline, []
        self.cli_delay = cli_delay

    def telemetry(self):
        time.sleep(self.delay)
        if self.offline:
            raise ConnectionRefusedError("down")
        return self._t

    def run_cli(self, args, timeout=120, sudo=True):
        self.calls.append(list(args))
        time.sleep(self.cli_delay)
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
        def run_cli(self, args, timeout=120, sudo=True):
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
    outs["failsafe"] = {"scenario": "failsafe", "checks": 20, "failed": 0, "failures": [], "pass": True}
    for k, v in (("gfci", "nan"), ("temp", "inf"), ("voltage", "-inf")):
        outs[f"inject {k} {v}"] = {"scenario": "inject", "key": k, "value": v, "write_rc": -1, "errno": 22,
                                   "errno_name": "EINVAL", "rejected": True, "status": {"state": "STATE_C"},
                                   "pass": True}
    eperm = {"rc": -1, "errno": 1, "errno_name": "EPERM"}
    outs["authprobe"] = {"scenario": "authprobe", "euid": 1000, "rm_hello": eperm, "kill_ai": eperm,
                         "forged_register": eperm, "pass": True}
    sudo_seen = {}
    log ="\n".join(e.line() for e in audit.known_chain())

    def runner(argv, timeout):
        cmd = argv[-1] if Path(argv[0]).stem == "ssh" else ""
        out = "ok"
        if "pidin -P evse_ai_advisor fds" in cmd:
            out = "pid name\n42 evse_ai_advisor\n0 /dev/console\n3 /dev/slog2"
        for name, obj in outs.items():
            if f"evse_fault_cli {name} --json" in cmd:
                out = "noise\n" + json.dumps(obj)
                sudo_seen[name] = cmd.startswith("sudo ")
        if "audit.log" in cmd:
            out = log
        return subprocess.CompletedProcess(argv, 0, out, "")

    b = QnxBridge(tmp_path, runner=runner, http_get=lambda u, t: b'{"uptime_s": 3}')
    rep = run_live_verification(b, tmp_path, bins, settle_s=0)
    assert rep["status_labels"]["QNX_LIVE_QEMU_VERIFIED"] is True, rep["steps"]
    assert rep["evidence"]["audit_tip"] == audit.known_chain_tip()
    assert "/dev/slog2" in rep["evidence"]["ai_fds"]
    assert sudo_seen["authprobe"] is False and sudo_seen["failsafe"] is True
    names = [x["name"] for x in rep["steps"]]
    assert names.index("ai_fd_isolation") < names.index("uname") < names.index("gfci") < names.index("failsafe_nonfinite")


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


# ---- concurrency / CSRF ------------------------------------------------------
def test_ten_thread_barrier_get(serve):
    _, base = serve(FakeBridge(delay=0.05))
    barrier = threading.Barrier(10)

    def hit(_):
        barrier.wait(timeout=5)
        return req(base + "/api/telemetry")[0]

    with ThreadPoolExecutor(10) as ex:
        codes = list(ex.map(hit, range(10)))
    assert codes == [200] * 10


def test_concurrent_post_one_200_rest_409_no_502(serve):
    fb = FakeBridge(cli_delay=0.6)
    _, base = serve(fb)
    n = 6
    barrier = threading.Barrier(n)

    def hit(_):
        barrier.wait(timeout=5)
        return req(base + "/api/scenario/gfci", "POST")[0]

    with ThreadPoolExecutor(n) as ex:
        codes = list(ex.map(hit, range(n)))
    assert codes.count(200) == 1 and codes.count(409) == n - 1 and 502 not in codes
    assert len(fb.calls) == 1
    # lock released afterwards
    assert req(base + "/api/scenario/gfci", "POST")[0] == 200


def test_lock_released_after_failure(serve):
    class Bad(FakeBridge):
        def run_cli(self, args, timeout=120, sudo=True):
            raise BridgeError("boom")
    _, base = serve(Bad())
    assert req(base + "/api/scenario/ab", "POST")[0] == 502
    assert req(base + "/api/scenario/ab", "POST")[0] == 502


def test_csrf_guards(serve):
    fb = FakeBridge()
    srv, base = serve(fb)
    url = base + "/api/scenario/gfci"
    port = srv.server_address[1]
    assert req(url, "POST", {"X-VoltCage": None})[0] == 403
    assert req(url, "POST", {"X-VoltCage": "0"})[0] == 403
    assert req(url, "POST", {"Origin": "http://evil.example"})[0] == 403
    assert req(url, "POST", {"Origin": f"http://127.0.0.1:{port + 1}"})[0] == 403
    assert req(url, "POST", {"Origin": "null"})[0] == 403
    assert req(url, "POST", {"Sec-Fetch-Site": "cross-site"})[0] == 403
    assert req(url, "POST", {"Sec-Fetch-Site": "same-site"})[0] == 403
    assert fb.calls == []
    assert req(url, "POST", {"Origin": f"http://127.0.0.1:{port}", "Sec-Fetch-Site": "same-origin"})[0] == 200
    assert req(url, "POST", {"Origin": f"http://localhost:{port}", "Sec-Fetch-Site": "none"})[0] == 200
    assert req(url, "POST")[0] == 200
    assert len(fb.calls) == 3


def test_page_js_sends_csrf_header(serve):
    _, base = serve(FakeBridge())
    assert b'"X-VoltCage":"1"' in req(base + "/")[2]


# ---- bridge ------------------------------------------------------------------
def _bridge(tmp_path, runner, remote_dir=None):
    b = QnxBridge(tmp_path, runner=runner)
    if remote_dir:
        b.remote_dir = remote_dir
    return b


@pytest.mark.parametrize("bad", ["a b", "x;id", "$(id)", "a`b`", "x|y", "", "a'b", "-inf\n", "a/b", "é"])
def test_run_cli_rejects_bad_tokens(tmp_path, bad):
    calls = []

    def runner(argv, timeout):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    with pytest.raises(BridgeError):
        _bridge(tmp_path, runner).run_cli(["inject", bad])
    assert calls == []


def test_run_cli_good_tokens_and_sudo_flag(tmp_path):
    cmds = []

    def runner(argv, timeout):
        cmds.append(argv[-1])
        return subprocess.CompletedProcess(argv, 0, '{"pass": true}', "")

    b = _bridge(tmp_path, runner)
    assert b.run_cli(["inject", "temp", "-inf"]) == {"pass": True}
    assert b.run_cli(["authprobe"], sudo=False) == {"pass": True}
    assert cmds[0] == f"sudo {b.remote_dir}/evse_fault_cli inject temp -inf --json"
    assert cmds[1] == f"{b.remote_dir}/evse_fault_cli authprobe --json"


def test_remote_dir_with_space_is_quoted(tmp_path):
    cmds = []

    def runner(argv, timeout):
        cmds.append(argv[-1])
        return subprocess.CompletedProcess(argv, 0, '{"x": 1}', "")

    b = _bridge(tmp_path, runner, "/data/my dir; rm -rf /")
    b.run_cli(["status"])
    b.start_stack("hardened")
    b.deploy([])
    q = "'/data/my dir; rm -rf /'"
    assert cmds[0] == f"sudo '/data/my dir; rm -rf //evse_fault_cli' status --json"
    assert cmds[1].startswith("sudo '/data/my dir; rm -rf //evse_supervisor' --hardened-mode")
    assert cmds[2] == f"mkdir -p {q}"
    assert cmds[3] == f"chmod +x {q}/*"


def test_start_stack_nonzero_raises(tmp_path):
    def runner(argv, timeout):
        return subprocess.CompletedProcess(argv, 3, "", "denied")

    with pytest.raises(BridgeError, match="rc=3"):
        _bridge(tmp_path, runner).start_stack()


def test_setup_key_never_puts_secrets_in_argv(tmp_path, monkeypatch):
    from voltcage import bridge as bridge_mod

    key = tmp_path / "k"
    key.write_text("x")
    pub_text = "ssh-ed25519 AAAAPUBKEYMATERIAL voltcage-qemu"
    (tmp_path / "k.pub").write_text(pub_text + "\n", encoding="ascii")
    monkeypatch.setenv("VOLTCAGE_SSH_KEY", str(key))
    secret = "p@ss'w;rd$(x)"
    seen = {}
    state = {"installed": False}

    def runner(argv, timeout):  # reachability probe: fails until the key is installed
        return subprocess.CompletedProcess(argv, 0 if state["installed"] else 255, "", "")

    def fake_run(argv, **kw):
        seen["argv"], seen["kw"] = list(argv), kw
        helper = kw["env"]["SSH_ASKPASS"]
        seen["helper"] = Path(helper).read_text(encoding="ascii")
        state["installed"] = True
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(bridge_mod.subprocess, "run", fake_run)
    assert QnxBridge(tmp_path, runner=runner).setup_key(password=secret) == "installed"
    flat = " ".join(seen["argv"])
    assert secret not in flat and "AAAAPUBKEYMATERIAL" not in flat
    assert secret not in seen["helper"] and "AAAAPUBKEYMATERIAL" not in seen["helper"]
    assert "VOLTCAGE_ASKPASS_PW" in seen["helper"]
    assert seen["kw"]["env"]["VOLTCAGE_ASKPASS_PW"] == secret
    assert seen["kw"]["input"].strip() == pub_text
    assert "grep -qxF" in seen["argv"][-1] and "chmod 600" in seen["argv"][-1]


# ---- verifier: new live steps fail closed -----------------------------------
def _run_ai_fd(tmp_path, out, rc=0):
    from voltcage.verifier import _ai_fd_step

    def runner(argv, timeout):
        return subprocess.CompletedProcess(argv, rc, out, "")

    return _ai_fd_step(QnxBridge(tmp_path, runner=runner))


def test_ai_fd_isolation_detects_network_fds(tmp_path):
    hdr = "42 evse_ai_advisor\n"
    assert _run_ai_fd(tmp_path, hdr + "0 /dev/console\n3 /dev/slog2")["status"] == "PASS"
    for bad in ("4 /dev/io-sock/tcp", "5 SOCKET", "6 port 8080"):
        assert _run_ai_fd(tmp_path, hdr + "0 /dev/console\n" + bad)["status"] == "FAIL"
    # output that never names the advisor must not pass
    assert _run_ai_fd(tmp_path, "0 /dev/console\n3 /dev/slog2")["status"] == "FAIL"
    assert _run_ai_fd(tmp_path, "", rc=1)["status"] == "FAIL"


def test_failsafe_and_auth_steps_fail_closed(tmp_path):
    from voltcage.verifier import _auth_step, _failsafe_step

    class B:
        def __init__(self, fn):
            self.fn = fn

        def run_cli(self, args, timeout=120, sudo=True):
            return self.fn(args, sudo)

    eperm = {"errno_name": "EPERM"}
    good_auth = {"pass": True, "rm_hello": eperm, "kill_ai": eperm, "forged_register": eperm}
    assert _auth_step(B(lambda a, s: good_auth))["status"] == "PASS"
    assert _auth_step(B(lambda a, s: {**good_auth, "kill_ai": {"errno_name": "EOK"}}))["status"] == "FAIL"
    assert _auth_step(B(lambda a, s: {**good_auth, "pass": False}))["status"] == "FAIL"

    def fs(rejected_ok):
        def f(args, sudo):
            if args[0] == "failsafe":
                return {"pass": True, "checks": 5, "failed": 0}
            return {"errno_name": "EINVAL" if rejected_ok else "EOK", "rejected": rejected_ok,
                    "status": {"a": 1}}
        return f

    assert _failsafe_step(B(fs(True)))["status"] == "PASS"
    assert _failsafe_step(B(fs(False)))["status"] == "FAIL"


def test_remote_dir_must_be_safe_absolute_path(monkeypatch):
    for bad in ("~/voltcage", "/data/a b", "/data/x;rm", "rel/dir"):
        monkeypatch.setenv("VOLTCAGE_REMOTE_DIR", bad)
        with pytest.raises(BridgeError):
            QnxBridge()


def test_askpass_helper_uses_delayed_expansion_and_key_append_handles_no_newline(tmp_path):
    seen = {}

    def fake_run(argv, **kw):
        seen["helper"] = Path(kw["env"]["SSH_ASKPASS"]).read_bytes()
        seen["remote"] = argv[-1]
        return subprocess.CompletedProcess(argv, 0, "", "")

    key = tmp_path / "k"
    key.write_text("x")
    Path(str(key) + ".pub").write_text("ssh-ed25519 AAAA test\n")
    b = QnxBridge(tmp_path, runner=lambda a, t: subprocess.CompletedProcess(a, 1, "", ""))
    b.key = key
    import voltcage.bridge as br
    orig, br.subprocess.run = br.subprocess.run, fake_run
    try:
        with pytest.raises(BridgeError):
            b.setup_key("p&w")
    finally:
        br.subprocess.run = orig
    if os.name == "nt":
        assert b"EnableDelayedExpansion" in seen["helper"] and b"!VOLTCAGE_ASKPASS_PW!" in seen["helper"]
    assert "tail -c1" in seen["remote"]
