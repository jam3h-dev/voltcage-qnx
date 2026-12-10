"""Guard all README.md line anchors and docs/CODELAB.md C/Make excerpts.

Ensures edits to qnx_target/ never silently shift or drift documented lines.
"""
from __future__ import annotations

import pathlib
import re

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
README_PATH = REPO_ROOT / "README.md"
CODELAB_PATH = REPO_ROOT / "docs" / "CODELAB.md"
QNX_TARGET_DIR = REPO_ROOT / "qnx_target"

ANCHOR_RE = re.compile(r"\[([^\]]+)\]\((qnx_target/[^)#]+)#L(\d+)\)")

# Expected C identifier / API tokens for every README.md #L anchor row.
EXPECTED_README_ANCHORS: dict[tuple[str, int], tuple[str, ...]] = {
    ("qnx_target/src/evse_safety_rm.c", 768): ("iofunc_attr_init", "attr_contactor", "0600"),
    ("qnx_target/src/evse_safety_rm.c", 774): ("resmgr_attach", "EVSE_DEV_CONTACTOR"),
    ("qnx_target/src/evse_ai_advisor.c", 71): ("procmgr_ability",),
    ("qnx_target/src/evse_ai_advisor.c", 92): ("procmgr_ability", "PROCMGR_AID_SETUID"),
    ("qnx_target/src/evse_ai_advisor.c", 84): ("setgroups",),
    ("qnx_target/src/evse_ai_advisor.c", 88): ("setgid", "setuid", "EVSE_AI_UID"),
    ("qnx_target/src/evse_ai_advisor.c", 247): ("ChannelCreate", "_NTO_CHF_FIXED_PRIORITY"),
    ("qnx_target/src/evse_safety_rm.c", 699): ("pthread_setschedparam", "SCHED_FIFO"),
    ("qnx_target/src/evse_safety_rm.c", 316): ("timer_settime", "TIMER_ABSTIME"),
    ("qnx_target/src/evse_safety_rm.c", 794): ("SIGEV_PULSE_INIT", "EVSE_PRIO_SAFETY"),
    ("qnx_target/src/evse_safety_rm.c", 638): (
        "TimerTimeout",
        "_NTO_TIMEOUT_SEND",
        "_NTO_TIMEOUT_REPLY",
    ),
    ("qnx_target/src/evse_safety_rm.c", 732): (
        "pthread_mutexattr_setprotocol",
        "PTHREAD_PRIO_INHERIT",
    ),
    ("qnx_target/src/evse_safety_rm.c", 782): ("pulse_attach", "PULSE_EVSE_GFCI_FAULT"),
    ("qnx_target/src/evse_fault_cli.c", 204): ("MsgSendPulse", "PULSE_EVSE_GFCI_FAULT"),
    ("qnx_target/src/evse_safety_rm.c", 198): ("ClockCycles",),
    ("qnx_target/src/evse_safety_rm.c", 718): ("SYSPAGE_ENTRY", "cycles_per_sec"),
    ("qnx_target/src/evse_supervisor.c", 307): ("name_attach", "EVSE_SUPERVISOR_NAME"),
    ("qnx_target/src/evse_supervisor.c", 348): ("_PULSE_CODE_DISCONNECT", "handle_disconnect"),
    ("qnx_target/src/evse_supervisor.c", 413): ("kill", "SIGKILL"),
    ("qnx_target/src/evse_supervisor.c", 83): ("posix_spawn",),
    ("qnx_target/src/evse_safety_rm.c", 60): ("slog2_register",),
    ("qnx_target/src/evse_supervisor.c", 247): ("LOGF", "PID transition evse_ai_advisor"),
    ("qnx_target/src/evse_ai_advisor.c", 240): ("slog2c",),
    ("qnx_target/src/evse_supervisor.c", 365): ("srcmsglen", "msglen", "EBADMSG"),
    ("qnx_target/src/evse_supervisor.c", 370): ("ConnectClientInfo",),
    ("qnx_target/src/evse_supervisor.c", 218): ("g_ai_spawn_pid", "info->pid"),
    ("qnx_target/src/evse_supervisor.c", 134): ("socket", "SOCK_CLOEXEC"),
    ("qnx_target/src/evse_supervisor.c", 148): ("accept4", "SOCK_CLOEXEC"),
    ("qnx_target/src/evse_ai_advisor.c", 232): ("fd >= 3",),
    ("qnx_target/include/evse_protocol.h", 142): ("isfinite", "TRIP_SENSOR"),
    ("qnx_target/src/evse_safety_rm.c", 528): ("isfinite", "EINVAL"),
}


def _read_lines(path: pathlib.Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines()


def _parse_codelab_blocks() -> list[tuple[int, str, int, int, list[str]]]:
    """Return all ```c and ```make fenced blocks from docs/CODELAB.md.

    Each tuple is (fenced_index_1based, lang, start_line, end_line, body_lines).
    """
    lines = _read_lines(CODELAB_PATH)
    blocks: list[tuple[int, str, int, int, list[str]]] = []
    fenced_idx = 0
    in_block = False
    lang = ""
    start_ln = 0
    buf: list[str] = []

    for lineno, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not in_block:
            if stripped.startswith("```"):
                in_block = True
                fenced_idx += 1
                lang = stripped[3:].strip()
                start_ln = lineno
                buf = []
        else:
            if stripped == "```":
                if lang in ("c", "make"):
                    blocks.append((fenced_idx, lang, start_ln, lineno, buf))
                in_block = False
            else:
                buf.append(line)

    assert not in_block, "Unclosed fenced code block in docs/CODELAB.md"
    return blocks


def _split_ellipsis_chunks(lines: list[str]) -> list[list[str]]:
    chunks: list[list[str]] = []
    cur: list[str] = []
    for line in lines:
        if line.strip() == "...":
            if cur:
                chunks.append(cur)
                cur = []
        else:
            cur.append(line)
    if cur:
        chunks.append(cur)
    return chunks


def _chunks_match_contiguously(chunks: list[list[str]], target_lines: list[str]) -> bool:
    pos = 0
    for chunk in chunks:
        n = len(chunk)
        found = -1
        for i in range(pos, len(target_lines) - n + 1):
            if target_lines[i : i + n] == chunk:
                found = i
                break
        if found == -1:
            return False
        pos = found + n
    return True


def _is_ordered_subsequence(needle: list[str], haystack: list[str]) -> bool:
    it = iter(haystack)
    return all(any(h == n for h in it) for n in needle)


def test_readme_line_anchors() -> None:
    readme_lines = _read_lines(README_PATH)
    found: list[tuple[str, int, str, str]] = []

    for row_text in readme_lines:
        for label, rel_path, line_str in ANCHOR_RE.findall(row_text):
            found.append((rel_path, int(line_str), label, row_text))

    assert len(found) == 31, f"Expected 31 README #L anchors, found {len(found)}"

    found_keys = {(rel_path, ln) for rel_path, ln, _, _ in found}
    assert found_keys == set(EXPECTED_README_ANCHORS.keys()), (
        f"README anchor set drifted: extra={found_keys - set(EXPECTED_README_ANCHORS)}, "
        f"missing={set(EXPECTED_README_ANCHORS) - found_keys}"
    )

    cache: dict[str, list[str]] = {}
    for rel_path, lineno, label, row_text in found:
        full_path = REPO_ROOT / rel_path
        assert full_path.is_file(), f"Anchored file missing: {rel_path}"
        if rel_path not in cache:
            cache[rel_path] = _read_lines(full_path)
        src_lines = cache[rel_path]
        assert 1 <= lineno <= len(src_lines), (
            f"Anchor {rel_path}#L{lineno} ({label}) out of range (file has {len(src_lines)} lines)"
        )
        line_text = src_lines[lineno - 1]
        assert line_text.strip(), f"Anchor {rel_path}#L{lineno} ({label}) points to blank line"
        expected_tokens = EXPECTED_README_ANCHORS[(rel_path, lineno)]
        for tok in expected_tokens:
            assert tok in line_text, (
                f"Anchor {rel_path}#L{lineno} ({label}) mismatch: expected token {tok!r} "
                f"in line {line_text!r} (README row: {row_text!r})"
            )


def test_codelab_code_blocks() -> None:
    blocks = _parse_codelab_blocks()
    c_blocks = [b for b in blocks if b[1] == "c"]
    make_blocks = [b for b in blocks if b[1] == "make"]

    assert len(blocks) == 25, f"Expected 25 c/make blocks in CODELAB.md, found {len(blocks)}"
    assert len(c_blocks) == 24, f"Expected 24 c blocks in CODELAB.md, found {len(c_blocks)}"
    assert len(make_blocks) == 1, f"Expected 1 make block in CODELAB.md, found {len(make_blocks)}"

    qnx_sources: dict[pathlib.Path, list[str]] = {}
    for path in sorted(QNX_TARGET_DIR.rglob("*")):
        if path.is_file() and (path.suffix in (".c", ".h") or path.name == "Makefile"):
            qnx_sources[path] = _read_lines(path)

    verbatim_matches = 0
    subsequence_matches = 0

    for fenced_idx, lang, start_ln, end_ln, body_lines in blocks:
        chunks = _split_ellipsis_chunks(body_lines)
        assert chunks, f"Empty code block at CODELAB.md:L{start_ln}-{end_ln}"

        # Known baseline 1b8d355 exception: Block #22 (evse_thermal_factor, CODELAB.md:L288-295)
        # omits L110 `if (!isfinite(temp_c)) return 0.0;` from evse_protocol.h:L108-114.
        if start_ln == 288 and end_ln == 295:
            assert any("evse_thermal_factor" in line for line in body_lines)
            proto_lines = _read_lines(QNX_TARGET_DIR / "include" / "evse_protocol.h")
            slice_lines = proto_lines[107:114]  # 1-based L108-L114
            assert slice_lines[2].strip() == "if (!isfinite(temp_c)) return 0.0;"
            assert _is_ordered_subsequence(body_lines, slice_lines), (
                f"CODELAB.md:L{start_ln}-{end_ln} (evse_thermal_factor) is no longer an ordered "
                f"subsequence of qnx_target/include/evse_protocol.h:L108-114"
            )
            assert [line for i, line in enumerate(slice_lines) if i != 2] == body_lines
            subsequence_matches += 1
            continue

        matched_files = [
            p for p, flines in qnx_sources.items() if _chunks_match_contiguously(chunks, flines)
        ]
        assert matched_files, (
            f"CODELAB.md fenced block #{fenced_idx} [{lang}] L{start_ln}-{end_ln} "
            f"failed strict contiguous verbatim match in qnx_target/"
        )
        if lang == "make":
            makefile_lines = qnx_sources[QNX_TARGET_DIR / "Makefile"]
            assert makefile_lines[7:12] == body_lines, (
                "CODELAB.md make block must match qnx_target/Makefile lines 8-12 verbatim"
            )
        verbatim_matches += 1

    assert verbatim_matches == 24, f"Expected 24 verbatim blocks, got {verbatim_matches}"
    assert subsequence_matches == 1, f"Expected 1 subsequence block, got {subsequence_matches}"
