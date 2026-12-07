"""Automated live A/B verification against the QNX QEMU guest, plus evidence report writer.

Honesty rule: nothing is fabricated. If the target is unreachable every live step is
recorded as NOT TESTED and QNX_LIVE_QEMU_VERIFIED stays False.
"""

from __future__ import annotations

import html
import json
import platform
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import __version__, audit, envelope
from .bridge import BridgeError, QnxBridge

BINARIES = ("evse_safety_rm", "evse_ai_advisor", "evse_supervisor", "evse_fault_cli")
REQUIRED_LIVE_STEPS = ("ai_fd_isolation", "envelope_crosscheck", "gfci", "hijack", "hang", "crash", "ab",
                       "audit_chain", "failsafe_nonfinite", "supervisor_auth")
RAW_LIMIT = 4000

HONESTY_NOTE = (
    "Electrical values (voltage, current, GFCI, IMD, temperature) are deterministic simulated ADC "
    "inputs. QNX IPC, scheduling, abilities (procmgr), timers, slog2 and process respawn are live "
    "kernel execution on QNX 8.0 under QEMU. No real high-voltage hardware was involved."
)


def _clip(text: Any) -> str:
    s = text if isinstance(text, str) else json.dumps(text, default=str)
    return s if len(s) <= RAW_LIMIT else s[:RAW_LIMIT] + "\n...[truncated]"


def _step(name: str, status: str, data: Any = None, raw: Any = "", error: str | None = None) -> dict[str, Any]:
    return {"name": name, "status": status, "data": data if data is not None else {},
            "raw": _clip(raw) if raw != "" else "", "error": error}


def check_binaries(binaries_dir: Path) -> dict[str, bool]:
    """Return {name: is_elf} for each expected target binary."""
    out: dict[str, bool] = {}
    for name in BINARIES:
        p = Path(binaries_dir) / name
        try:
            with open(p, "rb") as fh:
                out[name] = fh.read(4) == b"\x7fELF"
        except OSError:
            out[name] = False
    return out


def _scenario(bridge: QnxBridge, name: str, args: list[str], timeout: float = 120) -> dict[str, Any]:
    try:
        data = bridge.run_cli(args, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - recorded, not hidden
        return _step(name, "FAIL", error=f"{type(exc).__name__}: {exc}")
    status = "PASS" if data.get("pass") is True else "FAIL"
    return _step(name, status, data, raw=json.dumps(data, sort_keys=True))


def _envelope_step(bridge: QnxBridge) -> dict[str, Any]:
    name = "envelope_crosscheck"
    try:
        data = bridge.run_cli(["envelope"])
    except Exception as exc:  # noqa: BLE001
        return _step(name, "FAIL", error=f"{type(exc).__name__}: {exc}")
    vectors = data.get("vectors") or []
    mism = envelope.compare_vectors(vectors)
    abc_ok = data.get("sha256_abc") == audit.SHA256_ABC
    tip_ok = data.get("known_chain_tip") == audit.known_chain_tip()
    errors = list(mism)
    if not vectors:
        errors.append("target returned no vectors")
    if not abc_ok:
        errors.append(f"sha256_abc mismatch: {data.get('sha256_abc')!r}")
    if not tip_ok:
        errors.append(f"known_chain_tip mismatch: {data.get('known_chain_tip')!r}")
    summary = {"vector_count": len(vectors), "mismatches": mism, "sha256_abc_match": abc_ok,
               "known_chain_tip_match": tip_ok, "python_known_chain_tip": audit.known_chain_tip(),
               "target_known_chain_tip": data.get("known_chain_tip")}
    return _step(name, "FAIL" if errors else "PASS", summary, raw=json.dumps(data, sort_keys=True),
                 error="; ".join(errors) if errors else None)


def _audit_step(bridge: QnxBridge) -> dict[str, Any]:
    """Verify the SHA-256 chain AND anchor it to the live tip.

    A hash chain alone cannot detect a deleted tail. So the live safety RM's own
    (audit_seq, audit_tip) is read first, and the fetched log must contain that
    exact entry at index audit_seq - 1.
    """
    name = "audit_chain"
    try:
        live = bridge.run_cli(["status"])
        lines = bridge.fetch_audit_log()
    except Exception as exc:  # noqa: BLE001
        return _step(name, "FAIL", error=f"{type(exc).__name__}: {exc}")
    ok, tip, errors = audit.verify_chain(lines)
    if not lines:
        ok, errors = False, errors + ["audit log is empty"]
    live_seq, live_tip = live.get("audit_seq"), live.get("audit_tip")
    anchored = False
    if isinstance(live_seq, int) and live_seq >= 1 and len(lines) >= live_seq:
        try:
            anchored = audit.parse_line(lines[live_seq - 1]).hash == live_tip
        except Exception:  # noqa: BLE001
            anchored = False
    if not anchored:
        ok = False
        errors = errors + [f"log not anchored to live tip (live audit_seq={live_seq}, "
                           f"entries={len(lines)}): truncated or replaced log"]
    return _step(name, "PASS" if ok else "FAIL",
                 {"entries": len(lines), "tip": tip, "live_audit_seq": live_seq, "live_audit_tip": live_tip,
                  "anchored_to_live_tip": anchored, "errors": errors},
                 raw="\n".join(lines[-40:]), error="; ".join(errors) if errors else None)


def _ai_fd_step(bridge: QnxBridge) -> dict[str, Any]:
    """The AI advisor must hold no network fd: no 8080, no socket, no tcp."""
    name = "ai_fd_isolation"
    try:
        r = bridge.ssh("sudo pidin -P evse_ai_advisor fds", timeout=30)
    except Exception as exc:  # noqa: BLE001
        return _step(name, "FAIL", error=f"{type(exc).__name__}: {exc}")
    out = r.stdout or ""
    if r.returncode != 0 or not out.strip():
        return _step(name, "FAIL", raw=out, error=f"pidin failed or empty (rc={r.returncode}): {r.stderr}")
    if "evse_ai_advisor" not in out:
        return _step(name, "FAIL", raw=out, error="advisor not found in pidin output")
    bad = [ln.strip() for ln in out.splitlines()
           if "8080" in ln or "socket" in ln.lower() or "tcp" in ln.lower()]
    return _step(name, "FAIL" if bad else "PASS", {"lines": len(out.splitlines()), "network_lines": bad},
                 raw=out, error=("network fd in AI advisor: " + "; ".join(bad)) if bad else None)


def _failsafe_step(bridge: QnxBridge) -> dict[str, Any]:
    """In-process non-finite checks must pass; non-finite sim writes must be rejected with EINVAL."""
    name = "failsafe_nonfinite"
    errors: list[str] = []
    summary: dict[str, Any] = {}
    try:
        fs = bridge.run_cli(["failsafe"])
        summary["failsafe"] = {k: fs.get(k) for k in ("checks", "failed", "pass")}
        if fs.get("pass") is not True:
            errors.append(f"failsafe failed: {fs.get('failures')}")
        for key, val in (("gfci", "nan"), ("temp", "inf"), ("voltage", "-inf")):
            d = bridge.run_cli(["inject", key, val])
            ok = d.get("errno_name") == "EINVAL" and d.get("rejected") is True and isinstance(d.get("status"), dict)
            summary[f"inject_{key}_{val}"] = {"errno_name": d.get("errno_name"), "rejected": d.get("rejected"),
                                              "status_is_object": isinstance(d.get("status"), dict)}
            if not ok:
                errors.append(f"inject {key} {val} not rejected with EINVAL + status object")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"{type(exc).__name__}: {exc}")
    return _step(name, "FAIL" if errors else "PASS", summary, raw=json.dumps(summary, sort_keys=True),
                 error="; ".join(errors) if errors else None)


def _auth_step(bridge: QnxBridge) -> dict[str, Any]:
    """As non-root, the supervisor must answer EPERM to RM_HELLO, KILL_AI and a forged REGISTER."""
    name = "supervisor_auth"
    try:
        d = bridge.run_cli(["authprobe"], sudo=False)
    except Exception as exc:  # noqa: BLE001
        return _step(name, "FAIL", error=f"{type(exc).__name__}: {exc}")
    errors = [] if d.get("pass") is True else ["authprobe pass is not true"]
    summary: dict[str, Any] = {"euid": d.get("euid")}
    for k in ("rm_hello", "kill_ai", "forged_register"):
        e = (d.get(k) or {}).get("errno_name") if isinstance(d.get(k), dict) else None
        summary[k] = e
        if e != "EPERM":
            errors.append(f"{k} errno_name={e!r}, expected EPERM")
    return _step(name, "FAIL" if errors else "PASS", summary, raw=json.dumps(d, sort_keys=True),
                 error="; ".join(errors) if errors else None)


def _capture(name: str, fn: Callable[[], str]) -> dict[str, Any]:
    try:
        text = fn()
    except Exception as exc:  # noqa: BLE001
        return _step(name, "FAIL", error=f"{type(exc).__name__}: {exc}")
    return _step(name, "PASS" if text.strip() else "FAIL", {"bytes": len(text)}, raw=text,
                 error=None if text.strip() else "empty output")


def run_live_verification(bridge: QnxBridge, repo_root: Path, binaries_dir: Path,
                          settle_s: float = 2.0) -> dict[str, Any]:
    """Run the full live A/B verification and return the report dict."""
    repo_root, binaries_dir = Path(repo_root), Path(binaries_dir)
    elf = check_binaries(binaries_dir)
    accel_file = repo_root / ".run" / "qemu.accel"
    report: dict[str, Any] = {
        "tool": "voltcage-qnx", "version": __version__,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "host": {"platform": platform.platform(), "python": platform.python_version(),
                 "machine": platform.machine()},
        "qemu_accel": accel_file.read_text(encoding="utf-8").strip() if accel_file.exists() else None,
        "binaries": elf,
        "honesty_note": HONESTY_NOTE,
        "steps": [],
        "evidence": {},
        "status_labels": {"HOST_UNIT_VERIFIED": None, "QNX_CROSS_COMPILED": all(elf.values()),
                          "QNX_LIVE_QEMU_VERIFIED": False},
    }
    steps: list[dict[str, Any]] = report["steps"]

    if not bridge.reachable():
        reason = (f"QNX guest not reachable at {bridge.host}:{bridge.ssh_port} "
                  f"(key {bridge.key}). Live scenarios were NOT run; no numbers are reported.")
        steps.append(_step("reachability", "NOT TESTED", error=reason))
        for n in ("deploy", "uname", "pidin", *REQUIRED_LIVE_STEPS, "slog2info", "telemetry"):
            steps.append(_step(n, "NOT TESTED", error="target unreachable"))
        report["reason"] = reason
        return report

    steps.append(_step("reachability", "PASS", {"host": bridge.host, "ssh_port": bridge.ssh_port}))

    def guarded(name: str, fn: Callable[[], Any]) -> bool:
        try:
            fn()
            steps.append(_step(name, "PASS"))
            return True
        except Exception as exc:  # noqa: BLE001
            steps.append(_step(name, "FAIL", error=f"{type(exc).__name__}: {exc}"))
            return False

    to_deploy = [binaries_dir / n for n in BINARIES]
    deployed = False
    if not all(p.exists() for p in to_deploy):
        steps.append(_step("deploy", "FAIL", error="binaries missing in " + str(binaries_dir)))
    else:
        # QNX refuses to overwrite a running executable, so stop the stack first.
        bridge.stop_stack()
        deployed = guarded("deploy", lambda: bridge.deploy(to_deploy))
    if deployed:
        guarded("start_stack_hardened", lambda: _must_start(bridge))
        time.sleep(settle_s)

    # Right after the stack starts, before any scenario touches the AI advisor.
    steps.append(_ai_fd_step(bridge))
    steps.append(_capture("uname", bridge.uname))
    steps.append(_capture("pidin", bridge.pidin))
    steps.append(_envelope_step(bridge))
    steps.append(_scenario(bridge, "gfci", ["gfci"]))
    steps.append(_scenario(bridge, "hijack", ["hijack"]))
    steps.append(_scenario(bridge, "hang", ["hang"]))
    steps.append(_scenario(bridge, "crash", ["crash"]))
    steps.append(_scenario(bridge, "ab", ["ab"], timeout=240))
    # After the A/B run: shows the plain-channel advisor thread's inherited priority
    # (no _NTO_CHF_FIXED_PRIORITY) next to the fixed-priority thread.
    steps.append(_capture("pidin_after_ab", bridge.pidin))
    steps.append(_capture("slog2info", bridge.slog2info))
    steps.append(_audit_step(bridge))
    # After the audit anchor so the audit_seq of the A/B scenarios stays unchanged.
    steps.append(_failsafe_step(bridge))
    steps.append(_auth_step(bridge))
    try:
        tel = bridge.telemetry()
        steps.append(_step("telemetry", "PASS", tel, raw=json.dumps(tel, sort_keys=True)))
    except Exception as exc:  # noqa: BLE001
        steps.append(_step("telemetry", "FAIL", error=f"{type(exc).__name__}: {exc}"))

    by_name = {s["name"]: s for s in steps}
    report["evidence"] = {k: by_name[k]["raw"] for k in ("uname", "pidin", "pidin_after_ab", "slog2info")
                          if k in by_name}
    report["evidence"]["ai_fds"] = by_name.get("ai_fd_isolation", {}).get("raw", "")
    audit_data = by_name.get("audit_chain", {}).get("data", {})
    report["evidence"]["audit_tip"] = audit_data.get("tip")
    report["status_labels"]["QNX_LIVE_QEMU_VERIFIED"] = bool(
        deployed and all(by_name.get(n, {}).get("status") == "PASS" for n in REQUIRED_LIVE_STEPS))
    return report


def _must_start(bridge: QnxBridge) -> None:
    bridge.start_stack("hardened")  # raises BridgeError on non-zero exit


# ---------------------------------------------------------------------------
# Report writing
# ---------------------------------------------------------------------------
def _e(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _badge(value: bool | str | None) -> str:
    if value is True or value == "PASS":
        label, cls = "PASS", "pass"
    elif value is False or value == "FAIL":
        label, cls = "FAIL", "fail"
    else:
        label, cls = "NOT TESTED", "nt"
    return f'<span class="badge {cls}">{label}</span>'


def _kv_table(data: dict[str, Any], keys: list[str] | None = None) -> str:
    rows = []
    for k in (keys or [k for k in data if not isinstance(data[k], (dict, list))]):
        if k in data:
            rows.append(f"<tr><th>{_e(k)}</th><td class=\"num\">{_e(data[k])}</td></tr>")
    return "<table>" + "".join(rows) + "</table>" if rows else "<p class=\"dim\">no data</p>"


def render_html(report: dict[str, Any]) -> str:
    labels = report.get("status_labels", {})
    steps = report.get("steps", [])
    by = {s.get("name"): s for s in steps}

    def label_cell(key: str) -> str:
        return f'<div class="label"><div class="lk">{_e(key)}</div>{_badge(labels.get(key))}</div>'

    parts: list[str] = []
    for s in steps:
        name = s.get("name")
        data = s.get("data") if isinstance(s.get("data"), dict) else {}
        body = ""
        if s.get("status") == "NOT TESTED":
            body = f'<p class="dim">{_e(s.get("error") or "not tested")}</p>'
        elif name in ("gfci", "hijack", "hang", "crash"):
            body = _kv_table(data)
            probe = data.get("probe")
            if isinstance(probe, dict):
                rows = "".join(f"<tr><th>{_e(k)}</th><td class=\"num\">{_e(json.dumps(v, sort_keys=True))}</td></tr>"
                               for k, v in probe.items())
                body += f"<h4>probe</h4><table>{rows}</table>"
        elif name == "ab":
            continue
        elif data and name not in ("uname", "pidin", "slog2info"):
            body = _kv_table(data)
        if s.get("error") and s.get("status") != "NOT TESTED":
            body += f'<p class="err">{_e(s["error"])}</p>'
        parts.append(f'<section><h3>{_e(name)} {_badge(s.get("status"))}</h3>{body}</section>')

    ab_html = ""
    ab = by.get("ab", {})
    ab_data = ab.get("data") if isinstance(ab.get("data"), dict) else {}
    if ab.get("status") == "NOT TESTED":
        ab_html = f'<p class="dim">{_e(ab.get("error"))}</p>'
    else:
        uns, har = ab_data.get("unsafe") or {}, ab_data.get("hardened") or {}
        keys = ["missed_cycles", "max_lateness_us", "unsafe_actuations",
                "gfci_trip_latency_us", "ai_timeouts", "blocked_ms"]
        rows = "".join(f"<tr><th>{_e(k)}</th><td class=\"num bad\">{_e(uns.get(k, 'n/a'))}</td>"
                       f"<td class=\"num good\">{_e(har.get(k, 'n/a'))}</td></tr>" for k in keys)
        ab_html = (f"<table><tr><th>metric</th><th>unsafe (monolithic)</th><th>hardened (partitioned)</th></tr>"
                   f"{rows}</table>")
        if ab.get("error"):
            ab_html += f'<p class="err">{_e(ab["error"])}</p>'
    ab_html = f'<section><h3>A/B comparison {_badge(ab.get("status", "NOT TESTED"))}</h3>{ab_html}</section>'

    ev = report.get("evidence", {})
    pres = "".join(f"<h4>{_e(k)}</h4><pre>{_e(ev.get(k) or 'not captured')}</pre>"
                   for k in ("uname", "pidin", "slog2info", "ai_fds", "audit_tip"))
    bins = "".join(f"<tr><th>{_e(k)}</th><td>{_badge(v)}</td></tr>" for k, v in report.get("binaries", {}).items())
    host = report.get("host", {})
    reason = report.get("reason")
    reason_html = f'<div class="warn">{_e(reason)}</div>' if reason else ""

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>VoltCage QNX 8.0 Live Evidence</title>
<style>
:root{{--bg:#0d1117;--panel:#161b22;--line:#30363d;--fg:#e6edf3;--dim:#8b949e;--ok:#3fb950;--bad:#f85149;--nt:#d29922;--acc:#58a6ff}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 system-ui,Segoe UI,Arial,sans-serif}}
header{{padding:28px 32px;border-bottom:1px solid var(--line);background:linear-gradient(180deg,#111826,var(--bg))}}
h1{{margin:0 0 4px;font-size:24px;letter-spacing:.5px}} h3{{margin:0 0 10px;font-size:16px}} h4{{margin:14px 0 6px;color:var(--dim)}}
main{{padding:24px 32px;max-width:1200px;margin:auto}}
.labels{{display:flex;gap:16px;flex-wrap:wrap;margin-top:16px}}
.label{{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:10px 16px}}
.lk{{font:12px ui-monospace,Consolas,monospace;color:var(--dim);margin-bottom:6px}}
.badge{{display:inline-block;padding:2px 10px;border-radius:12px;font:700 12px ui-monospace,Consolas,monospace}}
.pass{{background:#12341d;color:var(--ok);border:1px solid var(--ok)}} .fail{{background:#3d1517;color:var(--bad);border:1px solid var(--bad)}}
.nt{{background:#3a2c0b;color:var(--nt);border:1px solid var(--nt)}}
.note{{border:2px solid var(--acc);background:#0c2036;border-radius:8px;padding:14px 18px;margin:20px 0;font-size:15px}}
.warn{{border:2px solid var(--nt);background:#3a2c0b;border-radius:8px;padding:12px 16px;margin:16px 0}}
section{{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:16px 18px;margin:16px 0}}
table{{border-collapse:collapse;width:100%}} th,td{{text-align:left;padding:4px 10px;border-bottom:1px solid var(--line)}}
th{{color:var(--dim);font-weight:500;width:40%}} .num{{font-family:ui-monospace,Consolas,monospace}}
.bad{{color:var(--bad)}} .good{{color:var(--ok)}} .dim{{color:var(--dim)}} .err{{color:var(--bad);font-family:ui-monospace,Consolas,monospace}}
pre{{background:#010409;border:1px solid var(--line);border-radius:6px;padding:12px;overflow:auto;max-height:360px;font:12px ui-monospace,Consolas,monospace;white-space:pre-wrap;word-break:break-all}}
</style></head><body>
<header><h1>VoltCage QNX 8.0 - Live Evidence Report</h1>
<div class="dim">{_e(report.get("timestamp_utc"))} | host: {_e(host.get("platform"))} | python {_e(host.get("python"))} | QEMU accel: {_e(report.get("qemu_accel") or "unknown")}</div>
<div class="labels">{label_cell("HOST_UNIT_VERIFIED")}{label_cell("QNX_CROSS_COMPILED")}{label_cell("QNX_LIVE_QEMU_VERIFIED")}</div></header>
<main>
<div class="note"><strong>Honesty note.</strong> {_e(report.get("honesty_note") or HONESTY_NOTE)}</div>
{reason_html}
{ab_html}
{"".join(parts)}
<section><h3>Target binaries (ELF check)</h3><table>{bins}</table></section>
<section><h3>Raw evidence</h3>{pres}</section>
</main></body></html>
"""


def write_report(report: dict[str, Any], out_dir: Path) -> tuple[Path, Path]:
    """Write qnx8_live_evidence.json and .html into out_dir; return both paths."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    jp, hp = out / "qnx8_live_evidence.json", out / "qnx8_live_evidence.html"
    jp.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    hp.write_text(render_html(report), encoding="utf-8")
    return jp, hp
