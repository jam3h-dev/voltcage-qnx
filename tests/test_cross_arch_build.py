"""Verify non-destructive ARM64 (aarch64le) cross-compilation and ELF headers."""
from __future__ import annotations

import os
import pathlib
import re
import struct
import subprocess
from typing import Any

import pytest

from voltcage import cli

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
QNX_TARGET_DIR = REPO_ROOT / "qnx_target"
BINARIES = (
    "evse_safety_rm",
    "evse_ai_advisor",
    "evse_supervisor",
    "evse_fault_cli",
)
REQUIRED_ARM64_LIBS = ("libc.so", "libm.so", "libslog2.so", "libsocket.so")

ELF_MAGIC = b"\x7fELF"
ELFCLASS64 = 2
ELFDATA2LSB = 1
EM_X86_64 = 62
EM_AARCH64 = 183

WARNING_RE = re.compile(r"\bwarning:", re.IGNORECASE)


def _resolve_aarch64le_sdp_root(
    env_check: dict[str, Any] | None = None,
) -> tuple[pathlib.Path | None, str | None]:
    sdp = cli._find_sdp_path(env_check)
    if sdp is None:
        return None, "QNX SDP not found (set QNX_SDP_ROOT or source qnxsdp-env)"

    host_dir = sdp / "host"
    has_arm_conf = host_dir.is_dir() and (
        any(host_dir.glob("*/*/etc/qcc/**/gcc_ntoaarch64le.conf"))
        or any(host_dir.glob("**/etc/qcc/**/gcc_ntoaarch64le.conf"))
    )
    if not has_arm_conf:
        return None, f"QNX SDP at {sdp} is missing gcc_ntoaarch64le.conf"

    arm_dir = sdp / "target" / "qnx" / "aarch64le"
    missing_libs = [
        lib
        for lib in REQUIRED_ARM64_LIBS
        if not ((arm_dir / "lib" / lib).is_file() or (arm_dir / "usr" / "lib" / lib).is_file())
    ]
    if missing_libs:
        return (
            None,
            f"QNX SDP at {sdp} is missing aarch64le libs: {', '.join(missing_libs)}",
        )

    return sdp, None


def _assert_elf64_le(binary_path: pathlib.Path, expected_machine: int) -> None:
    assert binary_path.is_file(), f"Missing ELF binary: {binary_path}"
    with binary_path.open("rb") as fh:
        hdr = fh.read(20)
    assert len(hdr) == 20, f"Truncated ELF header in {binary_path}: {len(hdr)} bytes"
    assert hdr[:4] == ELF_MAGIC, f"Invalid ELF magic in {binary_path}: {hdr[:4]!r}"
    assert hdr[4] == ELFCLASS64, f"Expected ELFCLASS64 (2) in {binary_path}, got {hdr[4]}"
    assert hdr[5] == ELFDATA2LSB, f"Expected ELFDATA2LSB (1) in {binary_path}, got {hdr[5]}"
    (e_machine,) = struct.unpack("<H", hdr[18:20])
    assert e_machine == expected_machine, (
        f"Expected e_machine={expected_machine} in {binary_path}, got {e_machine}"
    )


def test_sdp_discovery_handles_missing_bogus_x86_only_and_full_aarch64le(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert b"\r\n" not in (REPO_ROOT / "scripts" / "build-qnx.sh").read_bytes()

    monkeypatch.setattr(cli, "_default_sdp_candidates", lambda: ())
    monkeypatch.setattr(cli, "_load_env_check", lambda _root: {})
    monkeypatch.delenv("QNX_SDP_ROOT", raising=False)
    monkeypatch.delenv("QNX_TARGET", raising=False)

    # 1. Missing SDP
    assert cli._find_sdp_path({}) is None
    assert cli._find_sdp({}) is None
    sdp, reason = _resolve_aarch64le_sdp_root({})
    assert sdp is None and reason

    # 2. Bogus QNX_TARGET must never walk up to '/' or 'C:\'
    monkeypatch.setenv("QNX_TARGET", "/nonexistent_qnx_dir/target/qnx")
    assert cli._find_sdp_path({}) is None
    sdp, reason = _resolve_aarch64le_sdp_root({})
    assert sdp is None and reason

    # Explicit bogus QNX_SDP_ROOT must fail closed even when env_check has a valid SDP
    valid_fallback = tmp_path / "valid_fallback"
    valid_fallback.mkdir()
    (valid_fallback / "qnxsdp-env.sh").write_text("# mock\n", encoding="utf-8")
    monkeypatch.setenv("QNX_SDP_ROOT", str(tmp_path / "bogus_sdp"))
    assert cli._find_sdp_path({"qnx_sdp_root": str(valid_fallback)}) is None
    sdp, reason = _resolve_aarch64le_sdp_root({"qnx_sdp_root": str(valid_fallback)})
    assert sdp is None and reason

    empty_dir = tmp_path / "empty_dir"
    empty_dir.mkdir()
    monkeypatch.setenv("QNX_SDP_ROOT", str(empty_dir))
    assert cli._find_sdp_path({"qnx_sdp_root": str(valid_fallback)}) is None

    # 3. Mock x86_only SDP tree
    monkeypatch.delenv("QNX_TARGET", raising=False)
    x86_sdp = tmp_path / "x86_only"
    x86_conf = x86_sdp / "host" / "linux" / "x86_64" / "etc" / "qcc" / "gcc" / "12.2.0" / "gcc_ntox86_64.conf"
    x86_conf.parent.mkdir(parents=True, exist_ok=True)
    x86_conf.write_text("", encoding="utf-8")
    (x86_sdp / "qnxsdp-env.sh").write_text("# mock x86_64\n", encoding="utf-8")
    x86_lib = x86_sdp / "target" / "qnx" / "x86_64" / "lib" / "libc.so"
    x86_lib.parent.mkdir(parents=True, exist_ok=True)
    x86_lib.write_bytes(b"")

    monkeypatch.setenv("QNX_SDP_ROOT", str(x86_sdp))
    assert cli._find_sdp_path({}) == x86_sdp
    assert cli._find_sdp({}) == str(x86_sdp)
    sdp, reason = _resolve_aarch64le_sdp_root({})
    assert sdp is None and reason and "gcc_ntoaarch64le.conf" in reason

    # 4. Mock full_aarch64le SDP tree discovered via QNX_TARGET parent walk
    monkeypatch.delenv("QNX_SDP_ROOT", raising=False)
    arm_sdp = tmp_path / "full_aarch64le"
    arm_conf = arm_sdp / "host" / "linux" / "x86_64" / "etc" / "qcc" / "gcc" / "12.2.0" / "gcc_ntoaarch64le.conf"
    arm_conf.parent.mkdir(parents=True, exist_ok=True)
    arm_conf.write_text("", encoding="utf-8")
    (arm_sdp / "qnxsdp-env.sh").write_text("# mock aarch64le\n", encoding="utf-8")

    qnx_target = arm_sdp / "target" / "qnx"
    arm_lib_dir = qnx_target / "aarch64le" / "lib"
    arm_usr_lib_dir = qnx_target / "aarch64le" / "usr" / "lib"
    arm_lib_dir.mkdir(parents=True, exist_ok=True)
    arm_usr_lib_dir.mkdir(parents=True, exist_ok=True)

    # Incomplete ARM64 sysroot (missing libsocket.so) must report missing lib
    for lib in REQUIRED_ARM64_LIBS[:-1]:
        (arm_lib_dir / lib).write_bytes(b"")
    monkeypatch.setenv("QNX_TARGET", str(qnx_target))
    assert cli._find_sdp_path({}) == arm_sdp
    sdp, reason = _resolve_aarch64le_sdp_root({})
    assert sdp is None and reason and "libsocket.so" in reason

    # Complete ARM64 sysroot (4th lib under usr/lib) succeeds
    (arm_usr_lib_dir / REQUIRED_ARM64_LIBS[-1]).write_bytes(b"")
    sdp, reason = _resolve_aarch64le_sdp_root({})
    assert sdp == arm_sdp and reason is None


def test_aarch64le_cross_compile_non_destructive() -> None:
    sdp_root, reason = _resolve_aarch64le_sdp_root()
    if sdp_root is None:
        if os.environ.get("VOLTCAGE_REQUIRE_QNX_SDP") == "1":
            pytest.fail(reason or "QNX SDP required")
        pytest.skip(reason or "QNX SDP not found")

    if os.name == "nt":
        cmd = [
            "cmd",
            "/c",
            str(REPO_ROOT / "scripts" / "build-qnx.bat"),
            "ARCH=aarch64le",
            "clean",
            "all",
        ]
    else:
        cmd = [
            "sh",
            str(REPO_ROOT / "scripts" / "build-qnx.sh"),
            "ARCH=aarch64le",
            "clean",
            "all",
        ]

    proc = subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        env={**os.environ, "QNX_SDP_ROOT": str(sdp_root)},
        capture_output=True,
        text=True,
        check=False,
    )
    combined = f"{proc.stdout}\n{proc.stderr}"
    assert proc.returncode == 0, f"aarch64le build failed (rc={proc.returncode}):\n{combined}"
    assert "gcc_ntoaarch64le" in combined, f"Expected aarch64le compiler invocation:\n{combined}"

    warning_lines = [line for line in combined.splitlines() if WARNING_RE.search(line)]
    assert not warning_lines, f"Compiler warnings detected in aarch64le build:\n" + "\n".join(
        warning_lines
    )

    arm_dir = QNX_TARGET_DIR / "build-aarch64le"
    for name in BINARIES:
        _assert_elf64_le(arm_dir / name, EM_AARCH64)

    x86_dir = QNX_TARGET_DIR / "build"
    if x86_dir.is_dir():
        for name in BINARIES:
            bin_path = x86_dir / name
            if bin_path.is_file():
                _assert_elf64_le(bin_path, EM_X86_64)
