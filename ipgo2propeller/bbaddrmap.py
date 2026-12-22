"""Parser for the ``.llvm_bb_addr_map`` (SHT_LLVM_BB_ADDR_MAP) section.

The encoding is documented in ``llvm/include/llvm/Object/BBAddrMap.h`` and
decoded in ``llvm/lib/Object/BBAddrMap.cpp``.  Versions 2 through 5 are
supported, matching LLVM 19-23.
"""

from __future__ import annotations

import struct
from typing import Optional

from .model import BBAddrFunction, BBEntry, BBRange


class BBAddrMapError(ValueError):
    """Raised when the section cannot be decoded."""


# Feature bits (llvm/include/llvm/Object/BBAddrMap.def).
FEAT_FUNC_ENTRY_COUNT = 1 << 0
FEAT_BB_FREQ = 1 << 1
FEAT_BR_PROB = 1 << 2
FEAT_MULTI_BB_RANGE = 1 << 3
FEAT_OMIT_BB_ENTRIES = 1 << 4
FEAT_CALLSITE_END_OFFSETS = 1 << 5
FEAT_BB_HASH = 1 << 6
FEAT_POST_LINK_CFG = 1 << 7

_KNOWN_FEATURES_V5 = (1 << 8) - 1
_KNOWN_FEATURES_PRE_V5 = (1 << 8) - 1

# BB metadata bits.
MD_HAS_RETURN = 1 << 0
MD_HAS_TAIL_CALL = 1 << 1
MD_IS_EH_PAD = 1 << 2
MD_CAN_FALL_THROUGH = 1 << 3
MD_HAS_INDIRECT_BRANCH = 1 << 4
_KNOWN_METADATA = (1 << 5) - 1


class _Cursor:
    __slots__ = ("data", "pos")

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0

    def at_end(self) -> bool:
        return self.pos >= len(self.data)

    def u8(self) -> int:
        if self.pos + 1 > len(self.data):
            raise BBAddrMapError("unexpected end of .llvm_bb_addr_map (u8)")
        value = self.data[self.pos]
        self.pos += 1
        return value

    def u16(self) -> int:
        if self.pos + 2 > len(self.data):
            raise BBAddrMapError("unexpected end of .llvm_bb_addr_map (u16)")
        (value,) = struct.unpack_from("<H", self.data, self.pos)
        self.pos += 2
        return value

    def u64(self) -> int:
        if self.pos + 8 > len(self.data):
            raise BBAddrMapError("unexpected end of .llvm_bb_addr_map (u64)")
        (value,) = struct.unpack_from("<Q", self.data, self.pos)
        self.pos += 8
        return value

    def address(self, address_size: int) -> int:
        if address_size == 8:
            return self.u64()
        if address_size == 4:
            if self.pos + 4 > len(self.data):
                raise BBAddrMapError("unexpected end of .llvm_bb_addr_map (u32)")
            (value,) = struct.unpack_from("<I", self.data, self.pos)
            self.pos += 4
            return value
        raise BBAddrMapError(f"unsupported address size {address_size}")

    def uleb128(self) -> int:
        result = 0
        shift = 0
        while True:
            if self.pos >= len(self.data):
                raise BBAddrMapError("unexpected end of .llvm_bb_addr_map (uleb128)")
            byte = self.data[self.pos]
            self.pos += 1
            result |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return result
            shift += 7
            if shift > 70:
                raise BBAddrMapError("ULEB128 value too large")


def _parse_bb_entry(
    cur: _Cursor, features: int, prev_bb_end: int
) -> BBEntry:
    bb_id = cur.uleb128()
    offset = cur.uleb128()

    callsite_offsets: list[int] = []
    last_callsite_end = 0
    if features & FEAT_CALLSITE_END_OFFSETS:
        num_callsites = cur.uleb128()
        for _ in range(num_callsites):
            last_callsite_end += cur.uleb128()
            callsite_offsets.append(last_callsite_end)

    raw_size = cur.uleb128()
    size = raw_size + last_callsite_end
    metadata = cur.uleb128()
    if metadata & ~_KNOWN_METADATA:
        raise BBAddrMapError(f"invalid BB metadata bits: 0x{metadata:x}")
    bb_hash = cur.u64() if features & FEAT_BB_HASH else 0

    return BBEntry(
        id=bb_id,
        offset=offset + prev_bb_end,
        size=size,
        can_fall_through=bool(metadata & MD_CAN_FALL_THROUGH),
        has_return=bool(metadata & MD_HAS_RETURN),
        has_tail_call=bool(metadata & MD_HAS_TAIL_CALL),
        is_eh_pad=bool(metadata & MD_IS_EH_PAD),
        has_indirect_branch=bool(metadata & MD_HAS_INDIRECT_BRANCH),
        callsite_end_offsets=callsite_offsets,
        hash=bb_hash,
    )


def _skip_pgo_analysis(
    cur: _Cursor, version: int, features: int, total_blocks: int
) -> None:
    """Skip the optional PGO analysis payload emitted with -fprofile-use."""
    if features & FEAT_FUNC_ENTRY_COUNT:
        cur.uleb128()
    if not (features & (FEAT_BB_FREQ | FEAT_BR_PROB)):
        return
    for _ in range(total_blocks):
        if features & FEAT_BB_FREQ:
            cur.uleb128()
        if version >= 5 and features & FEAT_POST_LINK_CFG:
            cur.uleb128()
        if features & FEAT_BR_PROB:
            num_successors = cur.uleb128()
            for _ in range(num_successors):
                cur.uleb128()  # successor BB ID
                cur.uleb128()  # branch probability
                if version >= 5 and features & FEAT_POST_LINK_CFG:
                    cur.uleb128()  # post-link frequency


def parse_bb_addr_map(
    data: bytes, address_size: int = 8
) -> list[BBAddrFunction]:
    """Decode a ``.llvm_bb_addr_map`` section payload.

    ``address_size`` is 8 for ELF64 and 4 for ELF32.
    """
    cur = _Cursor(data)
    functions: list[BBAddrFunction] = []

    while not cur.at_end():
        version = cur.u8()
        if version < 2 or version > 5:
            raise BBAddrMapError(
                f"unsupported .llvm_bb_addr_map version {version} "
                f"(expected 2..5, emitted by LLVM 19-23)"
            )
        if version < 5:
            features = cur.u8()
            if features & ~_KNOWN_FEATURES_PRE_V5:
                raise BBAddrMapError(
                    f"invalid BB address map feature bits: 0x{features:x}"
                )
        else:
            features = cur.u16()
            if features & ~_KNOWN_FEATURES_V5:
                raise BBAddrMapError(
                    f"invalid BB address map feature bits: 0x{features:x}"
                )
        if version < 3 and features & FEAT_CALLSITE_END_OFFSETS:
            raise BBAddrMapError("callsite offsets require version >= 3")
        if version < 4 and features & FEAT_BB_HASH:
            raise BBAddrMapError("BB hash requires version >= 4")
        if version < 5 and features & FEAT_POST_LINK_CFG:
            raise BBAddrMapError("post-link CFG requires version >= 5")

        if features & FEAT_MULTI_BB_RANGE:
            num_ranges = cur.uleb128()
            if num_ranges == 0:
                raise BBAddrMapError("invalid zero number of BB ranges")
            single_base = 0
            single_num_blocks = 0
        else:
            # Single-range encoding: base address and block count come first.
            num_ranges = 1
            single_base = cur.address(address_size)
            single_num_blocks = cur.uleb128()

        ranges: list[BBRange] = []
        total_blocks = 0
        for _ in range(num_ranges):
            if features & FEAT_MULTI_BB_RANGE:
                base_address = cur.address(address_size)
                num_blocks = cur.uleb128()
            else:
                base_address = single_base
                num_blocks = single_num_blocks

            blocks: list[BBEntry] = []
            if not features & FEAT_OMIT_BB_ENTRIES:
                prev_end = 0
                for _ in range(num_blocks):
                    entry = _parse_bb_entry(cur, features, prev_end)
                    blocks.append(entry)
                    # The encoder stores Offset relative to the previous BB's
                    # end; the decoder (and this parser) accumulates it.
                    prev_end = entry.offset + entry.size
                total_blocks += len(blocks)
            ranges.append(BBRange(base_address=base_address, blocks=blocks))

        functions.append(BBAddrFunction(ranges=ranges))

        if features & (FEAT_FUNC_ENTRY_COUNT | FEAT_BB_FREQ | FEAT_BR_PROB):
            _skip_pgo_analysis(cur, version, features, total_blocks)

    return functions
