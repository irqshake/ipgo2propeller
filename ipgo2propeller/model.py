"""Shared data model for profiles, binaries and branch frequencies."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


# ---------------------------------------------------------------------------
# Propeller branch-frequency model
# ---------------------------------------------------------------------------


@dataclass(frozen=True, order=True)
class TakenBranch:
    """A taken branch edge: ``source`` -> ``dest`` executed ``count`` times."""

    source: int
    dest: int
    count: int


@dataclass(frozen=True, order=True)
class NotTakenBranch:
    """A conditional branch at ``address`` that fell through ``count`` times."""

    address: int
    count: int


@dataclass
class BranchFrequencies:
    taken: dict[tuple[int, int], int] = field(default_factory=dict)
    not_taken: dict[int, int] = field(default_factory=dict)

    def add_taken(self, source: int, dest: int, count: int) -> None:
        if count <= 0:
            return
        key = (source, dest)
        self.taken[key] = self.taken.get(key, 0) + count

    def add_not_taken(self, address: int, count: int) -> None:
        if count <= 0:
            return
        self.not_taken[address] = self.not_taken.get(address, 0) + count

    def merge(self, other: "BranchFrequencies") -> None:
        for (source, dest), count in other.taken.items():
            self.add_taken(source, dest, count)
        for address, count in other.not_taken.items():
            self.add_not_taken(address, count)

    def to_sorted(self) -> tuple[list[TakenBranch], list[NotTakenBranch]]:
        taken = [
            TakenBranch(source=s, dest=d, count=c)
            for (s, d), c in sorted(self.taken.items())
            if c > 0
        ]
        not_taken = [
            NotTakenBranch(address=a, count=c)
            for a, c in sorted(self.not_taken.items())
            if c > 0
        ]
        return taken, not_taken


# ---------------------------------------------------------------------------
# ELF / BB address map model
# ---------------------------------------------------------------------------


@dataclass
class BBEntry:
    """One machine basic block from ``.llvm_bb_addr_map``."""

    id: int
    offset: int  # offset relative to the range base address (after decoding)
    size: int
    can_fall_through: bool = False
    has_return: bool = False
    has_tail_call: bool = False
    is_eh_pad: bool = False
    has_indirect_branch: bool = False
    callsite_end_offsets: list[int] = field(default_factory=list)
    hash: int = 0


@dataclass
class BBRange:
    base_address: int
    blocks: list[BBEntry] = field(default_factory=list)


@dataclass
class BBAddrFunction:
    """A function entry in the BB address map (one or more BB ranges)."""

    ranges: list[BBRange] = field(default_factory=list)

    @property
    def address(self) -> int:
        return self.ranges[0].base_address

    def flat_blocks(self) -> list[tuple[int, BBEntry]]:
        """Return ``(address, block)`` for every BB in range order."""
        result: list[tuple[int, BBEntry]] = []
        for bbr in self.ranges:
            for bb in bbr.blocks:
                result.append((bbr.base_address + bb.offset, bb))
        return result


@dataclass
class LineRow:
    """A DWARF line-table row covering ``[address, sequence_end)``."""

    address: int
    sequence_end: int
    file: str
    line: int
    column: int
    discriminator: int
    is_stmt: bool

    @property
    def file_basename(self) -> str:
        return basename_of(self.file)


def basename_of(path: str) -> str:
    """Return the final path component for POSIX or Windows paths."""
    cleaned = path.replace("\\", "/").rstrip("/")
    return cleaned.rsplit("/", 1)[-1]
