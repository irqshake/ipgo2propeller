"""Tests for basic-block disassembly and terminator classification."""

from __future__ import annotations

from ipgo2propeller.disasm import CallSite, Disassembler


def analyze_x86(code: bytes, address: int = 0x1000):
    return Disassembler("x86_64").analyze(code, address)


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
