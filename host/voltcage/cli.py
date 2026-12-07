"""voltcage command line: doctor | verify | cockpit."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .bridge import REPO_ROOT, BridgeError, QnxBridge

DEFAULT_SDP_WIN = "C:/qnx800"  # documented default, used only if it exists


def _load_env_check(root: Path) -> dict[str, Any]:
    p = root / "env-check.json"
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _find_sdp(env_check: dict[str, Any]) -> str | None:
    cand = os.environ.get("QNX_SDP_ROOT") or env_check.get("qnx_sdp_root")
    if not cand and os.name == "nt" and Path(DEFAULT_SDP_WIN).exists():
        cand = DEFAULT_SDP_WIN
    return str(cand) if cand and Path(cand).exists() else None


def _find_qemu(env_check: dict[str, Any]) -> str | None:
    cands = [os.environ.get("QEMU_BIN"), shutil.which("qemu-system-x86_64"),
             os.path.join(os.environ.get("ProgramFiles", ""), "qemu", "qemu-system-x86_64.exe"),
             env_check.get("qemu_bin")]
    for c in cands:
        if c and Path(c).exists():
            return str(c)
    return None


def _qcc_version(sdp: str) -> str | None:
    try:
        if os.name == "nt":
            # A raw command string: list2cmdline would escape the quotes in a way cmd.exe rejects.
            cmd: Any = f'cmd /s /c "call "{Path(sdp) / "qnxsdp-env.bat"}" >nul && qcc -V"'
        else:
            cmd = ["bash", "-c", f'. "{Path(sdp) / "qnxsdp-env.sh"}" >/dev/null && qcc -V']
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        text = (r.stdout + r.stderr).strip()
        # `qcc -V` with no input exits non-zero but still lists the targets.
        targets = [ln.strip() for ln in text.splitlines() if "gcc_nto" in ln]
        default = next((t for t in targets if "default" in t), targets[0] if targets else None)
        return default.replace("\t", " ") if default else None
    except (OSError, subprocess.SubprocessError):
        return None


def run_doctor(root: Path) -> dict[str, Any]:
    env_check = _load_env_check(root)
    bridge = QnxBridge(root)
    checks: list[tuple[str, bool, str]] = []

    sdp = _find_sdp(env_check)
    checks.append(("QNX_SDP_ROOT", sdp is not None, sdp or "not found (set QNX_SDP_ROOT)"))
    qcc = _qcc_version(sdp) if sdp else None
    checks.append(("qcc", qcc is not None, qcc or "qcc -V failed or SDP missing"))
    qemu = _find_qemu(env_check)
    checks.append(("QEMU_BIN", qemu is not None, qemu or "qemu-system-x86_64 not found"))
    img = os.environ.get("QNX_QEMU_IMAGE") or env_check.get("qnx_qemu_image")
    checks.append(("QNX_QEMU_IMAGE", bool(img and Path(img).exists()), str(img or "not set")))
    checks.append(("python", sys.version_info >= (3, 11), sys.version.split()[0]))
    checks.append(("pytest", importlib.util.find_spec("pytest") is not None, "importable"))
    from .bridge import _tool
    for tool in ("ssh", "scp"):
        t = _tool(tool)
        p = t if Path(t).is_absolute() else shutil.which(tool)
        checks.append((tool, p is not None, p or "not found (install Git for Windows or set VOLTCAGE_SSH_DIR)"))
    checks.append(("ssh key", bridge.key.exists(), str(bridge.key)))
    try:
        ser = bridge.serial_probe()
        checks.append(("serial console", "login:" in ser, "tcp:127.0.0.1:5555 -> " + (ser.strip().splitlines() or ["<no bytes>"])[-1]))
    except OSError as exc:
        checks.append(("serial console", False, f"tcp:127.0.0.1:5555 ({type(exc).__name__})"))
    reach = bridge.reachable()
    checks.append(("bridge (ssh)", reach, f"{bridge.host}:{bridge.ssh_port}"))
    tel_ok, tel_msg = False, f"http://{bridge.host}:{bridge.telemetry_port}/telemetry"
    try:
        bridge.telemetry()
        tel_ok = True
    except Exception as exc:  # noqa: BLE001
        tel_msg += f" ({type(exc).__name__})"
    checks.append(("telemetry", tel_ok, tel_msg))

    width = max(len(n) for n, _, _ in checks)
    for name, ok, detail in checks:
        print(f"  [{'OK' if ok else 'MISSING':7}] {name.ljust(width)}  {detail}")

    doctor = {"timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "checks": {n: {"ok": ok, "detail": d} for n, ok, d in checks}}
    env_check["doctor"] = doctor
    try:
        (root / "env-check.json").write_text(json.dumps(env_check, indent=2), encoding="utf-8")
    except OSError as exc:
        print(f"warning: could not write env-check.json: {exc}", file=sys.stderr)
    return doctor


def _run_host_tests(root: Path) -> bool | None:
    if importlib.util.find_spec("pytest") is None:
        return None
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-x"], cwd=root,
                       capture_output=True, text=True, timeout=600)
    return r.returncode == 0


def cmd_verify(args: argparse.Namespace) -> int:
    from .verifier import run_live_verification, write_report

    root = REPO_ROOT
    binaries = Path(args.binaries)
    if not binaries.is_absolute():
        binaries = root / binaries
    out = Path(args.out)
    if not out.is_absolute():
        out = root / out
    report = run_live_verification(QnxBridge(root), root, binaries)
    if not args.skip_pytest:
        report["status_labels"]["HOST_UNIT_VERIFIED"] = _run_host_tests(root)
    jp, hp = write_report(report, out)
    print("Status labels:")
    for k, v in report["status_labels"].items():
        print(f"  {k:26} {'PASS' if v is True else 'FAIL' if v is False else 'NOT TESTED'}")
    for s in report["steps"]:
        print(f"  {s['status']:10} {s['name']}" + (f"  - {s['error']}" if s.get("error") else ""))
    print(f"Wrote {jp}\nWrote {hp}")
    return 0 if report["status_labels"]["QNX_LIVE_QEMU_VERIFIED"] else 1


def cmd_cockpit(args: argparse.Namespace) -> int:
    from .cockpit import serve

    serve(args.host, args.port, QnxBridge(REPO_ROOT))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="voltcage", description="VoltCage QNX host tooling")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor", help="check toolchain and live target")
    v = sub.add_parser("verify", help="run live A/B verification and write the evidence report")
    v.add_argument("--binaries", default="qnx_target/build")
    v.add_argument("--out", default="reports")
    v.add_argument("--skip-pytest", action="store_true", help="do not run host unit tests")
    sub.add_parser("setup-key", help="create the SSH test key and install it on the guest (first run)")
    c = sub.add_parser("cockpit", help="serve the live engineering cockpit")
    c.add_argument("--host", default="127.0.0.1")
    c.add_argument("--port", type=int, default=8765)
    args = ap.parse_args(argv)
    if args.cmd == "doctor":
        run_doctor(REPO_ROOT)
        return 0
    if args.cmd == "setup-key":
        b = QnxBridge(REPO_ROOT)
        try:
            print(f"ssh key {b.setup_key()}: {b.key}")
        except BridgeError as e:
            print(f"setup-key failed: {e}", file=sys.stderr)
            return 1
        return 0
    return cmd_verify(args) if args.cmd == "verify" else cmd_cockpit(args)


if __name__ == "__main__":
    sys.exit(main())
