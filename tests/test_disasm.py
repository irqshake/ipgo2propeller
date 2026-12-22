"""Tests for basic-block disassembly and terminator classification."""

from __future__ import annotations

from ipgo2propeller.disasm import CallSite, Disassembler


def analyze_x86(code: bytes, address: int = 0x1000):
    return Disassembler("x86_64").analyze(code, address)


def _aarch64(*words: str) -> bytes:
    """Assemble hand-verified AArch64 instruction words (hex, big-endian)."""
    return b"".join(
        int(word.replace(" ", ""), 16).to_bytes(4, "little") for word in words
    )


def test_conditional_branch_then_ret():
    # 1000: test eax, eax ; 1002: je 1006 ; 1004: xor eax, eax ; 1006: ret
    # The block ends at the conditional branch even if bytes for other
    # instructions follow within the buffer.
    result = analyze_x86(bytes.fromhex("85c0740231c0c3"))
    assert result.terminator == "jcc"
    assert result.cond_target == 0x1006
    assert result.jmp_target is None
    assert result.ends_with_branch
    assert not result.ends_with_call
    assert [insn.mnemonic for insn in result.instructions] == ["test", "je"]


def test_unconditional_jump():
    # 2000: jmp 2000 (rel8 = -2)
    result = analyze_x86(bytes.fromhex("ebfe"), address=0x2000)
    assert result.terminator == "jmp"
    assert result.jmp_target == 0x2000
    assert result.cond_target is None
    assert result.ends_with_branch


def test_direct_call_followed_by_ret():
    # 1000: call 100a ; 1005: ret
    result = analyze_x86(bytes.fromhex("e805000000c3"))
    assert result.terminator == "ret"
    assert not result.ends_with_call
    assert result.call_sites == [CallSite(0x1000, 0x1005, 0x100A)]
    assert result.instructions[-1].mnemonic == "ret"


def test_block_ending_in_direct_call():
    # A call whose return address is the end of the block (or the next block).
    result = analyze_x86(bytes.fromhex("e805000000"))
    assert result.terminator == "none"
    assert result.ends_with_call
    assert not result.ends_with_branch
    assert result.call_sites == [CallSite(0x1000, 0x1005, 0x100A)]


def test_indirect_jump_and_call():
    jump = analyze_x86(bytes.fromhex("ffe0"))  # jmp rax
    assert jump.terminator == "indirect_jmp"
    assert jump.jmp_target is None
    assert jump.jump_table_base is None
    assert jump.ends_with_branch

    call = analyze_x86(bytes.fromhex("ffd0"))  # call rax
    assert call.terminator == "none"
    assert call.has_indirect_call
    assert call.call_sites == []
    assert call.ends_with_call


def test_straight_line_block_has_no_terminator():
    # 1000: mov eax, edi ; 1002: add eax, 1
    result = analyze_x86(bytes.fromhex("89f883c001"))
    assert result.terminator == "none"
    assert not result.ends_with_branch
    assert not result.ends_with_call
    assert [insn.mnemonic for insn in result.instructions] == ["mov", "add"]
    assert result.instructions[0].address == 0x1000
    assert result.instructions[1].address == 0x1002


def test_empty_code():
    result = analyze_x86(b"")
    assert result.instructions == []
    assert result.terminator == "none"
    assert result.call_sites == []


def test_aarch64_ret():
    # ret x30 -> 0xd65f03c0, little-endian bytes
    result = Disassembler("aarch64").analyze(bytes.fromhex("c0035fd6"), 0x1000)
    assert result.terminator == "ret"
    assert result.instructions[0].mnemonic == "ret"


def test_fixture_jump_table_detection(fixture_elf):
    # First block of handle_b: lea rcx, [rip+...]; movsxd rax, [rcx+rax*4];
    # add rax, rcx; jmp rax.  The table is an array of 32-bit offsets.
    code = fixture_elf.read_vaddr(0x201990, 24)
    assert len(code) == 24
    result = Disassembler("x86_64").analyze(code, 0x201990)
    assert result.terminator == "indirect_jmp"
    assert result.ends_with_branch
    assert result.jump_table_base == 0x200158
    assert result.jump_table_entry_size == 4
    assert result.jump_table_relative is True


def test_aarch64_llvm_jump_table_detection():
    # adrp x9, table; add x9, x9, #0x950; adr x10, anchor; load; add; br x10
    cases = [
        # (load, add, entry_size, signed, shift)
        ("3868692b", "8b0b094a", 1, False, 2),  # ldrb w11, [x9, x8]
        ("7868792b", "8b0b094a", 2, False, 2),  # ldrh w11, [x9, x8, lsl #1]
        ("b8a8792b", "8b0b014a", 4, True, 0),  # ldrsw x11, [x9, x8, lsl #2]
    ]
    for load, add, entry_size, signed, shift in cases:
        code = _aarch64(
            "b0000009",  # adrp x9, table (0x2000 + 0x950)
            "91254129",  # add  x9, x9, #0x950
            "1000008a",  # adr  x10, anchor (0x1008 + 0x10)
            load,
            add,
            "d61f0140",  # br   x10
        )
        result = Disassembler("aarch64").analyze(code, 0x1000)
        assert result.terminator == "indirect_jmp"
        assert result.jump_table_base == 0x2950
        assert result.jump_table_anchor == 0x1018
        assert result.jump_table_relative is True
        assert result.jump_table_entry_size == entry_size
        assert result.jump_table_entry_signed is signed
        assert result.jump_table_entry_shift == shift


def test_aarch64_gcc_jump_table_detection():
    # adrp x1, table; add x1, x1, #0x848; adr x0, anchor; load; add sxt* #2; br x1
    cases = [
        # (load, add, entry_size)
        ("38604821", "8b218801", 1),  # ldrb w1, [x1, w0, uxtw]; sxtb #2
        ("78605821", "8b21a801", 2),  # ldrh w1, [x1, w0, uxtw #1]; sxth #2
        ("b8605821", "8b21c801", 4),  # ldr  w1, [x1, w0, uxtw #2]; sxtw #2
    ]
    for load, add, entry_size in cases:
        code = _aarch64(
            "b0000001",  # adrp x1, table (0x2000 + 0x848)
            "91212021",  # add  x1, x1, #0x848
            "10000060",  # adr  x0, anchor (0x1008 + 0xc)
            load,
            add,
            "d61f0020",  # br   x1
        )
        result = Disassembler("aarch64").analyze(code, 0x1000)
        assert result.terminator == "indirect_jmp"
        assert result.jump_table_base == 0x2848
        assert result.jump_table_anchor == 0x1014
        assert result.jump_table_relative is True
        assert result.jump_table_entry_size == entry_size
        assert result.jump_table_entry_signed is True
        assert result.jump_table_entry_shift == 2


def test_aarch64_absolute_pointer_jump_table_detection():
    # adrp/add table base; ldr x8, [x9, x10, lsl #3]; br x8
    code = _aarch64("b0000009", "91254129", "f86a7928", "d61f0100")
    result = Disassembler("aarch64").analyze(code, 0x1000)
    assert result.terminator == "indirect_jmp"
    assert result.jump_table_base == 0x2950
    assert result.jump_table_relative is False
    assert result.jump_table_entry_size == 8
    assert result.jump_table_anchor is None


def test_aarch64_indirect_branch_without_jump_table():
    result = Disassembler("aarch64").analyze(_aarch64("d61f0000"), 0x1000)  # br x0
    assert result.terminator == "indirect_jmp"
    assert result.jump_table_base is None
