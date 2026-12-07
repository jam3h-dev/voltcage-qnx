import hashlib

from voltcage import audit as A

EVENTS = [(1000, "BOOT", "mode=hardened"), (2000, "STATE", "STATE_B->STATE_C"),
          (3000, "TRIP", "GFCI 45.0mA contactor=OPEN"), (4000, "RESET", "ok"), (5000, "STATE", "STATE_C")]


def lines():
    return [e.line() for e in A.build_chain(EVENTS)]


def test_sha256_known_answer():
    assert hashlib.sha256(b"abc").hexdigest() == A.SHA256_ABC
    assert A.sha256_hex("abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


def test_known_chain_vector_regression():
    assert [(s, t, e, d) for s, t, e, d in A.KNOWN_CHAIN_VECTOR] == [
        (0, 1000, "BOOT", "mode=hardened"), (1, 2000, "STATE", "STATE_B->STATE_C"),
        (2, 3000, "TRIP", "GFCI 45.0mA contactor=OPEN")]
    assert A.known_chain_tip() == A.KNOWN_CHAIN_TIP
    assert A.KNOWN_CHAIN_TIP == "4cb39cdff6226401fdf146621d308841703bfb35541239f4c328f7c32c765c2c"
    ok, tip, errs = A.verify_chain([e.line() for e in A.known_chain()])
    assert ok and tip == A.KNOWN_CHAIN_TIP and errs == []


def test_genesis_prev_is_zeros():
    assert A.build_chain(EVENTS)[0].prev_hash == "0" * 64


def test_valid_chain_verifies():
    ok, tip, errs = A.verify_chain(lines())
    assert ok and errs == [] and tip == A.build_chain(EVENTS)[-1].hash


def test_empty_log_ok_with_no_tip():
    assert A.verify_chain([]) == (True, None, [])
    assert A.verify_chain(["", "\n"]) == (True, None, [])


def test_edited_detail_fails():
    ls = lines()
    ls[2] = ls[2].replace("45.0mA", "05.0mA")
    ok, _, errs = A.verify_chain(ls)
    assert not ok and any("hash mismatch" in e for e in errs)


def test_deleted_middle_line_fails():
    ls = lines()
    del ls[2]
    ok, _, errs = A.verify_chain(ls)
    assert not ok
    assert any("seq gap" in e for e in errs) and any("prev-link" in e for e in errs)


def test_reordered_lines_fail():
    ls = lines()
    ls[1], ls[2] = ls[2], ls[1]
    ok, _, errs = A.verify_chain(ls)
    assert not ok and errs


def test_tampered_hash_with_recomputed_line_breaks_next_link():
    chain = A.build_chain(EVENTS)
    forged = A.make_entry(2, 3000, "TRIP", "GFCI 00.0mA contactor=OPEN", chain[2].prev_hash)
    ls = [e.line() for e in chain]
    ls[2] = forged.line()  # self-consistent line, but successor still links to old hash
    ok, _, errs = A.verify_chain(ls)
    assert not ok
    assert any(e.startswith("seq 3") and "prev-link" in e for e in errs)


def test_bad_genesis():
    e0 = A.make_entry(0, 1, "BOOT", "x", "1" * 64)
    ok, _, errs = A.verify_chain([e0.line()])
    assert not ok and any("genesis" in e for e in errs)


def test_truncated_and_malformed_lines():
    ls = lines()
    ls[1] = ls[1][:40]
    ok, _, errs = A.verify_chain(ls)
    assert not ok and any("malformed" in e for e in errs)
    ok, _, _ = A.verify_chain(["garbage"])
    assert not ok
    ok, _, _ = A.verify_chain(["a|b|c|d|" + "0" * 64 + "|" + "0" * 64])
    assert not ok


def test_make_entry_rejects_separator():
    import pytest
    with pytest.raises(ValueError):
        A.make_entry(0, 1, "E", "a|b", A.GENESIS)


def test_roundtrip_parse():
    e = A.build_chain(EVENTS)[1]
    assert A.parse_line(e.line() + "\n") == e
