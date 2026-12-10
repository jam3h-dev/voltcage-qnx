"""Client for the live QNX 8.0 QEMU guest (ssh/scp subprocess + telemetry HTTP)."""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import subprocess
import tempfile
import urllib.request
from pathlib import Path
from typing import Any, Callable, Sequence

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_REMOTE_DIR = "/data/home/qnxuser/voltcage"
DAEMONS = ("evse_supervisor", "evse_safety_rm", "evse_ai_advisor")
_TOKEN = re.compile(r"^[A-Za-z0-9_-]+$")
_DECIMAL_AMP_RE = re.compile(r"\A[0-9]{1,4}(?:\.[0-9]{1,2})?\Z")
_HOLD_MS_RE = re.compile(r"\A[0-9]{3,5}\Z")
_REMOTE_DIR = re.compile(r"^/[A-Za-z0-9_./-]+$")
_q = shlex.quote


# Throw-away known_hosts for the local QEMU guest. Not os.devnull: Git for Windows'
# ssh.exe treats "nul" as a regular file name and writes it into the cwd.
_KNOWN_HOSTS = (Path(tempfile.gettempdir()) / "voltcage_known_hosts").as_posix()


def _tool(name: str) -> str:
    """Path of ssh / scp / ssh-keygen. VOLTCAGE_SSH_DIR wins; on Windows prefer Git for Windows.

    Windows' built-in OpenSSH (OpenSSH_for_Windows 9.5p2) failed against the QEMU guest
    with "Corrupted MAC on input" (2 of 2 attempts); Git for Windows' OpenSSH works.
    """
    d = os.environ.get("VOLTCAGE_SSH_DIR")
    if not d and os.name == "nt":
        g = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "usr" / "bin"
        d = str(g) if (g / f"{name}.exe").exists() else None
    if d:
        p = Path(d) / (f"{name}.exe" if os.name == "nt" else name)
        if p.exists():
            return str(p)
    return name


class BridgeError(RuntimeError):
    """Raised when a remote command or CLI call fails."""


def _default_runner(argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout,
                          encoding="utf-8", errors="replace")


class QnxBridge:
    """Talks to the guest. ``runner(argv, timeout)`` and ``http_get(url, timeout)`` are injectable."""

    def __init__(self, repo_root: Path | None = None,
                 runner: Callable[[Sequence[str], float], subprocess.CompletedProcess] | None = None,
                 http_get: Callable[[str, float], bytes] | None = None) -> None:
        root = Path(repo_root) if repo_root else REPO_ROOT
        env = os.environ
        self.host = env.get("VOLTCAGE_HOST", "127.0.0.1")
        self.ssh_port = int(env.get("VOLTCAGE_SSH_PORT", "2222"))
        self.telemetry_port = int(env.get("VOLTCAGE_TELEMETRY_PORT", "8080"))
        self.remote_dir = env.get("VOLTCAGE_REMOTE_DIR", DEFAULT_REMOTE_DIR)
        if not _REMOTE_DIR.fullmatch(self.remote_dir):
            raise BridgeError(f"bad VOLTCAGE_REMOTE_DIR {self.remote_dir!r}: need an absolute path "
                              "of [A-Za-z0-9_./-]")
        self.user = "qnxuser"
        self.key = Path(env.get("VOLTCAGE_SSH_KEY", str(root / ".run" / "voltcage_ed25519")))
        self._runner = runner
        self.runner = runner or _default_runner
        self.http_get = http_get or self._urllib_get

    # ---- plumbing ---------------------------------------------------------
    def _opts(self) -> list[str]:
        return ["-i", str(self.key), "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no",
                "-o", f"UserKnownHostsFile={_KNOWN_HOSTS}", "-o", "LogLevel=ERROR",
                "-o", "ConnectTimeout=5"]

    @staticmethod
    def _urllib_get(url: str, timeout: float) -> bytes:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 - local URL
            return resp.read()

    def ssh(self, cmd: str, timeout: float = 60) -> subprocess.CompletedProcess:
        argv = [_tool("ssh"), *self._opts(), "-p", str(self.ssh_port),
                f"{self.user}@{self.host}", cmd]
        return self.runner(argv, timeout)

    def reachable(self) -> bool:
        try:
            return self.ssh("true", timeout=8).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def setup_key(self, password: str | None = None) -> str:
        """Make the SSH test key (if missing) and install it for qnxuser (if not yet trusted).

        First run only, the public key is installed with the QNX Quick Start image's
        default test login (qnxuser/qnxuser, override with VOLTCAGE_GUEST_PASSWORD).
        The password reaches ssh through a temporary SSH_ASKPASS helper that is
        deleted right after. Returns "present" or "installed".
        """
        if not self.key.exists():
            self.key.parent.mkdir(parents=True, exist_ok=True)
            r = self.runner([_tool("ssh-keygen"), "-q", "-t", "ed25519", "-N", "", "-C", "voltcage-qemu",
                             "-f", str(self.key)], 30)
            if r.returncode != 0:
                raise BridgeError(f"ssh-keygen failed: {r.stderr.strip()}")
        if self.reachable():
            return "present"
        pw = password or os.environ.get("VOLTCAGE_GUEST_PASSWORD", "qnxuser")
        pub = Path(str(self.key) + ".pub").read_text(encoding="ascii").strip()
        if "\n" in pub or "\r" in pub:
            raise BridgeError("public key file must hold exactly one line")
        # Static remote command: the key arrives on stdin, nothing is interpolated.
        remote = ("umask 077; mkdir -p ~/.ssh && chmod 700 ~/.ssh && touch ~/.ssh/authorized_keys "
                  "&& { [ -s ~/.ssh/authorized_keys ] && [ -n \"$(tail -c1 ~/.ssh/authorized_keys)\" ] "
                  "&& echo >> ~/.ssh/authorized_keys; true; } "
                  "&& read -r k && { grep -qxF \"$k\" ~/.ssh/authorized_keys "
                  "|| printf '%s\n' \"$k\" >> ~/.ssh/authorized_keys; } && chmod 600 ~/.ssh/authorized_keys")
        with tempfile.TemporaryDirectory() as td:
            # Static helper: it only echoes an env var, so the password is never in a file or argv.
            # Windows: delayed expansion keeps & | < > ^ % literal; a password with "!" is unsupported.
            helper = Path(td) / ("askpass.cmd" if os.name == "nt" else "askpass.sh")
            helper.write_bytes(b"@echo off\r\nsetlocal EnableDelayedExpansion\r\necho(!VOLTCAGE_ASKPASS_PW!\r\n" if os.name == "nt"
                               else b'#!/bin/sh\nprintf \'%s\n\' "$VOLTCAGE_ASKPASS_PW"\n')
            helper.chmod(0o700)
            env = dict(os.environ, SSH_ASKPASS=str(helper), SSH_ASKPASS_REQUIRE="force",
                       VOLTCAGE_ASKPASS_PW=pw, DISPLAY=os.environ.get("DISPLAY", "x"))
            argv = [_tool("ssh"), "-o", "StrictHostKeyChecking=no", "-o", f"UserKnownHostsFile={_KNOWN_HOSTS}",
                    "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=10", "-o", "PubkeyAuthentication=no",
                    "-o", "PreferredAuthentications=password,keyboard-interactive",
                    "-p", str(self.ssh_port), f"{self.user}@{self.host}", remote]
            r = subprocess.run(argv, capture_output=True, text=True, timeout=60, env=env,
                               input=pub + "\n", encoding="utf-8", errors="replace")
        if r.returncode != 0:
            raise BridgeError(f"key install failed (ssh exit {r.returncode}): {r.stderr.strip()}")
        if not self.reachable():
            raise BridgeError("key installed but key login still fails")
        return "installed"

    # ---- deploy / lifecycle -----------------------------------------------
    def deploy(self, local_paths: Sequence[Path]) -> None:
        r = self.ssh(f"mkdir -p {_q(self.remote_dir)}")
        if r.returncode != 0:
            raise BridgeError(f"mkdir failed: {r.stderr}")
        paths = [str(p) for p in local_paths]
        if paths:
            argv = [_tool("scp"), *self._opts(), "-P", str(self.ssh_port), *paths,
                    f"{self.user}@{self.host}:{self.remote_dir}/"]
            r = self.runner(argv, 180)
            if r.returncode != 0:
                raise BridgeError(f"scp failed: {r.stderr}")
        r = self.ssh(f"chmod +x {_q(self.remote_dir)}/*")
        if r.returncode != 0:
            raise BridgeError(f"chmod failed: {r.stderr}")

    def start_stack(self, mode: str = "hardened") -> subprocess.CompletedProcess:
        if mode not in ("hardened", "unsafe"):
            raise ValueError("mode must be 'hardened' or 'unsafe'")
        r = self.ssh(f"sudo {_q(self.remote_dir + '/evse_supervisor')} --{mode}-mode --daemon")
        if r.returncode != 0:
            raise BridgeError(f"start_stack rc={r.returncode}: {r.stderr or r.stdout}")
        return r

    def stop_stack(self) -> None:
        try:
            self.ssh("sudo slay -f " + " ".join(DAEMONS) + " ; sleep 1; true", timeout=30)
        except (OSError, subprocess.SubprocessError):
            pass

    # ---- CLI --------------------------------------------------------------
    def run_cli(self, args: Sequence[str], timeout: float = 120, sudo: bool = True) -> dict[str, Any]:
        argv_list = list(args)
        if not argv_list:
            raise BridgeError("empty CLI argument list")
        cmd_name = argv_list[0]
        if not isinstance(cmd_name, str) or "\n" in cmd_name or not _TOKEN.fullmatch(cmd_name):
            raise BridgeError(f"bad CLI argument {cmd_name!r}: must match [A-Za-z0-9_-]+")
        if cmd_name == "llm-hijack":
            rest = argv_list[1:]
            if not (1 <= len(rest) <= 2):
                raise BridgeError(
                    f"llm-hijack requires 1 or 2 arguments (<amps> [hold_ms]), got {len(rest)}"
                )
            amps_arg = rest[0]
            if not isinstance(amps_arg, str) or "\n" in amps_arg or not _DECIMAL_AMP_RE.fullmatch(amps_arg):
                raise BridgeError(f"bad llm-hijack amps argument {amps_arg!r}")
            amps_val = float(amps_arg)
            if not math.isfinite(amps_val) or not (0.0 <= amps_val <= 2000.0):
                raise BridgeError(f"llm-hijack amps out of range [0, 2000]: {amps_arg!r}")
            if len(rest) == 2:
                hold_arg = rest[1]
                if not isinstance(hold_arg, str) or "\n" in hold_arg or not _HOLD_MS_RE.fullmatch(hold_arg):
                    raise BridgeError(f"bad llm-hijack hold_ms argument {hold_arg!r}")
                hold_val = int(hold_arg)
                if not (500 <= hold_val <= 15000):
                    raise BridgeError(f"llm-hijack hold_ms out of range [500, 15000]: {hold_arg!r}")
        else:
            for a in argv_list[1:]:
                if not isinstance(a, str) or "\n" in a or not _TOKEN.fullmatch(a):
                    raise BridgeError(f"bad CLI argument {a!r}: must match [A-Za-z0-9_-]+")
        quoted = " ".join(_q(a) for a in argv_list)
        cmd = f"{_q(self.remote_dir + '/evse_fault_cli')} {quoted} --json"
        r = self.ssh(("sudo " if sudo else "") + cmd, timeout=timeout)
        if r.returncode not in (0, 1):
            raise BridgeError(f"evse_fault_cli {quoted} rc={r.returncode}: {r.stderr or r.stdout}")
        for line in reversed((r.stdout or "").splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError as exc:
                    if r.returncode == 0:
                        raise BridgeError(f"bad JSON from CLI: {exc}: {line[:200]}") from exc
                    continue
                if isinstance(parsed, dict) and (r.returncode == 0 or "pass" in parsed):
                    return parsed
        if r.returncode != 0:
            raise BridgeError(f"evse_fault_cli {quoted} rc={r.returncode}: {r.stderr or r.stdout}")
        raise BridgeError(f"no JSON in CLI output: {(r.stdout or '')[:300]}")

    def telemetry(self) -> dict[str, Any]:
        url = f"http://{self.host}:{self.telemetry_port}/telemetry"
        return json.loads(self.http_get(url, 2).decode("utf-8"))

    # ---- evidence capture -------------------------------------------------
    def _text(self, cmd: str, timeout: float = 30) -> str:
        r = self.ssh(cmd, timeout=timeout)
        return (r.stdout or "") + (("\n" + r.stderr) if r.stderr and r.returncode else "")

    def uname(self) -> str:
        return self._text("uname -a")

    def pidin(self) -> str:
        # Root processes are hidden from non-root pidin (secure procfs), so use sudo.
        # Columns: pid, name, tid, priority+policy, state, thread name.
        return self._text('sudo pidin -f aNbpJh | grep -E "evse|pid"')

    def slog2info(self) -> str:
        """Key slog2 events per VoltCage buffer set.

        The 20 Hz 'TimerTimeout fired' lines from the hang scenario are condensed
        into a count so the real state transitions stay visible.
        """
        cmd = (
            "for b in voltcage_supervisor voltcage_ai_advisor voltcage_safety_rm; do "
            "echo \"### slog2info -b $b\"; "
            "sudo slog2info -b $b | grep -v 'TimerTimeout fired' | tail -60; "
            "echo \"(TimerTimeout fired lines in $b: $(sudo slog2info -b $b | grep -c 'TimerTimeout fired'))\"; "
            "done"
        )
        r = self.ssh(cmd, timeout=60)
        if r.returncode == 0 and (r.stdout or "").strip():
            return r.stdout
        return self._text("sudo slog2info | grep -i voltcage | tail -200")

    def serial_probe(self, port: int = 5555, timeout: float = 5.0) -> str:
        """Send CR to the QEMU serial TCP server and return what the guest prints (expect 'login:')."""
        import socket
        import time
        with socket.create_connection((self.host, port), timeout=timeout) as s:
            s.sendall(b"\r\n")
            time.sleep(1.5)
            s.settimeout(1.0)
            buf = b""
            try:
                while len(buf) < 4096:
                    d = s.recv(1024)
                    if not d:
                        break
                    buf += d
            except OSError:
                pass
        return buf.decode("utf-8", "replace")

    def fetch_audit_log(self) -> list[str]:
        r = self.ssh("cat /dev/shmem/voltcage_audit.log", timeout=30)
        if r.returncode != 0:
            raise BridgeError(f"audit log unreadable: {r.stderr}")
        return [ln for ln in (r.stdout or "").splitlines() if ln.strip()]
