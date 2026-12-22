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

try:  # ARM64 operand/shift constants.
    from capstone.arm64_const import (
        ARM64_EXT_SXTB,
        ARM64_EXT_SXTH,
        ARM64_EXT_SXTW,
        ARM64_EXT_SXTX,
        ARM64_EXT_UXTB,
        ARM64_EXT_UXTH,
        ARM64_EXT_UXTW,
        ARM64_EXT_UXTX,
        ARM64_OP_IMM as ARM64_OP_IMM_CS,
        ARM64_OP_MEM as ARM64_OP_MEM_CS,
        ARM64_OP_REG as ARM64_OP_REG_CS,
        ARM64_SFT_LSL,
    )
except ImportError:  # pragma: no cover - non-ARM64 capstone build
    ARM64_OP_REG_CS = CS_OP_REG
    ARM64_OP_IMM_CS = CS_OP_IMM
    ARM64_OP_MEM_CS = CS_OP_MEM
    ARM64_SFT_LSL = 1
    ARM64_EXT_SXTB = 5
    ARM64_EXT_SXTH = 6
    ARM64_EXT_SXTW = 7
    ARM64_EXT_SXTX = 8
    ARM64_EXT_UXTB = 1
    ARM64_EXT_UXTH = 2
    ARM64_EXT_UXTW = 3
    ARM64_EXT_UXTX = 4

_ARM64_SIGNED_EXT = frozenset(
    (ARM64_EXT_SXTB, ARM64_EXT_SXTH, ARM64_EXT_SXTW, ARM64_EXT_SXTX)
)
_ARM64_UNSIGNED_EXT = frozenset(
    (ARM64_EXT_UXTB, ARM64_EXT_UXTH, ARM64_EXT_UXTW, ARM64_EXT_UXTX)
)
_ARM64_TABLE_LOAD_MNEMONICS = frozenset(
    ("ldr", "ldrb", "ldrh", "ldrsw", "ldrsb", "ldrsh")
)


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


@dataclass(frozen=True)
class _JumpTableSpec:
    """Internal description of a detected jump table."""

    base: int
    entry_size: int = 4
    relative: bool = True
    anchor: Optional[int] = None
    entry_signed: bool = True
    entry_shift: int = 0


@dataclass(frozen=True)
class _LoadedEntry:
    """A table entry value loaded by an AArch64 dispatch sequence."""

    base: int
    entry_size: int
    signed: bool
    dest_width: int


def _aarch64_load_info(
    mnemonic: str, dest_name: str
) -> Optional[tuple[int, bool, int]]:
    """Return ``(entry_size, signed, dest_width)`` for a table-load opcode."""
    if mnemonic == "ldrb":
        return 1, False, 32
    if mnemonic == "ldrsb":
        return 1, True, 32
    if mnemonic == "ldrh":
        return 2, False, 32
    if mnemonic == "ldrsh":
        return 2, True, 32
    if mnemonic == "ldrsw":
        return 4, True, 64
    if mnemonic == "ldr":
        if dest_name.startswith("x"):
            return 8, False, 64
        if dest_name.startswith("w"):
            return 4, False, 32
    return None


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
    #: Resolved jump-table description for ``indirect_jmp`` blocks.  For a
    #: relative table the target is ``anchor + (entry << shift)``, where
    #: ``anchor`` defaults to the table base and ``entry`` is sign- or
    #: zero-extended according to ``jump_table_entry_signed``.
    jump_table_base: Optional[int] = None
    jump_table_entry_size: int = 4
    jump_table_relative: bool = True
    jump_table_anchor: Optional[int] = None
    jump_table_entry_signed: bool = True
    jump_table_entry_shift: int = 0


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
                    self._pending_jump_table = _JumpTableSpec(
                        base=table_base,
                        entry_size=8,
                        relative=False,
                        entry_signed=False,
                    )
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
                        self._pending_jump_table = _JumpTableSpec(
                            base=table_base,
                            entry_size=4,
                            relative=True,
                            entry_signed=True,
                        )

    def _aarch64_reg_name(self, reg: int) -> str:
        return self._md.reg_name(reg) or f"reg{reg}"

    @staticmethod
    def _canonical_aarch64_reg(name: str) -> str:
        """Map W/X aliases of an AArch64 GPR to one canonical name."""
        if name.startswith("w") and name[1:].isdigit():
            return "x" + name[1:]
        if name == "wzr":
            return "xzr"
        if name == "wsp":
            return "sp"
        return name

    def _canonical_reg_from_id(self, reg: int) -> str:
        return self._canonical_aarch64_reg(self._aarch64_reg_name(reg))

    def _detect_aarch64_jump_table(self, insns) -> None:
        """Detect the common AArch64 compiler switch-dispatch sequences.

        LLVM emits tables relative to an ``adr`` anchor, optionally compressed
        to unsigned byte/halfword entries::

            adrp x9, table
            add  x9, x9, :lo12:table
            adr  x10, anchor
            ldrb w11, [x9, x8]             ; or ldrh/ldrsw with scaled index
            add  x10, x10, x11, lsl #2
            br   x10

        GCC emits an ``adr`` anchor and either compressed tables (signed
        byte/halfword entries extended by ``sxtb``/``sxth`` on the final
        ``add``, always shifted by 2) or 32-bit signed entries loaded with
        ``ldr wN`` and extended with ``sxtw #2``.  Absolute pointer tables
        (``ldr xN, [table, index, lsl #3]`` followed by ``br xN``) are also
        recognized.
        """
        if self.arch != "aarch64":
            return
        mask = 0xFFFFFFFFFFFFFFFF
        addr_values: dict[str, int] = {}
        loaded: dict[str, _LoadedEntry] = {}
        targets: dict[str, _JumpTableSpec] = {}

        for insn in insns:
            mnemonic = insn.mnemonic
            try:
                operands = list(getattr(insn, "operands", []) or [])
            except Exception:
                operands = []
            try:
                _, written = insn.regs_access()
            except Exception:  # pragma: no cover - capstone detail failure
                written = ()
            written_regs = {
                self._canonical_reg_from_id(reg) for reg in written
            }

            next_addr: dict[str, int] = {}
            next_loaded: dict[str, _LoadedEntry] = {}
            next_targets: dict[str, _JumpTableSpec] = {}

            if mnemonic in ("adrp", "adr") and len(operands) >= 2:
                if (
                    operands[0].type == ARM64_OP_REG_CS
                    and operands[1].type == ARM64_OP_IMM_CS
                ):
                    dest = self._canonical_reg_from_id(operands[0].reg)
                    next_addr[dest] = int(operands[1].imm) & mask

            elif mnemonic == "add" and len(operands) >= 3:
                if (
                    operands[0].type == ARM64_OP_REG_CS
                    and operands[1].type == ARM64_OP_REG_CS
                ):
                    dest = self._canonical_reg_from_id(operands[0].reg)
                    src1 = self._canonical_reg_from_id(operands[1].reg)
                    if operands[2].type == ARM64_OP_IMM_CS:
                        if src1 in addr_values:
                            value = (
                                addr_values[src1] + int(operands[2].imm)
                            ) & mask
                            next_addr[dest] = value
                    elif operands[2].type == ARM64_OP_REG_CS:
                        src2 = self._canonical_reg_from_id(operands[2].reg)
                        ext = int(getattr(operands[2], "ext", 0) or 0)
                        shift = 0
                        op_shift = getattr(operands[2], "shift", None)
                        if (
                            op_shift is not None
                            and int(getattr(op_shift, "type", 0))
                            == ARM64_SFT_LSL
                        ):
                            shift = int(op_shift.value)
                        if src2 in loaded and src1 in addr_values:
                            entry = loaded[src2]
                            signed = entry.signed
                            if ext in _ARM64_SIGNED_EXT:
                                signed = True
                            elif ext in _ARM64_UNSIGNED_EXT:
                                signed = False
                            next_targets[dest] = _JumpTableSpec(
                                base=entry.base,
                                entry_size=entry.entry_size,
                                relative=True,
                                anchor=addr_values[src1],
                                entry_signed=signed,
                                entry_shift=shift,
                            )

            elif mnemonic == "mov" and len(operands) >= 2:
                if (
                    operands[0].type == ARM64_OP_REG_CS
                    and operands[1].type == ARM64_OP_REG_CS
                ):
                    dest = self._canonical_reg_from_id(operands[0].reg)
                    src = self._canonical_reg_from_id(operands[1].reg)
                    if src in addr_values:
                        next_addr[dest] = addr_values[src]
                    if src in loaded:
                        next_loaded[dest] = loaded[src]
                    if src in targets:
                        next_targets[dest] = targets[src]

            elif (
                mnemonic in _ARM64_TABLE_LOAD_MNEMONICS
                and len(operands) >= 2
            ):
                if (
                    operands[0].type == ARM64_OP_REG_CS
                    and operands[1].type == ARM64_OP_MEM_CS
                ):
                    mem = operands[1].mem
                    # A table lookup is indexed by the switch value.
                    if mem.index != 0:
                        dest = self._canonical_reg_from_id(operands[0].reg)
                        base_reg = self._canonical_reg_from_id(mem.base)
                        table_base = addr_values.get(base_reg)
                        if table_base is not None:
                            table_base = (
                                table_base + int(mem.disp)
                            ) & mask
                            dest_raw = self._aarch64_reg_name(operands[0].reg)
                            info = _aarch64_load_info(mnemonic, dest_raw)
                            if info is not None:
                                size, load_signed, width = info
                                next_loaded[dest] = _LoadedEntry(
                                    base=table_base,
                                    entry_size=size,
                                    signed=load_signed,
                                    dest_width=width,
                                )
                                if size == 8 and width == 64:
                                    # Absolute pointer table:
                                    # ldr xN, [base, index, lsl #3]; br xN.
                                    next_targets[dest] = _JumpTableSpec(
                                        base=table_base,
                                        entry_size=8,
                                        relative=False,
                                        anchor=None,
                                        entry_signed=False,
                                        entry_shift=0,
                                    )

            elif mnemonic in ("br", "braa", "brab") and operands:
                if operands[0].type == ARM64_OP_REG_CS:
                    target_reg = self._canonical_reg_from_id(
                        operands[0].reg
                    )
                    spec = targets.get(target_reg)
                    if spec is not None:
                        self._pending_jump_table = spec

            for reg in written_regs:
                addr_values.pop(reg, None)
                loaded.pop(reg, None)
                targets.pop(reg, None)
            addr_values.update(next_addr)
            loaded.update(next_loaded)
            targets.update(next_targets)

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
        self._pending_jump_table: Optional[_JumpTableSpec] = None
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
            if self.arch == "x86_64":
                self._detect_x86_jump_table(cap_insns)
            elif self.arch == "aarch64":
                self._detect_aarch64_jump_table(cap_insns)
            spec = self._pending_jump_table
            if spec is not None:
                result.jump_table_base = spec.base
                result.jump_table_entry_size = spec.entry_size
                result.jump_table_relative = spec.relative
                result.jump_table_anchor = spec.anchor
                result.jump_table_entry_signed = spec.entry_signed
                result.jump_table_entry_shift = spec.entry_shift

        return result
