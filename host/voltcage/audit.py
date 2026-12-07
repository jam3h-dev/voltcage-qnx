"""SHA-256 hash-chain audit log: build, parse and verify.

Line format: ``seq|t_ns|event|detail|prev_hash|hash``
hash = sha256_hex(f"{seq}|{t_ns}|{event}|{detail}|{prev_hash}")
"""

from __future__ import annotations

import hashlib
from typing import Iterable, NamedTuple

GENESIS = "0" * 64
_HEX = set("0123456789abcdef")


class Entry(NamedTuple):
    seq: int
    t_ns: int
    event: str
    detail: str
    prev_hash: str
    hash: str

    def line(self) -> str:
        return "|".join((str(self.seq), str(self.t_ns), self.event, self.detail,
                         self.prev_hash, self.hash))


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compute_hash(seq: int, t_ns: int, event: str, detail: str, prev: str) -> str:
    return sha256_hex(f"{seq}|{t_ns}|{event}|{detail}|{prev}")


def make_entry(seq: int, t_ns: int, event: str, detail: str, prev: str) -> Entry:
    if "|" in event or "|" in detail or "\n" in event or "\n" in detail:
        raise ValueError("event/detail must not contain '|' or newline")
    return Entry(seq, t_ns, event, detail, prev, compute_hash(seq, t_ns, event, detail, prev))


def build_chain(events: Iterable[tuple[int, str, str]]) -> list[Entry]:
    """Build a chain from (t_ns, event, detail) tuples; seq starts at 0."""
    chain: list[Entry] = []
    prev = GENESIS
    for seq, (t_ns, event, detail) in enumerate(events):
        e = make_entry(seq, t_ns, event, detail, prev)
        chain.append(e)
        prev = e.hash
    return chain


def parse_line(line: str) -> Entry:
    """Parse one log line; raise ValueError if malformed."""
    parts = line.rstrip("\r\n").split("|")
    if len(parts) != 6:
        raise ValueError(f"expected 6 fields, got {len(parts)}")
    seq_s, t_s, event, detail, prev, h = parts
    try:
        seq, t_ns = int(seq_s), int(t_s)
    except ValueError as exc:
        raise ValueError("non-numeric seq/t_ns") from exc
    for name, val in (("prev_hash", prev), ("hash", h)):
        if len(val) != 64 or not set(val) <= _HEX:
            raise ValueError(f"{name} is not 64 lowercase hex chars")
    return Entry(seq, t_ns, event, detail, prev, h)


def verify_chain(lines: Iterable[str]) -> tuple[bool, str | None, list[str]]:
    """Verify a chain. Returns (ok, tip_hash_or_None, errors)."""
    errors: list[str] = []
    prev = GENESIS
    expect_seq = 0
    tip: str | None = None
    for raw in lines:
        if raw.strip() == "":
            continue
        try:
            e = parse_line(raw)
        except ValueError as exc:
            errors.append(f"seq {expect_seq}: malformed line ({exc})")
            expect_seq += 1
            continue
        if e.seq != expect_seq:
            errors.append(f"seq gap/reorder: expected {expect_seq} got {e.seq}")
        if e.prev_hash != prev:
            if expect_seq == 0:
                errors.append("bad genesis: first prev_hash is not 64 zeros")
            else:
                errors.append(f"seq {e.seq}: prev-link break")
        if compute_hash(e.seq, e.t_ns, e.event, e.detail, e.prev_hash) != e.hash:
            errors.append(f"seq {e.seq}: hash mismatch (entry edited)")
        prev = e.hash
        tip = e.hash
        expect_seq += 1
    return (not errors, tip, errors)


# Fixed regression vector so the C implementation can be cross-checked.
KNOWN_CHAIN_VECTOR: list[tuple[int, int, str, str]] = [
    (0, 1000, "BOOT", "mode=hardened"),
    (1, 2000, "STATE", "STATE_B->STATE_C"),
    (2, 3000, "TRIP", "GFCI 45.0mA contactor=OPEN"),
]
SHA256_ABC = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


def known_chain() -> list[Entry]:
    return build_chain([(t, ev, d) for _, t, ev, d in KNOWN_CHAIN_VECTOR])


def known_chain_tip() -> str:
    return known_chain()[-1].hash

#: Hard-coded regression tip of KNOWN_CHAIN_VECTOR (tests assert it equals the computed one).
KNOWN_CHAIN_TIP = "4cb39cdff6226401fdf146621d308841703bfb35541239f4c328f7c32c765c2c"
