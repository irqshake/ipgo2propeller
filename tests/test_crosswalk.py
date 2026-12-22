"""Unit tests for crosswalk helpers (apportionment, name matching)."""

from __future__ import annotations

import struct
from types import SimpleNamespace

import pytest

from ipgo2propeller.coverage import (
    CoverageData,
    ProfileFunction,
    ProfileRegion,
)
from ipgo2propeller.crosswalk import (
    ConversionStats,
    CrosswalkAnalyzer,
    FunctionAnalysis,
    _coverage_name_candidates,
    _hamilton,
    _round_fraction,
    _strip_uniq,
    analyze_binary,
    match_profile_functions,
)
from ipgo2propeller.disasm import BBDisasm
from ipgo2propeller.model import BBAddrFunction, BBEntry, BBRange


class TestHamilton:
    def test_basic_apportionment(self):
        # Total 10 over three equal weights: one remainder slot goes to the
        # lowest index after the tie-breaks.
        assert _hamilton(10, [1, 1, 1]) == [4, 3, 3]

    def test_exact_proportions(self):
        assert _hamilton(100, [70, 20, 10]) == [70, 20, 10]
        assert _hamilton(10, [3, 7]) == [3, 7]
        assert _hamilton(0, [1, 2]) == [0, 0]

    def test_degenerate_inputs(self):
        assert _hamilton(10, []) == []
        assert _hamilton(10, [0, 0]) == [0, 0]
        assert _hamilton(-5, [1, 2]) == [0, 0]
        assert _hamilton(7, [1, 2]) == [2, 5]

    @pytest.mark.parametrize(
        "total, weights",
        [
            (1, [1, 1, 1]),
            (7, [1, 2, 3]),
            (1000, [1, 1, 998]),
            (12345, [0, 5, 17, 0, 42]),
            (99, [4, 4, 4, 4]),
        ],
    )
    def test_sum_is_preserved(self, total, weights):
        result = _hamilton(total, weights)
        assert len(result) == len(weights)
        assert sum(result) == total
        assert all(isinstance(part, int) and part >= 0 for part in result)
        for part, weight in zip(result, weights):
            if weight == 0:
                assert part == 0


class TestRoundFraction:
    def test_rounding(self):
        assert _round_fraction(10, 1, 3) == 3
        assert _round_fraction(10, 2, 3) == 7
        assert _round_fraction(2, 1, 1) == 2
        assert _round_fraction(0, 1, 2) == 0
        assert _round_fraction(10, 1, 0) == 0

    def test_stays_within_bounds(self):
        for count in range(0, 20):
            for numerator in range(0, 10):
                value = _round_fraction(count, numerator, 9)
                assert 0 <= value <= count


class TestNameMatching:
    def test_strip_uniq(self):
        assert _strip_uniq("foo") == "foo"
        assert _strip_uniq("foo.__uniq.12345") == "foo"
        assert _strip_uniq("_ZL8handle_dj.__uniq.84776516659094658190596874242915387099") == "_ZL8handle_dj"

    def test_coverage_name_candidates(self):
        assert _coverage_name_candidates("run_workload") == ["run_workload"]
        # Local-linkage functions are reported as "<file>:<symbol>".
        assert _coverage_name_candidates("fixture.c:_ZL4fooj") == [
            "fixture.c:_ZL4fooj",
            "_ZL4fooj",
        ]
        # The unique-linkage suffix is stripped as an additional fallback.
        candidates = _coverage_name_candidates("fixture.c:_ZL4fooj.__uniq.42")
        assert candidates == [
            "fixture.c:_ZL4fooj.__uniq.42",
            "_ZL4fooj.__uniq.42",
            "fixture.c:_ZL4fooj",
            "_ZL4fooj",
        ]


class _Row:
    def __init__(self, file_basename: str) -> None:
        self.file_basename = file_basename


class _Func:
    def __init__(self, address: int) -> None:
        self.address = address


class _FakeImage:
    def __init__(self, functions, files):
        self.bb_addr_map = [_Func(address) for address, _ in functions]
        self._names = dict(functions)
        self._files = files

    def function_name_at(self, address):
        return self._names.get(address)

    def row_for_address(self, address):
        basename = self._files.get(address)
        return _Row(basename) if basename else None


def make_profile(name: str, filename: str = "/src/a.c", count: int = 5) -> ProfileFunction:
    return ProfileFunction(
        name=name,
        count=count,
        filenames=[filename],
        regions=[ProfileRegion(1, 0, 10, 1, count, 0, 0, 0)],
    )


def make_fake_image() -> _FakeImage:
    functions = [
        (0x1000, "run_workload"),
        (0x2000, "_ZL3fooi.__uniq.111"),
        (0x3000, "_ZL3fooi.__uniq.222"),
        (0x4000, "orphan"),
    ]
    files = {
        0x1000: "bench.c",
        0x2000: "a.c",
        0x3000: "b.c",
        0x4000: "c.c",
    }
    return _FakeImage(functions, files)


def test_match_profile_functions_variants():
    image = make_fake_image()
    pf_run = make_profile("run_workload", "/src/bench.c")
    pf_a = make_profile("a.c:_ZL3fooi", "/src/a.c")
    pf_b = make_profile("_ZL3fooi.__uniq.222", "/src/unrelated.c")
    pf_missing = make_profile("does_not_exist", "/src/x.c")
    stats = ConversionStats()

    matched = match_profile_functions(
        image,
        CoverageData(functions=[pf_run, pf_a, pf_b, pf_missing]),
        stats,
    )
    assert matched == {0: pf_run, 1: pf_a, 2: pf_b}
    assert stats.profile_functions_unused == 1


def test_match_profile_functions_duplicate_names_use_file_and_remaining_slots():
    image = make_fake_image()
    first = make_profile("_ZL3fooi", "/src/a.c")
    second = make_profile("_ZL3fooi", "/src/b.c")
    stats = ConversionStats()
    matched = match_profile_functions(
        image, CoverageData(functions=[first, second]), stats
    )
    assert matched == {1: first, 2: second}
    assert stats.profile_functions_unused == 0


def test_match_profile_functions_does_not_reuse_one_elf_function():
    image = make_fake_image()
    # The first profile claims 0x3000 via its exact unique name; the second
    # profile can only fall back to the other function with the same stem.
    exact = make_profile("_ZL3fooi.__uniq.222", "/src/b.c")
    fallback = make_profile("b.c:_ZL3fooi", "/src/b.c")
    stats = ConversionStats()
    matched = match_profile_functions(
        image, CoverageData(functions=[exact, fallback]), stats
    )
    assert matched == {2: exact, 1: fallback}


# ---------------------------------------------------------------------------
# Jump-table resolution
# ---------------------------------------------------------------------------


def _aarch64_code(*words: str) -> bytes:
    return b"".join(
        int(word.replace(" ", ""), 16).to_bytes(4, "little") for word in words
    )


class _MemoryImage:
    """Minimal ElfImage stand-in backed by ``(base, bytes)`` segments."""

    def __init__(
        self,
        segments,
        *,
        arch: str = "aarch64",
        bb_addr_map=None,
        names=None,
    ) -> None:
        self.arch = arch
        self.address_size = 8
        self._segments = sorted(segments)
        self.bb_addr_map = bb_addr_map or []
        self._names = names or {}

    def read_vaddr(self, address: int, size: int) -> bytes:
        for base, data in self._segments:
            if base <= address and address + size <= base + len(data):
                start = address - base
                return data[start : start + size]
        return b""

    def function_name_at(self, address: int):
        return self._names.get(address)

    def row_for_address(self, address: int):
        return None

    def rows_in_range(self, start: int, end: int):
        return []


def _resolve_aarch64_table(
    table_data: bytes,
    *,
    entry_size: int,
    signed: bool,
    shift: int,
    anchor: int = 0x1200,
    relative: bool = True,
    target_addresses=(),
    table_base: int = 0x1500,
) -> list[int]:
    addresses = list(target_addresses)
    analysis = FunctionAnalysis(
        elf_index=0,
        name="f",
        address=0x1000,
        profile=None,
        bb_by_addr={addr: i for i, addr in enumerate(addresses)},
    )
    image = _MemoryImage([(table_base, table_data)])
    analyzer = CrosswalkAnalyzer(image, CoverageData(functions=[]))
    disasm = BBDisasm(
        terminator="indirect_jmp",
        jump_table_base=table_base,
        jump_table_entry_size=entry_size,
        jump_table_relative=relative,
        jump_table_anchor=anchor if relative else None,
        jump_table_entry_signed=signed,
        jump_table_entry_shift=shift,
    )
    return analyzer._resolve_jump_table(analysis, SimpleNamespace(disasm=disasm))


def test_resolve_aarch64_unsigned_byte_table():
    # LLVM ldrb + lsl #2: unsigned entries relative to the adr anchor.
    # The final 0x40 entry resolves outside the function and stops the scan.
    anchor = 0x1200
    data = bytes([4, 0, 0xFF, 0x40])
    targets = [anchor + 0x10, anchor, anchor + (0xFF << 2)]
    assert _resolve_aarch64_table(
        data,
        entry_size=1,
        signed=False,
        shift=2,
        anchor=anchor,
        target_addresses=targets,
    ) == [0, 1, 2]


def test_resolve_aarch64_gcc_signed_compressed_tables():
    anchor = 0x1200
    byte_targets = [anchor + 4, anchor - 4, anchor + 8]
    assert _resolve_aarch64_table(
        struct.pack("<bbb", 1, -1, 2),
        entry_size=1,
        signed=True,
        shift=2,
        anchor=anchor,
        target_addresses=byte_targets,
    ) == [0, 1, 2]

    half_targets = [anchor + 12, anchor - 8, anchor + 4]
    assert _resolve_aarch64_table(
        struct.pack("<hhh", 3, -2, 1),
        entry_size=2,
        signed=True,
        shift=2,
        anchor=anchor,
        target_addresses=half_targets,
    ) == [0, 1, 2]


def test_resolve_aarch64_word_tables():
    anchor = 0x1200
    shifted_targets = [anchor + 40, anchor - 4, anchor + 12]
    assert _resolve_aarch64_table(
        struct.pack("<iii", 10, -1, 3),
        entry_size=4,
        signed=True,
        shift=2,
        anchor=anchor,
        target_addresses=shifted_targets,
    ) == [0, 1, 2]

    unshifted_targets = [anchor - 0x20, anchor + 0x40]
    assert _resolve_aarch64_table(
        struct.pack("<ii", -0x20, 0x40),
        entry_size=4,
        signed=True,
        shift=0,
        anchor=anchor,
        target_addresses=unshifted_targets,
    ) == [0, 1]


def test_resolve_aarch64_absolute_pointer_table():
    first, second = 0x1210, 0x1200
    assert _resolve_aarch64_table(
        struct.pack("<QQQ", first, second, 0xDEADBEEF),
        entry_size=8,
        signed=False,
        shift=0,
        relative=False,
        target_addresses=[first, second],
    ) == [0, 1]


def test_aarch64_jump_table_resolution_and_stats():
    block0 = _aarch64_code(
        "b0000009",  # adrp x9, table
        "91254129",  # add  x9, x9, #0x950  -> 0x2950
        "1000008a",  # adr  x10, anchor     -> 0x1018
        "3868692b",  # ldrb w11, [x9, x8]
        "8b0b094a",  # add  x10, x10, x11, lsl #2
        "d61f0140",  # br   x10
    )
    ret = _aarch64_code("d65f03c0")
    assert len(block0) == 0x18
    func = BBAddrFunction(
        ranges=[
            BBRange(
                base_address=0x1000,
                blocks=[
                    BBEntry(
                        id=0,
                        offset=0,
                        size=len(block0),
                        can_fall_through=False,
                        has_indirect_branch=True,
                    ),
                    BBEntry(id=1, offset=0x18, size=4, has_return=True),
                    BBEntry(id=2, offset=0x20, size=4, has_return=True),
                ],
            )
        ]
    )
    image = _MemoryImage(
        [
            (0x1000, block0 + ret + b"\x00" * 4 + ret),
            # Entries: 0 -> anchor 0x1018 (BB1), 2 -> anchor+8 0x1020 (BB2),
            # 0x40 -> 0x1118 (not a BB, stops the scan).
            (0x2950, bytes([0, 2, 0x40])),
        ],
        bb_addr_map=[func],
        names={0x1000: "switch_fn"},
    )
    analyses, stats = analyze_binary(image, CoverageData(functions=[]))
    assert len(analyses) == 1
    bb0 = analyses[0].bbs[0]
    assert bb0.terminator == "indirect_jmp"
    assert bb0.disasm.jump_table_base == 0x2950
    assert bb0.disasm.jump_table_anchor == 0x1018
    assert bb0.jump_table_targets == [1, 2]
    assert stats.indirect_jumps == 1
    assert stats.jump_tables_resolved == 1
    assert stats.unresolved_jumps == 0
    assert not any("indirect jump" in warning for warning in stats.warnings)


def test_unresolved_indirect_jump_is_counted():
    func = BBAddrFunction(
        ranges=[
            BBRange(
                base_address=0x1000,
                blocks=[
                    BBEntry(
                        id=0,
                        offset=0,
                        size=4,
                        has_indirect_branch=True,
                    )
                ],
            )
        ]
    )
    image = _MemoryImage(
        [(0x1000, _aarch64_code("d61f0000"))],  # br x0
        bb_addr_map=[func],
        names={0x1000: "indirect_fn"},
    )
    analyses, stats = analyze_binary(image, CoverageData(functions=[]))
    assert analyses[0].bbs[0].jump_table_targets == []
    assert stats.indirect_jumps == 1
    assert stats.jump_tables_resolved == 0
    assert stats.unresolved_jumps == 1
    assert any("indirect jump" in warning for warning in stats.warnings)
