"""Tests for the BranchFrequenciesProto wire format."""

from __future__ import annotations

import pytest

from ipgo2propeller.model import BranchFrequencies, NotTakenBranch, TakenBranch
from ipgo2propeller.proto import (
    ProtoError,
    decode_branch_frequencies,
    encode_branch_frequencies,
    encode_varint,
    format_textproto,
    read_branch_frequencies,
    write_branch_frequencies,
)


class TestVarint:
    @pytest.mark.parametrize(
        "value, expected",
        [
            (0, b"\x00"),
            (1, b"\x01"),
            (127, b"\x7f"),
            (128, b"\x80\x01"),
            (300, b"\xac\x02"),
            ((1 << 63) - 1, b"\xff" * 8 + b"\x7f"),
            ((1 << 64) - 1, b"\xff" * 9 + b"\x01"),
        ],
    )
    def test_encode_varint(self, value, expected):
        assert encode_varint(value) == expected

    def test_negative_value_uses_twos_complement(self):
        assert encode_varint(-1) == b"\xff" * 9 + b"\x01"

    def test_value_out_of_range(self):
        with pytest.raises(ProtoError):
            encode_varint(1 << 64)


def test_known_wire_bytes():
    frequencies = BranchFrequencies()
    frequencies.add_taken(1, 2, 3)
    frequencies.add_not_taken(5, 7)
    # taken_counts {source: 1 dest: 2 count: 3}
    # not_taken_counts {address: 5 count: 7}
    assert encode_branch_frequencies(frequencies) == bytes.fromhex(
        "0a06080110021803120408051007"
    )


def test_empty_message():
    assert encode_branch_frequencies(BranchFrequencies()) == b""
    decoded = decode_branch_frequencies(b"")
    assert decoded.taken == {}
    assert decoded.not_taken == {}


def test_round_trip_and_sorted_output():
    frequencies = BranchFrequencies()
    frequencies.add_taken(0x3000, 0x3010, 5)
    frequencies.add_taken(0x1000, 0x1010, 25)
    frequencies.add_taken(0x1000, 0x1010, 5)  # merged into the same edge
    frequencies.add_taken(0x2000, 0x2010, 0)  # ignored
    frequencies.add_not_taken(0x1020, 7)
    frequencies.add_not_taken(0x1000, 3)
    frequencies.add_not_taken(0x1020, 1)
    frequencies.add_not_taken(0x2000, -1)  # ignored

    raw = encode_branch_frequencies(frequencies)
    decoded = decode_branch_frequencies(raw)
    assert decoded.taken == {
        (0x1000, 0x1010): 30,
        (0x3000, 0x3010): 5,
    }
    assert decoded.not_taken == {0x1000: 3, 0x1020: 8}

    taken, not_taken = decoded.to_sorted()
    assert taken == [
        TakenBranch(0x1000, 0x1010, 30),
        TakenBranch(0x3000, 0x3010, 5),
    ]
    assert not_taken == [
        NotTakenBranch(0x1000, 3),
        NotTakenBranch(0x1020, 8),
    ]
    # Encoding is deterministic and order-independent of insertion.
    assert encode_branch_frequencies(decoded) == raw


def test_merge():
    first = BranchFrequencies()
    first.add_taken(1, 2, 3)
    first.add_not_taken(9, 4)
    second = BranchFrequencies()
    second.add_taken(1, 2, 10)
    second.add_taken(5, 6, 1)
    second.add_not_taken(9, 1)
    first.merge(second)
    assert first.taken == {(1, 2): 13, (5, 6): 1}
    assert first.not_taken == {9: 5}


def test_decode_skips_unknown_fields():
    valid_taken = bytes.fromhex("0a06080110021803")
    # Unknown varint field 3 (=150), unknown length-delimited field 4, and an
    # unknown 32-bit fixed field 5.
    unknown = (
        bytes.fromhex("189601")
        + bytes.fromhex("2202aabb")
        + bytes.fromhex("2d01020304")
    )
    decoded = decode_branch_frequencies(unknown + valid_taken)
    assert decoded.taken == {(1, 2): 3}

    # Unknown fields inside a message are skipped as well.
    payload = bytes.fromhex("0807") + bytes.fromhex("7809") + bytes.fromhex("1008") + bytes.fromhex("1802")
    message = bytes([0x0A, len(payload)]) + payload
    decoded = decode_branch_frequencies(message)
    assert decoded.taken == {(7, 8): 2}


def test_decode_truncated_data_raises():
    with pytest.raises(ProtoError):
        decode_branch_frequencies(b"\x80")  # truncated varint
    with pytest.raises(ProtoError):
        decode_branch_frequencies(b"\x0a\x05\x08\x01")  # length past end
    with pytest.raises(ProtoError):
        decode_branch_frequencies(b"\x0a\x02\x08\x80")  # truncated inner varint


def test_decode_rejects_invalid_varint_and_wire_type():
    with pytest.raises(ProtoError):
        decode_branch_frequencies(b"\x80" * 11)  # varint too long
    with pytest.raises(ProtoError):
        decode_branch_frequencies(b"\x0b")  # wire type 3 (deprecated group)


def test_textproto_and_file_round_trip(tmp_path):
    frequencies = BranchFrequencies()
    frequencies.add_taken(0x1000, 0x1010, 4)
    frequencies.add_not_taken(0x1008, 2)
    text = format_textproto(frequencies)
    assert text == (
        "taken_counts { source: 4096 dest: 4112 count: 4 }\n"
        "not_taken_counts { address: 4104 count: 2 }\n"
    )
    assert format_textproto(BranchFrequencies()) == ""

    path = tmp_path / "freq.pb"
    write_branch_frequencies(str(path), frequencies)
    loaded = read_branch_frequencies(str(path))
    assert loaded.taken == frequencies.taken
    assert loaded.not_taken == frequencies.not_taken
    assert path.read_bytes() == encode_branch_frequencies(frequencies)
