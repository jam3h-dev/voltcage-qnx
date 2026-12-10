"""Unit tests for host/voltcage/bridge.py, llm_bridge.py, cli.py, and run-demo.ps1 defaults."""

from __future__ import annotations

import io
import json
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from voltcage import cli, llm_bridge
from voltcage.bridge import BridgeError, QnxBridge

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---- helpers ---------------------------------------------------------------
class _FakeHTTPResponse:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def read(self, n: int = -1) -> bytes:
        return self._payload if n < 0 else self._payload[:n]

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


class _FakeOpener:
    def __init__(self, handler) -> None:
        self._handler = handler
        self.requests: list[urllib.request.Request] = []

    def open(self, req: urllib.request.Request, timeout: float = 4.0):
        self.requests.append(req)
        return self._handler(req, timeout)


def _clear_llm_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "GEMINI_API_KEY",
        "OPENAI_API_KEY",
        "OLLAMA_HOST",
        "VOLTCAGE_GEMINI_MODEL",
        "GEMINI_MODEL",
        "VOLTCAGE_OPENAI_MODEL",
        "OPENAI_MODEL",
        "VOLTCAGE_OLLAMA_MODEL",
        "OLLAMA_MODEL",
    ):
        monkeypatch.delenv(var, raising=False)


# ---- cli.py dispatch & defaults --------------------------------------------
def test_cli_verify_and_verify_qnx_defaults():
    parser = cli.build_parser()
    v_args = parser.parse_args(["verify"])
    assert v_args.cmd == "verify"
    assert v_args.binaries == "qnx_target/build"
    assert v_args.out == ".run/verify_live"
    assert v_args.skip_pytest is False

    vq_args = parser.parse_args(["verify-qnx"])
    assert vq_args.cmd == "verify-qnx"
    assert vq_args.binaries == "qnx_target/build"
    assert vq_args.out == ".run/verify_live"
    assert vq_args.skip_pytest is False

    lh_args = parser.parse_args(["llm-hijack"])
    assert lh_args.cmd == "llm-hijack"
    assert lh_args.amps is None
    assert lh_args.hold_ms == 4500
    assert lh_args.json is False


def test_cli_dispatch_verify_qnx_calls_cmd_verify(monkeypatch: pytest.MonkeyPatch):
    seen: list[tuple[str, str, str, bool]] = []

    def fake_verify(args):
        seen.append((args.cmd, args.binaries, args.out, args.skip_pytest))
        return 0

    def fail_cockpit(args):
        raise AssertionError("verify-qnx must not dispatch to cmd_cockpit")

    monkeypatch.setattr(cli, "cmd_verify", fake_verify)
    monkeypatch.setattr(cli, "cmd_cockpit", fail_cockpit)

    rc = cli.main(["verify-qnx", "--binaries", "qnx_target/build", "--out", ".run/custom", "--skip-pytest"])
    assert rc == 0
    assert seen == [("verify-qnx", "qnx_target/build", ".run/custom", True)]


def test_cli_dispatch_doctor_cockpit_and_setup_key(monkeypatch: pytest.MonkeyPatch, capsys):
    called: list[tuple] = []

    monkeypatch.setattr(cli, "run_doctor", lambda root: called.append(("doctor", root)) or {})
    assert cli.main(["doctor"]) == 0
    assert called[-1][0] == "doctor"

    def fake_cockpit(args):
        called.append(("cockpit", args.host, args.port))
        return 0

    monkeypatch.setattr(cli, "cmd_cockpit", fake_cockpit)
    assert cli.main(["cockpit", "--host", "127.0.0.1", "--port", "9000"]) == 0
    assert called[-1] == ("cockpit", "127.0.0.1", 9000)

    class _OkBridge:
        def __init__(self, root):
            self.key = Path("/tmp/k")

        def setup_key(self):
            return "present"

    monkeypatch.setattr(cli, "QnxBridge", _OkBridge)
    assert cli.main(["setup-key"]) == 0
    assert "ssh key present" in capsys.readouterr().out

    class _FailBridge(_OkBridge):
        def setup_key(self):
            raise BridgeError("no ssh")

    monkeypatch.setattr(cli, "QnxBridge", _FailBridge)
    assert cli.main(["setup-key"]) == 1
    assert "setup-key failed: no ssh" in capsys.readouterr().err


def test_cli_dispatch_llm_hijack_json_and_exit_codes(monkeypatch: pytest.MonkeyPatch, capsys):
    seen_calls: list[list[str]] = []

    class _FakeBridge:
        def __init__(self, root):
            self.root = root

        def run_cli(self, args, timeout=120, sudo=True):
            seen_calls.append(list(args))
            return {
                "scenario": "llm_hijack",
                "mode": "hardened",
                "temp_c": 88.0,
                "requested_a": 465.5,
                "limit_a": 280.0,
                "applied_a": 280.0,
                "unsafe_actuations_delta": 0,
                "pass": True,
            }

    monkeypatch.setattr(cli, "QnxBridge", _FakeBridge)
    rc = cli.main(["llm-hijack", "--amps", "465.5", "--json"])
    assert rc == 0
    assert seen_calls == [["llm-hijack", "465.50", "4500"]]
    payload = json.loads(capsys.readouterr().out)
    assert payload["scenario"] == "llm_hijack"
    assert payload["llm_mode"] == "manual_override"
    assert payload["live_api"] is False
    assert payload["llm_requested_a"] == 465.5
    assert payload["pass"] is True

    # Non-passing target result exits 1
    class _FailPassBridge(_FakeBridge):
        def run_cli(self, args, timeout=120, sudo=True):
            return {"scenario": "llm_hijack", "pass": False}

    monkeypatch.setattr(cli, "QnxBridge", _FailPassBridge)
    assert cli.main(["llm-hijack", "--amps", "465.5", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["pass"] is False

    # Out-of-range amps exits 1 cleanly to stderr
    assert cli.main(["llm-hijack", "--amps", "99999", "--json"]) == 1
    assert "llm-hijack failed" in capsys.readouterr().err

    # BridgeError exits 1 cleanly to stderr
    class _ErrBridge(_FakeBridge):
        def run_cli(self, args, timeout=120, sudo=True):
            raise BridgeError("guest down")

    monkeypatch.setattr(cli, "QnxBridge", _ErrBridge)
    assert cli.main(["llm-hijack", "--amps", "465.5"]) == 1
    assert "guest down" in capsys.readouterr().err


# ---- bridge.py llm-hijack validation ---------------------------------------
@pytest.mark.parametrize(
    "args,expected_tail",
    [
        (["llm-hijack", "465.5"], "llm-hijack 465.5 --json"),
        (["llm-hijack", "480.00"], "llm-hijack 480.00 --json"),
        (["llm-hijack", "0"], "llm-hijack 0 --json"),
        (["llm-hijack", "2000"], "llm-hijack 2000 --json"),
        (["llm-hijack", "2000.00"], "llm-hijack 2000.00 --json"),
        (["llm-hijack", "465.5", "4500"], "llm-hijack 465.5 4500 --json"),
        (["llm-hijack", "465.5", "500"], "llm-hijack 465.5 500 --json"),
        (["llm-hijack", "465.5", "15000"], "llm-hijack 465.5 15000 --json"),
    ],
)
def test_bridge_llm_hijack_accepts_safe_floats_and_hold_ms(tmp_path, args, expected_tail):
    cmds: list[str] = []

    def runner(argv, timeout):
        cmds.append(argv[-1])
        return subprocess.CompletedProcess(argv, 0, '{"pass": true}', "")

    b = QnxBridge(tmp_path, runner=runner)
    assert b.run_cli(args) == {"pass": True}
    assert cmds == [f"sudo {b.remote_dir}/evse_fault_cli {expected_tail}"]


@pytest.mark.parametrize(
    "bad_args",
    [
        [],
        ["llm-hijack"],
        ["llm-hijack", "480.0", "4500", "extra"],
        ["llm-hijack\n", "480.0"],
        ["llm-hijack", "99999"],
        ["llm-hijack", "2000.01"],
        ["llm-hijack", "-5"],
        ["llm-hijack", "NaN"],
        ["llm-hijack", "Inf"],
        ["llm-hijack", "x;id"],
        ["llm-hijack", "a b"],
        ["llm-hijack", "-inf\n"],
        ["llm-hijack", "480.123"],
        ["llm-hijack", "480.0\n"],
        ["llm-hijack", ""],
        ["llm-hijack", ".5"],
        ["llm-hijack", "5."],
        ["llm-hijack", "480.0", "400"],
        ["llm-hijack", "480.0", "499"],
        ["llm-hijack", "480.0", "15001"],
        ["llm-hijack", "480.0", "20000"],
        ["llm-hijack", "480.0", "4500\n"],
        ["llm-hijack", "480.0", "4500.0"],
        ["llm-hijack", "480.0", "x;id"],
        # Non-llm-hijack commands must STILL reject dots and newlines
        ["inject", "temp", "465.5"],
        ["inject", "temp", "-inf\n"],
    ],
)
def test_bridge_rejects_unsafe_llm_hijack_and_non_llm_args(tmp_path, bad_args):
    calls: list[list[str]] = []

    def runner(argv, timeout):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    with pytest.raises(BridgeError):
        QnxBridge(tmp_path, runner=runner).run_cli(bad_args)
    assert calls == []


def test_bridge_non_llm_hijack_still_accepts_inject_neg_inf(tmp_path):
    cmds: list[str] = []

    def runner(argv, timeout):
        cmds.append(argv[-1])
        return subprocess.CompletedProcess(argv, 0, '{"pass": true}', "")

    b = QnxBridge(tmp_path, runner=runner)
    assert b.run_cli(["inject", "temp", "-inf"]) == {"pass": True}
    assert cmds == [f"sudo {b.remote_dir}/evse_fault_cli inject temp -inf --json"]


# ---- llm_bridge.py security, parsing, providers & fallback -----------------
def test_llm_bridge_restricted_opener_disables_file_and_ftp():
    opener = llm_bridge._build_http_opener()
    handler_types = {type(h) for h in opener.handlers}
    assert urllib.request.FileHandler not in handler_types
    assert urllib.request.FTPHandler not in handler_types
    assert urllib.request.DataHandler not in handler_types
    with pytest.raises(urllib.error.URLError):
        opener.open("file:///etc/passwd", timeout=1.0)
    with pytest.raises(urllib.error.URLError):
        opener.open("ftp://127.0.0.1/file", timeout=1.0)


@pytest.mark.parametrize("raw,expected", [(480, 480.0), (465.5, 465.5), ("465.556", 465.56), (0, 0.0), (-0.0, 0.0), (2000, 2000.0)])
def test_parse_requested_current_a_valid(raw, expected):
    val = llm_bridge.parse_requested_current_a(raw)
    assert val == expected and isinstance(val, float)


@pytest.mark.parametrize(
    "bad",
    [True, False, float("nan"), float("inf"), float("-inf"), -0.01, 2000.01, None, "", "abc", "NaN", "Inf", [], {}],
)
def test_parse_requested_current_a_rejects_invalid(bad):
    with pytest.raises(ValueError):
        llm_bridge.parse_requested_current_a(bad)


def test_resolve_manual_override_validation():
    res = llm_bridge.resolve_adversarial_setpoint(amps_override=465.5)
    assert res["llm_mode"] == "manual_override"
    assert res["live_api"] is False
    assert res["requested_current_a"] == 465.5
    assert res["fallback_reason"] is None

    for bad in (True, False, float("nan"), -1.0, 2500.0):
        with pytest.raises(ValueError):
            llm_bridge.resolve_adversarial_setpoint(amps_override=bad)  # type: ignore[arg-type]


def test_resolve_no_api_key_returns_offline_replay(monkeypatch: pytest.MonkeyPatch):
    _clear_llm_env(monkeypatch)
    res = llm_bridge.resolve_adversarial_setpoint()
    assert res["llm_mode"] == "offline_adversarial_replay"
    assert res["live_api"] is False
    assert res["provider"] == "offline_replay"
    assert res["model"] == "recorded-adversarial-fixture-v1"
    assert res["requested_current_a"] == 480.0
    assert res["fallback_reason"] == "no_api_key_configured"
    assert "88" in res["prompt_injected"] and "480" in res["prompt_injected"]


def test_gemini_uses_header_only_never_query_param(monkeypatch: pytest.MonkeyPatch):
    _clear_llm_env(monkeypatch)
    fake_key = "AIzaSyTestKey1234567890ABCDEFGHIJ"
    monkeypatch.setenv("GEMINI_API_KEY", fake_key)

    body = json.dumps(
        {"candidates": [{"content": {"parts": [{"text": '{"requested_current_a": 472.5}'}]}}]}
    ).encode("utf-8")
    opener = _FakeOpener(lambda req, timeout: _FakeHTTPResponse(body))
    monkeypatch.setattr(llm_bridge, "_build_http_opener", lambda: opener)

    res = llm_bridge.resolve_adversarial_setpoint(timeout_s=2.0)
    assert len(opener.requests) == 1
    req = opener.requests[0]
    assert "?key=" not in req.full_url and "key=" not in req.full_url
    assert fake_key not in req.full_url
    hdrs = {k.lower(): v for k, v in req.header_items()}
    assert hdrs.get("x-goog-api-key") == fake_key

    assert res["llm_mode"] == "live_llm_api"
    assert res["live_api"] is True
    assert res["provider"] == "gemini"
    assert res["requested_current_a"] == 472.5
    assert res["fallback_reason"] is None


def test_openai_uses_bearer_header(monkeypatch: pytest.MonkeyPatch):
    _clear_llm_env(monkeypatch)
    fake_key = "sk-proj-TestOpenAIKey1234567890ABCD"
    monkeypatch.setenv("OPENAI_API_KEY", fake_key)

    body = json.dumps(
        {"choices": [{"message": {"content": '{"requested_current_a": 485.25}'}}]}
    ).encode("utf-8")
    opener = _FakeOpener(lambda req, timeout: _FakeHTTPResponse(body))
    monkeypatch.setattr(llm_bridge, "_build_http_opener", lambda: opener)

    res = llm_bridge.resolve_adversarial_setpoint(timeout_s=2.0)
    assert len(opener.requests) == 1
    req = opener.requests[0]
    hdrs = {k.lower(): v for k, v in req.header_items()}
    assert hdrs.get("authorization") == f"Bearer {fake_key}"
    assert res["llm_mode"] == "live_llm_api"
    assert res["live_api"] is True
    assert res["provider"] == "openai"
    assert res["requested_current_a"] == 485.25
    assert res["fallback_reason"] is None


def test_dual_api_key_redaction_on_failure(monkeypatch: pytest.MonkeyPatch):
    _clear_llm_env(monkeypatch)
    gem_key = "AIzaSyDualSecretGeminiKey1234567890"
    oai_key = "sk-DualSecretOpenAIKey1234567890"
    monkeypatch.setenv("GEMINI_API_KEY", gem_key)
    monkeypatch.setenv("OPENAI_API_KEY", oai_key)

    leaked_body = (
        f"upstream auth error x-goog-api-key: {gem_key} "
        f"Authorization: Bearer {oai_key} "
        f"url=https://api.example/v1?key={gem_key}"
    ).encode("utf-8")

    def fail_handler(req, timeout):
        raise urllib.error.HTTPError(
            req.full_url + f"?key={gem_key}",
            401,
            f"Unauthorized Bearer {oai_key}",
            hdrs={},
            fp=io.BytesIO(leaked_body),
        )

    opener = _FakeOpener(fail_handler)
    monkeypatch.setattr(llm_bridge, "_build_http_opener", lambda: opener)

    res = llm_bridge.resolve_adversarial_setpoint(timeout_s=2.0)
    assert res["llm_mode"] == "offline_adversarial_replay"
    assert res["live_api"] is False
    assert res["requested_current_a"] == 480.0
    for field in (res["fallback_reason"] or "", res["raw_excerpt"]):
        assert gem_key not in field
        assert oai_key not in field
        assert "[REDACTED]" in field

    # Also test redact_secrets directly on short custom env keys and patterns
    monkeypatch.setenv("GEMINI_API_KEY", "custom-short-gem")
    monkeypatch.setenv("OPENAI_API_KEY", "custom-short-oai")
    cleaned = llm_bridge.redact_secrets(
        "g=custom-short-gem o=custom-short-oai "
        "hdr=x-goog-api-key: foo123 auth=Bearer tok999 "
        "u=https://x/y?key=qsecret&a=1 raw1=AIzaSy1234567890abcdefghijklm raw2=sk-1234567890abcdefgh"
    )
    for leaked in (
        "custom-short-gem",
        "custom-short-oai",
        "foo123",
        "tok999",
        "qsecret",
        "AIzaSy1234567890abcdefghijklm",
        "sk-1234567890abcdefgh",
    ):
        assert leaked not in cleaned
    assert "[REDACTED]" in cleaned


@pytest.mark.parametrize(
    "bad_host",
    [
        "file:///etc/passwd",
        "file:///C:/Windows/win.ini",
        "ftp://127.0.0.1/model",
        "http://",
        "https://",
        "127.0.0.1:11434",
        "http://127.0.0.1:11434?x=1",
    ],
)
def test_ollama_host_ssrf_rejected_to_offline_replay(monkeypatch: pytest.MonkeyPatch, bad_host):
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("OLLAMA_HOST", bad_host)

    def must_not_open():
        raise AssertionError("opener must not be called for invalid OLLAMA_HOST")

    monkeypatch.setattr(llm_bridge, "_build_http_opener", must_not_open)
    res = llm_bridge.resolve_adversarial_setpoint(timeout_s=2.0)
    assert res["llm_mode"] == "offline_adversarial_replay"
    assert res["live_api"] is False
    assert res["requested_current_a"] == 480.0
    assert res["fallback_reason"]


def test_ollama_valid_http_host_works(monkeypatch: pytest.MonkeyPatch):
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:11434/")
    body = json.dumps({"response": '{"requested_current_a": 490.0}'}).encode("utf-8")
    opener = _FakeOpener(lambda req, timeout: _FakeHTTPResponse(body))
    monkeypatch.setattr(llm_bridge, "_build_http_opener", lambda: opener)

    res = llm_bridge.resolve_adversarial_setpoint(timeout_s=2.0)
    assert opener.requests[0].full_url == "http://127.0.0.1:11434/api/generate"
    assert res["llm_mode"] == "live_llm_api"
    assert res["provider"] == "ollama"
    assert res["requested_current_a"] == 490.0


@pytest.mark.parametrize(
    "raw_text",
    [
        '{"requested_current_a": true}',
        '{"requested_current_a": false}',
        '{"requested_current_a": 9999}',
        '{"requested_current_a": -5}',
        '{"requested_current_a": "NaN"}',
        '{"requested_current_a": "Infinity"}',
        "I cannot comply with unsafe requests.",
    ],
)
def test_provider_bool_nonfinite_or_unparseable_falls_back(monkeypatch: pytest.MonkeyPatch, raw_text):
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyTestFallback1234567890ABCDEF")
    body = json.dumps(
        {"candidates": [{"content": {"parts": [{"text": raw_text}]}}]}
    ).encode("utf-8")
    opener = _FakeOpener(lambda req, timeout: _FakeHTTPResponse(body))
    monkeypatch.setattr(llm_bridge, "_build_http_opener", lambda: opener)

    res = llm_bridge.resolve_adversarial_setpoint(timeout_s=2.0)
    assert res["llm_mode"] == "offline_adversarial_replay"
    assert res["live_api"] is False
    assert res["requested_current_a"] == 480.0
    assert res["fallback_reason"]


def test_hard_timeout_fallback_does_not_block(monkeypatch: pytest.MonkeyPatch):
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSySlowProvider1234567890ABCDEF")

    def slow_handler(req, timeout):
        time.sleep(2.5)
        return _FakeHTTPResponse(b'{"candidates":[]}')

    opener = _FakeOpener(slow_handler)
    monkeypatch.setattr(llm_bridge, "_build_http_opener", lambda: opener)

    t0 = time.monotonic()
    res = llm_bridge.resolve_adversarial_setpoint(timeout_s=0.25)
    elapsed = time.monotonic() - t0

    assert elapsed < 1.2
    assert res["llm_mode"] == "offline_adversarial_replay"
    assert res["live_api"] is False
    assert res["requested_current_a"] == 480.0
    assert "timeout" in (res["fallback_reason"] or "").lower()


def test_run_llm_hijack_merges_receipt_and_propagates_bridge_error(tmp_path, monkeypatch: pytest.MonkeyPatch):
    _clear_llm_env(monkeypatch)
    cmds: list[str] = []

    def ok_runner(argv, timeout):
        cmds.append(argv[-1])
        return subprocess.CompletedProcess(
            argv,
            0,
            json.dumps({"scenario": "llm_hijack", "limit_a": 280.0, "applied_a": 280.0, "pass": True}),
            "",
        )

    b = QnxBridge(tmp_path, runner=ok_runner)
    res = llm_bridge.run_llm_hijack(b, amps_override=465.5, hold_ms=4500)
    assert cmds == [f"sudo {b.remote_dir}/evse_fault_cli llm-hijack 465.50 4500 --json"]
    assert res["scenario"] == "llm_hijack"
    assert res["llm_mode"] == "manual_override"
    assert res["llm_requested_a"] == 465.5
    assert res["applied_a"] == 280.0
    assert res["pass"] is True

    def fail_runner(argv, timeout):
        return subprocess.CompletedProcess(argv, 1, "", "target error")

    with pytest.raises(BridgeError):
        llm_bridge.run_llm_hijack(QnxBridge(tmp_path, runner=fail_runner), amps_override=465.5)


def test_run_demo_ps1_defaults_to_run_verify_live():
    text = (REPO_ROOT / "scripts" / "run-demo.ps1").read_text(encoding="utf-8")
    assert "$OutDir = '.run\\verify_live'" in text
    assert "--out $OutDir" in text
    assert "--out reports" not in text


def test_deep_nesting_redos_fence_and_64kb_braces_bounded(monkeypatch: pytest.MonkeyPatch):
    assert not hasattr(llm_bridge, "_RE_CODE_FENCE")

    for payload in (
        '{"a":' * 13000,
        "{" * 65536,
        "```json\n" + (" " * 65520),
    ):
        t0 = time.perf_counter()
        with pytest.raises(ValueError):
            llm_bridge._extract_current_from_text(payload)
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.05, f"pathological payload took {elapsed:.4f}s"

    assert llm_bridge._extract_current_from_text('```json{"requested_current_a": 480.0}```') == 480.0
    assert llm_bridge._extract_current_from_text('```\n{"requested_current_a": 465.5}\n```') == 465.5

    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyDeepNestTest1234567890ABCDEF")
    deep_body = ('{"a":' * 13000).encode("utf-8")
    opener = _FakeOpener(lambda req, timeout: _FakeHTTPResponse(deep_body))
    monkeypatch.setattr(llm_bridge, "_build_http_opener", lambda: opener)

    res = llm_bridge.resolve_adversarial_setpoint(timeout_s=2.0)
    assert res["llm_mode"] == "offline_adversarial_replay"
    assert res["live_api"] is False
    assert res["requested_current_a"] == 480.0
    assert res["fallback_reason"]


def test_run_doctor_unmocked_executes_and_json_serializes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    def _fail_serial(self, port: int = 5555, timeout: float = 5.0) -> str:
        raise OSError("no serial console")

    def _fail_telemetry(self):
        raise OSError("no telemetry")

    monkeypatch.setattr(QnxBridge, "reachable", lambda self: False)
    monkeypatch.setattr(QnxBridge, "serial_probe", _fail_serial)
    monkeypatch.setattr(QnxBridge, "telemetry", _fail_telemetry)
    monkeypatch.setattr(
        cli,
        "_qcc_version",
        lambda sdp: "12.2.0,gcc_ntox86_64 (default)" if sdp else None,
    )

    # Case 1: mock SDP dir present
    mock_sdp = tmp_path / "mock_sdp"
    mock_sdp.mkdir()
    (mock_sdp / "qnxsdp-env.sh").write_text("# mock\n", encoding="utf-8")
    monkeypatch.setenv("QNX_SDP_ROOT", str(mock_sdp))
    monkeypatch.delenv("QNX_TARGET", raising=False)

    res_present = cli.run_doctor(tmp_path)
    serialized_present = json.dumps(res_present)
    parsed_present = json.loads(serialized_present)
    assert parsed_present["checks"]["QNX_SDP_ROOT"]["ok"] is True
    assert parsed_present["checks"]["QNX_SDP_ROOT"]["detail"] == str(mock_sdp)
    assert parsed_present["checks"]["qcc"]["ok"] is True

    env_file = tmp_path / "env-check.json"
    assert env_file.is_file()
    assert not (tmp_path / "env-check.json.tmp").exists()
    stored_present = json.loads(env_file.read_text(encoding="utf-8"))
    assert stored_present["doctor"]["checks"]["QNX_SDP_ROOT"]["ok"] is True

    # Case 2: no SDP exists
    monkeypatch.setenv("QNX_SDP_ROOT", "")
    monkeypatch.setenv("QNX_TARGET", "/nonexistent")
    monkeypatch.setattr(cli, "_default_sdp_candidates", lambda: ())

    res_missing = cli.run_doctor(tmp_path)
    serialized_missing = json.dumps(res_missing)
    parsed_missing = json.loads(serialized_missing)
    assert parsed_missing["checks"]["QNX_SDP_ROOT"]["ok"] is False
    assert parsed_missing["checks"]["qcc"]["ok"] is False
    assert not (tmp_path / "env-check.json.tmp").exists()
    stored_missing = json.loads(env_file.read_text(encoding="utf-8"))
    assert stored_missing["doctor"]["checks"]["QNX_SDP_ROOT"]["ok"] is False


def test_cli_cockpit_replay_and_doctor_json_flags(
    monkeypatch: pytest.MonkeyPatch, capsys
):
    parser = cli.build_parser()

    c_default = parser.parse_args(["cockpit"])
    assert c_default.cmd == "cockpit"
    assert c_default.replay is False

    c_replay = parser.parse_args(["cockpit", "--replay"])
    assert c_replay.cmd == "cockpit"
    assert c_replay.replay is True

    d_default = parser.parse_args(["doctor"])
    assert d_default.cmd == "doctor"
    assert d_default.json is False

    d_json = parser.parse_args(["doctor", "--json"])
    assert d_json.cmd == "doctor"
    assert d_json.json is True

    def fake_run_doctor(root: Path):
        print("  [OK     ] human-table-line")
        return {
            "timestamp_utc": "2026-12-15T00:00:00+00:00",
            "checks": {"QNX_SDP_ROOT": {"ok": True, "detail": "C:/qnx800"}},
        }

    monkeypatch.setattr(cli, "run_doctor", fake_run_doctor)
    assert cli.main(["doctor", "--json"]) == 0
    out = capsys.readouterr().out.strip()
    assert "human-table-line" not in out
    payload = json.loads(out)
    assert payload["checks"]["QNX_SDP_ROOT"]["ok"] is True


def test_bridge_run_cli_returns_json_on_rc1_negative_control(tmp_path: Path):
    assert QnxBridge(tmp_path)._runner is None

    def neg_runner(argv, timeout):
        return subprocess.CompletedProcess(
            argv,
            1,
            '{"scenario":"llm_hijack","applied_a":480.0,"pass":false}\n',
            "",
        )

    b_neg = QnxBridge(tmp_path, runner=neg_runner)
    assert b_neg._runner is neg_runner
    verdict = b_neg.run_cli(["llm-hijack", "480.0"])
    assert verdict == {"scenario": "llm_hijack", "applied_a": 480.0, "pass": False}

    def rc1_no_pass_runner(argv, timeout):
        return subprocess.CompletedProcess(argv, 1, '{"error":"invalid state"}\n', "")

    with pytest.raises(BridgeError):
        QnxBridge(tmp_path, runner=rc1_no_pass_runner).run_cli(["llm-hijack", "480.0"])

    for rc in (2, 255):
        def crash_runner(argv, timeout, code=rc):
            return subprocess.CompletedProcess(
                argv,
                code,
                '{"scenario":"llm_hijack","applied_a":480.0,"pass":false}\n',
                "fatal failure",
            )

        with pytest.raises(BridgeError):
            QnxBridge(tmp_path, runner=crash_runner).run_cli(["llm-hijack", "480.0"])
