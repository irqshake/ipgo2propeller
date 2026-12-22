"""Basic-block disassembly and branch/call classification with capstone."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from capstone import (
    CS_ARCH_ARM64,
    CS_ARCH_X86,
    CS_GRP_CALL,
    CS_GRP_JUMP,
    CS_GRP_RET,
    CS_MODE_64,
    CS_MODE_ARM,
    CS_OP_IMM,
    CS_OP_MEM,
    CS_OP_REG,
    Cs,
)

try:  # x86-specific operand constants (always available in capstone builds).
    from capstone.x86_const import X86_OP_MEM, X86_OP_REG, X86_REG_RIP
except ImportError:  # pragma: no cover - non-x86 capstone build
    X86_OP_MEM = CS_OP_MEM
    X86_OP_REG = CS_OP_REG
    X86_REG_RIP = -1


class DisassemblyError(RuntimeError):
    pass


@dataclass
class Instruction:
    address: int
    size: int
    mnemonic: str
    op_str: str
    groups: tuple[int, ...]


@dataclass
class CallSite:
    """A direct call instruction inside a basic block."""

    address: int
    next_address: int
    target: int


@dataclass
class BBDisasm:
    """Disassembly facts for one machine basic block."""

    instructions: list[Instruction] = field(default_factory=list)
    #: One of: "ret", "jmp", "jcc", "indirect_jmp", "indirect_call", "none"
    terminator: str = "none"
    cond_target: Optional[int] = None
    jmp_target: Optional[int] = None
    call_sites: list[CallSite] = field(default_factory=list)
    has_indirect_call: bool = False
    #: True when the last instruction is a (possibly conditional) branch.
    ends_with_branch: bool = False
    #: True when the last instruction is a call.  Its return address is the
    #: block end (or next block start); the call's return edge carries the
    #: flow to that address, so the block itself has no explicit fallthrough.
    ends_with_call: bool = False
    #: Resolved x86-64 PIC jump-table description for ``indirect_jmp`` blocks.
    jump_table_base: Optional[int] = None
    jump_table_entry_size: int = 4
    jump_table_relative: bool = True


def _make_disassembler(arch: str) -> Cs:
    if arch == "x86_64":
        md = Cs(CS_ARCH_X86, CS_MODE_64)
    elif arch == "aarch64":
        md = Cs(CS_ARCH_ARM64, CS_MODE_ARM)
    else:
        raise DisassemblyError(f"unsupported architecture for disassembly: {arch}")
    md.detail = True
    return md


class Disassembler:
    def __init__(self, arch: str) -> None:
        self.arch = arch
        self._md = _make_disassembler(arch)

    def _is_conditional_jump(self, insn) -> bool:
        mnemonic = insn.mnemonic
        if self.arch == "x86_64":
            return mnemonic not in ("jmp", "ljmp")
        if self.arch == "aarch64":
            if mnemonic == "b":
                return False
            if mnemonic.startswith("b.") or mnemonic in ("cbz", "cbnz", "tbz", "tbnz"):
                return True
            return False
        return False

    def _direct_target(self, insn) -> Optional[int]:
        try:
            operands = insn.operands
        except Exception:  # pragma: no cover - capstone detail failure
            return None
        if not operands:
            return None
        op = operands[0]
        if op.type == CS_OP_IMM:
            return int(op.imm) & 0xFFFFFFFFFFFFFFFF
        return None

    def _detect_x86_jump_table(self, insns) -> None:
        """Detect the common ``lea table(%rip); movsxd off(%base,%idx,4); add
        %base; jmp *%reg`` pattern (and the 8-byte absolute variant)."""
        if self.arch != "x86_64":
            return
        rip_leas: dict[int, int] = {}
        for insn_index, insn in enumerate(insns):
            operands = list(getattr(insn, "operands", []) or [])
            mnemonic = insn.mnemonic
            if (
                mnemonic == "lea"
                and len(operands) >= 2
                and operands[0].type == X86_OP_REG
                and operands[1].type == X86_OP_MEM
            ):
                mem = operands[1].mem
                if mem.base == X86_REG_RIP and mem.index == 0:
                    base = insn.address + insn.size + mem.disp
                    rip_leas[operands[0].reg] = base
                continue
            if not mnemonic.startswith("mov"):
                continue
            # A memory load indexed by a register with scale 4 or 8 whose
            # base is a RIP-relative LEA address is a jump table load.
            mem_op = None
            for op in operands:
                if op.type == X86_OP_MEM and op.mem.index != 0:
                    mem_op = op.mem
                    break
            if mem_op is None:
                continue
            if mem_op.base in rip_leas and mem_op.scale in (4, 8):
                table_base = rip_leas[mem_op.base]
                entry_size = mem_op.scale
                if entry_size == 8:
                    self._pending_jump_table = (table_base, 8, False)
                elif entry_size == 4:
                    # Relative 32-bit offsets are added back to the table base.
                    has_add = False
                    for later in insns[insn_index + 1 :]:
                        if later.mnemonic == "add" and len(later.operands) == 2:
                            a, b = later.operands
                            if (
                                a.type == X86_OP_REG
                                and b.type == X86_OP_REG
                                and b.reg == mem_op.base
                            ):
                                has_add = True
                                break
                    if has_add:
                        self._pending_jump_table = (table_base, 4, True)

    def analyze(
        self,
        code: bytes,
        start_address: int,
        arch_address_mask: Optional[int] = None,
    ) -> BBDisasm:
        """Disassemble a BB's bytes and classify its terminator and calls."""
        result = BBDisasm()
        if not code:
            return result
        self._pending_jump_table: Optional[tuple[int, int, bool]] = None
        cap_insns = []

        for insn in self._md.disasm(code, start_address):
            cap_insns.append(insn)
            # AArch64 addresses are already canonical; mask if requested.
            address = insn.address & (arch_address_mask or 0xFFFFFFFFFFFFFFFF)
            groups = tuple(insn.groups)
            result.instructions.append(
                Instruction(
                    address=address,
                    size=insn.size,
                    mnemonic=insn.mnemonic,
                    op_str=insn.op_str,
                    groups=groups,
                )
            )
            next_address = address + insn.size

            if CS_GRP_RET in groups:
                result.terminator = "ret"
                result.ends_with_branch = True
            elif CS_GRP_CALL in groups:
                target = self._direct_target(insn)
                if target is not None:
                    result.call_sites.append(
                        CallSite(
                            address=address,
                            next_address=next_address,
                            target=target,
                        )
                    )
                else:
                    result.has_indirect_call = True
                # A call is not a terminator unless nothing follows it; a
                # trailing call without a branch is handled below.
                result.terminator = "none"
                result.ends_with_branch = False
            elif CS_GRP_JUMP in groups:
                target = self._direct_target(insn)
                if self._is_conditional_jump(insn):
                    result.terminator = "jcc"
                    result.cond_target = target
                    result.ends_with_branch = True
                elif target is not None:
                    result.terminator = "jmp"
                    result.jmp_target = target
                    result.ends_with_branch = True
                else:
                    result.terminator = "indirect_jmp"
                    result.jmp_target = None
                    result.ends_with_branch = True

            # A basic block ends at its first branch or return instruction;
            # any trailing bytes (e.g. alignment padding) are not part of it.
            if result.terminator in ("ret", "jmp", "jcc", "indirect_jmp"):
                break

        if cap_insns and CS_GRP_CALL in cap_insns[-1].groups:
            result.ends_with_call = True

        if result.terminator == "indirect_jmp":
            self._detect_x86_jump_table(cap_insns)
            if self._pending_jump_table is not None:
                base, entry_size, relative = self._pending_jump_table
                result.jump_table_base = base
                result.jump_table_entry_size = entry_size
                result.jump_table_relative = relative

        return result
