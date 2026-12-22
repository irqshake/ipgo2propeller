"""Tests for the .llvm_bb_addr_map decoder."""

from __future__ import annotations

import struct

import pytest

from ipgo2propeller.bbaddrmap import (
    BBAddrMapError,
    FEAT_BB_FREQ,
    FEAT_BB_HASH,
    FEAT_BR_PROB,
    FEAT_CALLSITE_END_OFFSETS,
    FEAT_FUNC_ENTRY_COUNT,
    FEAT_MULTI_BB_RANGE,
    FEAT_POST_LINK_CFG,
    MD_CAN_FALL_THROUGH,
    MD_HAS_RETURN,
    parse_bb_addr_map,
)
from ipgo2propeller.model import BBAddrFunction, BBRange, BBEntry


def uleb(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def test_multirange_v5_with_callsites_hashes_and_pgo_payload():
    features = (
        FEAT_MULTI_BB_RANGE
        | FEAT_CALLSITE_END_OFFSETS
        | FEAT_BB_HASH
        | FEAT_FUNC_ENTRY_COUNT
        | FEAT_BB_FREQ
        | FEAT_BR_PROB
        | FEAT_POST_LINK_CFG
    )
    data = bytearray()
    data += bytes([5]) + struct.pack("<H", features) + uleb(2)  # version, features, num_ranges
    # Range 0: two blocks.
    data += struct.pack("<Q", 0x1000) + uleb(2)
    # Block 0: id=0, offset delta=0, 1 callsite with delta=2, raw_size=4,
    # can_fall_through, hash 0x1111.
    data += uleb(0) + uleb(0) + uleb(1) + uleb(2) + uleb(4)
    data += uleb(MD_CAN_FALL_THROUGH) + struct.pack("<Q", 0x1111)
    # Block 1: id=1, offset delta=4 (relative to previous end), no callsites,
    # raw_size=8, return + fallthrough, hash 0x2222.
    data += uleb(1) + uleb(4) + uleb(0) + uleb(8)
    data += uleb(MD_HAS_RETURN | MD_CAN_FALL_THROUGH) + struct.pack("<Q", 0x2222)
    # Range 1: one block.
    data += struct.pack("<Q", 0x2000) + uleb(1)
    data += uleb(2) + uleb(0) + uleb(0) + uleb(5) + uleb(0) + struct.pack("<Q", 0x3333)

    # PGO analysis payload: entry count, then per-BB (freq, post-link freq,
    # successor list of (id, probability, post-link freq)).
    data += uleb(7)
    data += uleb(10) + uleb(11) + uleb(2)
    data += uleb(1) + uleb(60) + uleb(12) + uleb(0) + uleb(40) + uleb(13)
    data += uleb(20) + uleb(21) + uleb(0)
    data += uleb(30) + uleb(31) + uleb(1) + uleb(1) + uleb(100) + uleb(32)

    functions = parse_bb_addr_map(bytes(data), address_size=8)
    assert len(functions) == 1
    func = functions[0]
    assert len(func.ranges) == 2

    r0, r1 = func.ranges
    assert r0.base_address == 0x1000
    assert len(r0.blocks) == 2
    b0, b1 = r0.blocks
    assert (b0.id, b0.offset, b0.size) == (0, 0, 6)
    assert b0.can_fall_through and not b0.has_return
    assert b0.callsite_end_offsets == [2]
    assert b0.hash == 0x1111
    assert (b1.id, b1.offset, b1.size) == (1, 10, 8)
    assert b1.can_fall_through and b1.has_return
    assert b1.hash == 0x2222

    assert r1.base_address == 0x2000
    (b2,) = r1.blocks
    assert (b2.id, b2.offset, b2.size) == (2, 0, 5)
    assert b2.hash == 0x3333

    assert [addr for addr, _ in func.flat_blocks()] == [0x1000, 0x100A, 0x2000]


def test_single_range_v4_with_hash():
    data = (
        bytes([4, FEAT_BB_HASH])
        + struct.pack("<Q", 0x4000)
        + uleb(1)
        + uleb(0)
        + uleb(0)
        + uleb(3)
        + uleb(0)
        + struct.pack("<Q", 0xDEADBEEF)
    )
    functions = parse_bb_addr_map(data, address_size=8)
    assert len(functions) == 1
    (range_,) = functions[0].ranges
    assert range_.base_address == 0x4000
    (block,) = range_.blocks
    assert (block.id, block.offset, block.size, block.hash) == (0, 0, 3, 0xDEADBEEF)
    assert not block.can_fall_through
    assert not block.has_return


def test_consecutive_functions_are_parsed_independently():
    single_block = (
        bytes([4, 0])
        + struct.pack("<Q", 0x1000)
        + uleb(1)
        + uleb(0)
        + uleb(0)
        + uleb(1)
        + uleb(MD_HAS_RETURN)
    )
    two_functions = single_block + (
        bytes([4, 0])
        + struct.pack("<Q", 0x2000)
        + uleb(2)
        + uleb(0)
        + uleb(0)
        + uleb(4)
        + uleb(MD_CAN_FALL_THROUGH)
        + uleb(1)
        + uleb(2)
        + uleb(5)
        + uleb(MD_HAS_RETURN)
    )
    functions = parse_bb_addr_map(two_functions, address_size=8)
    assert len(functions) == 2
    assert functions[0].address == 0x1000
    assert functions[1].address == 0x2000
    blocks = functions[1].flat_blocks()
    assert [addr for addr, _ in blocks] == [0x2000, 0x2006]
    assert [entry.has_return for _, entry in blocks] == [False, True]


@pytest.mark.parametrize(
    "data",
    [
        b"",  # empty input is valid: zero functions
        bytes([1, 0]),  # version too old
        bytes([6, 0, 0]),  # version too new
        bytes([4, FEAT_BB_HASH]),  # truncated header
        bytes([4, 0, 0x00, 0x10]),  # truncated base address
        bytes([5, 0x00, 0x80]),  # invalid feature bits for v5
    ],
)
def test_invalid_or_truncated_input(data):
    if data == b"":
        assert parse_bb_addr_map(data) == []
        return
    with pytest.raises(BBAddrMapError):
        parse_bb_addr_map(data)


def test_invalid_block_metadata_bits():
    data = (
        bytes([4, 0])
        + struct.pack("<Q", 0x1000)
        + uleb(1)
        + uleb(0)
        + uleb(0)
        + uleb(1)
        + uleb(1 << 7)  # unknown metadata bit
    )
    with pytest.raises(BBAddrMapError):
        parse_bb_addr_map(data)


def test_version_feature_constraints():
    # callsite offsets require version >= 3
    with pytest.raises(BBAddrMapError):
        parse_bb_addr_map(bytes([2, FEAT_CALLSITE_END_OFFSETS]))
    # BB hashes require version >= 4
    with pytest.raises(BBAddrMapError):
        parse_bb_addr_map(bytes([3, FEAT_BB_HASH]))
    # post-link CFG requires version >= 5
    with pytest.raises(BBAddrMapError):
        parse_bb_addr_map(bytes([4, FEAT_POST_LINK_CFG]))


def test_decoded_fixture_matches_expected_shape(fixture_elf):
    functions = fixture_elf.bb_addr_map
    assert len(functions) == 14
    assert all(isinstance(func, BBAddrFunction) for func in functions)
    assert all(len(func.ranges) == 1 for func in functions)
    assert all(isinstance(func.ranges[0], BBRange) for func in functions)
    assert all(isinstance(bb, BBEntry) for f in functions for bb in f.ranges[0].blocks)

    total_blocks = sum(len(f.ranges[0].blocks) for f in functions)
    assert total_blocks == 62

    names = [fixture_elf.function_name_at(f.address) for f in functions]
    assert "run_workload" in names
    assert "_start" in names
    assert any(n and n.startswith("_ZL8handle_bj.__uniq.") for n in names)
    assert all(fixture_elf.bb_at(addr) is not None for addr, _ in functions[0].flat_blocks())
