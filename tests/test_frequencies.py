"""Tests for BranchFrequencies emission: branches, calls, returns."""

from __future__ import annotations

from types import SimpleNamespace

from ipgo2propeller.crosswalk import ConversionStats, FunctionAnalysis, MachineBB
from ipgo2propeller.disasm import BBDisasm, CallSite
from ipgo2propeller.frequencies import build_branch_frequencies
from ipgo2propeller.model import BBEntry


class _FakeImage:
    """Only what build_branch_frequencies needs from ElfImage."""

    def __init__(self, symbols=None):
        self.symbols = symbols or {}

    def symbol_containing(self, address, functions_only=False):
        return self.symbols.get(address)


def make_bb(
    index: int,
    address: int,
    size: int,
    *,
    terminator: str = "none",
    count: int | None = None,
    taken: int | None = None,
    not_taken: int | None = None,
    can_fall_through: bool = False,
    call_sites=(),
    succ_target: int | None = None,
    succ_target_addr: int | None = None,
    ends_with_call: bool = False,
    has_return: bool = False,
    has_tail_call: bool = False,
    jump_table_targets=(),
) -> MachineBB:
    disasm = BBDisasm(
        instructions=[],
        terminator=terminator,
        call_sites=list(call_sites),
        ends_with_call=ends_with_call,
    )
    entry = BBEntry(
        id=index,
        offset=0,
        size=size,
        can_fall_through=can_fall_through,
        has_return=has_return,
        has_tail_call=has_tail_call,
    )
    bb = MachineBB(index=index, address=address, size=size, entry=entry, disasm=disasm)
    bb.count = count
    bb.taken = taken
    bb.not_taken = not_taken
    bb.succ_target = succ_target
    bb.succ_target_addr = succ_target_addr
    bb.call_counts = {call.address: (count or 0) for call in call_sites}
    bb.jump_table_targets = list(jump_table_targets)
    return bb


def make_function(elf_index: int, name: str, address: int, bbs: list[MachineBB]) -> FunctionAnalysis:
    analysis = FunctionAnalysis(
        elf_index=elf_index,
        name=name,
        address=address,
        profile=None,
        bbs=bbs,
        bb_by_addr={bb.address: bb.index for bb in bbs},
        entry_index=0,
    )
    return analysis


def test_jcc_and_jmp_edges():
    fn = make_function(
        0,
        "f",
        0x1000,
        [
            make_bb(
                0,
                0x1000,
                2,
                terminator="jcc",
                count=100,
                taken=70,
                not_taken=30,
                succ_target_addr=0x1020,
            ),
            make_bb(
                1,
                0x1010,
                2,
                terminator="jmp",
                count=40,
                succ_target_addr=0x1030,
            ),
        ],
    )
    stats = ConversionStats()
    freqs = build_branch_frequencies([fn], _FakeImage(), stats)
    assert freqs.taken == {(0x1000, 0x1020): 70, (0x1010, 0x1030): 40}
    assert freqs.not_taken == {0x1000: 30}


def test_call_and_single_ret_return_edge():
    caller = make_function(
        0,
        "caller",
        0x1000,
        [
            make_bb(
                0,
                0x1000,
                5,
                terminator="none",
                count=10,
                can_fall_through=True,
                ends_with_call=True,
                call_sites=[CallSite(0x1000, 0x1005, 0x2000)],
            ),
            make_bb(1, 0x1005, 1, terminator="ret", count=10, has_return=True),
        ],
    )
    callee = make_function(
        1,
        "callee",
        0x2000,
        [make_bb(0, 0x2000, 1, terminator="ret", count=10, has_return=True)],
    )
    stats = ConversionStats()
    freqs = build_branch_frequencies([caller, callee], _FakeImage(), stats)

    assert freqs.taken == {(0x1000, 0x2000): 10, (0x2000, 0x1005): 10}
    assert freqs.not_taken == {}
    assert stats.calls_direct == 1
    assert stats.calls_with_count == 1
    assert stats.calls_to_internal == 1
    assert stats.calls_to_external == 0
    assert stats.returns_synthesized == 1
    assert stats.returns_skipped_noreturn == 0


def test_returns_apportioned_across_multiple_ret_blocks():
    caller = make_function(
        0,
        "caller",
        0x1000,
        [
            make_bb(
                0,
                0x1000,
                5,
                count=10,
                can_fall_through=True,
                ends_with_call=True,
                call_sites=[CallSite(0x1000, 0x1005, 0x2000)],
            ),
            make_bb(1, 0x1005, 1, terminator="ret", count=10, has_return=True),
        ],
    )
    callee = make_function(
        1,
        "callee",
        0x2000,
        [
            make_bb(0, 0x2000, 1, terminator="ret", count=3, has_return=True),
            make_bb(1, 0x2010, 1, terminator="ret", count=7, has_return=True),
        ],
    )
    stats = ConversionStats()
    freqs = build_branch_frequencies([caller, callee], _FakeImage(), stats)
    assert freqs.taken == {
        (0x1000, 0x2000): 10,
        (0x2000, 0x1005): 3,
        (0x2010, 0x1005): 7,
    }
    assert stats.returns_synthesized == 2


def test_noreturn_external_call_gets_no_return_edge():
    caller = make_function(
        0,
        "caller",
        0x1000,
        [
            make_bb(
                0,
                0x1000,
                5,
                count=7,
                can_fall_through=True,
                ends_with_call=True,
                call_sites=[CallSite(0x1000, 0x1005, 0x9000)],
            ),
            make_bb(1, 0x1005, 1, terminator="ret", count=0, has_return=True),
        ],
    )
    image = _FakeImage({0x9000: SimpleNamespace(name="abort@GLIBC_2.2.5")})
    stats = ConversionStats()
    freqs = build_branch_frequencies([caller], image, stats)
    assert freqs.taken == {(0x1000, 0x9000): 7}
    assert stats.calls_to_external == 1
    assert stats.returns_synthesized == 0
    assert stats.returns_skipped_noreturn == 1


def test_external_returning_callee_uses_entry_as_return_source():
    caller = make_function(
        0,
        "caller",
        0x1000,
        [
            make_bb(
                0,
                0x1000,
                5,
                count=4,
                can_fall_through=True,
                ends_with_call=True,
                call_sites=[CallSite(0x1000, 0x1005, 0x9000)],
            ),
            make_bb(1, 0x1005, 1, terminator="ret", count=4, has_return=True),
        ],
    )
    image = _FakeImage({0x9000: SimpleNamespace(name="puts@GLIBC_2.2.5")})
    stats = ConversionStats()
    freqs = build_branch_frequencies([caller], image, stats)
    assert freqs.taken == {(0x1000, 0x9000): 4, (0x9000, 0x1005): 4}
    assert stats.returns_synthesized == 1
    assert stats.returns_skipped_noreturn == 0


def test_call_to_zero_return_block_is_skipped():
    caller = make_function(
        0,
        "caller",
        0x1000,
        [
            make_bb(
                0,
                0x1000,
                5,
                count=3,
                can_fall_through=True,
                ends_with_call=True,
                call_sites=[CallSite(0x1000, 0x1005, 0x2000)],
            ),
            # The instruction after the call is never executed in the profile.
            make_bb(1, 0x1005, 1, terminator="ret", count=0, has_return=True),
        ],
    )
    callee = make_function(
        1,
        "callee",
        0x2000,
        [make_bb(0, 0x2000, 1, terminator="ret", count=3, has_return=True)],
    )
    stats = ConversionStats()
    freqs = build_branch_frequencies([caller, callee], _FakeImage(), stats)
    assert freqs.taken == {(0x1000, 0x2000): 3}
    assert stats.returns_synthesized == 0
    assert stats.returns_skipped_noreturn == 1


def test_jump_table_allocates_taken_edges():
    fn = make_function(
        0,
        "dispatch",
        0x1000,
        [
            make_bb(
                0,
                0x1000,
                4,
                terminator="indirect_jmp",
                count=10,
                jump_table_targets=[1, 2],
            ),
            make_bb(1, 0x1010, 1, terminator="ret", count=3, has_return=True),
            make_bb(2, 0x1020, 1, terminator="ret", count=7, has_return=True),
        ],
    )
    stats = ConversionStats()
    freqs = build_branch_frequencies([fn], _FakeImage(), stats)
    assert freqs.taken == {(0x1000, 0x1010): 3, (0x1000, 0x1020): 7}
