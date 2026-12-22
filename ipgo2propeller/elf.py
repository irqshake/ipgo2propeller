"""ELF image analysis: sections, symbols, DWARF line info, BB address map."""

from __future__ import annotations

import bisect
import io
import os
from dataclasses import dataclass
from typing import Iterable, Optional

from elftools.elf.elffile import ELFFile
from elftools.elf.sections import SymbolTableSection

from .bbaddrmap import parse_bb_addr_map
from .model import BBAddrFunction, LineRow


class ElfError(RuntimeError):
    pass


@dataclass(frozen=True)
class Symbol:
    name: str
    address: int
    size: int
    binding: str
    sym_type: str

    @property
    def is_function(self) -> bool:
        return self.sym_type == "STT_FUNC"

    @property
    def is_defined(self) -> bool:
        return self.address != 0 or self.sym_type == "STT_FUNC"


_E_MACHINE_TO_ARCH = {
    "EM_X86_64": "x86_64",
    "EM_AARCH64": "aarch64",
}


class ElfImage:
    """A linked ELF executable/DSO with a ``.llvm_bb_addr_map`` section."""

    def __init__(self, path: str) -> None:
        self.path = path
        with open(path, "rb") as fh:
            self._raw = fh.read()

        try:
            self._elf = ELFFile(io.BytesIO(self._raw))
        except Exception as exc:  # pyelftools raises various errors
            raise ElfError(f"{path}: not a valid ELF file: {exc}") from exc

        self.bits = self._elf.elfclass
        self.address_size = 8 if self.bits == 64 else 4
        machine = self._elf.header["e_machine"]
        self.arch = _E_MACHINE_TO_ARCH.get(machine)
        if self.arch is None:
            raise ElfError(
                f"{path}: unsupported ELF machine {machine!r} "
                "(supported: x86_64, aarch64)"
            )
        self._vaddr_mask = (1 << (8 * self.address_size)) - 1

        self._sections: dict[str, tuple[int, int, int]] = {}
        for section in self._elf.iter_sections():
            name = section.name
            # Keep the first section of a given name (normal in linked ELFs).
            self._sections.setdefault(
                name,
                (int(section["sh_addr"]), int(section["sh_offset"]), int(section["sh_size"])),
            )

        self.symbols: list[Symbol] = []
        self._function_symbols: dict[int, Symbol] = {}
        self._load_symbols()

        self._load_line_table()

        if ".llvm_bb_addr_map" not in self._sections:
            raise ElfError(
                f"{path}: section .llvm_bb_addr_map is missing; build the target "
                "binary with -fbasic-block-address-map (and link with a recent "
                "lld)."
            )
        self.bb_addr_map: list[BBAddrFunction] = parse_bb_addr_map(
            self.section_data(".llvm_bb_addr_map"), self.address_size
        )

        # Sorted flat list of (address, function_index, range_index, bb_index, bb).
        self._bb_entries: list[tuple[int, int, int, int, object]] = []
        for fi, func in enumerate(self.bb_addr_map):
            for ri, bbr in enumerate(func.ranges):
                for bi, bb in enumerate(bbr.blocks):
                    self._bb_entries.append(
                        (bbr.base_address + bb.offset, fi, ri, bi, bb)
                    )
        self._bb_entries.sort(key=lambda item: item[0])
        self._bb_starts = [item[0] for item in self._bb_entries]

    # ------------------------------------------------------------------ #
    # Sections / bytes
    # ------------------------------------------------------------------ #
    def has_section(self, name: str) -> bool:
        return name in self._sections

    def section_info(self, name: str) -> tuple[int, int, int]:
        try:
            return self._sections[name]
        except KeyError as exc:
            raise ElfError(f"{self.path}: missing section {name}") from exc

    def section_data(self, name: str) -> bytes:
        _, offset, size = self.section_info(name)
        return self._raw[offset : offset + size]

    def read_vaddr(self, address: int, size: int) -> bytes:
        """Read ``size`` bytes from the file backing virtual address ``address``."""
        for sec_name, (addr, offset, sec_size) in self._sections.items():
            if addr and sec_size and addr <= address and address + size <= addr + sec_size:
                start = offset + (address - addr)
                return self._raw[start : start + size]
        return b""

    # ------------------------------------------------------------------ #
    # Symbols
    # ------------------------------------------------------------------ #
    def _load_symbols(self) -> None:
        seen: set[tuple[str, int, int]] = set()
        for section in self._elf.iter_sections():
            if not isinstance(section, SymbolTableSection):
                continue
            for sym in section.iter_symbols():
                name = sym.name
                info = sym["st_info"]
                sym_type = info["type"]
                binding = info["bind"]
                address = int(sym["st_value"])
                size = int(sym["st_size"])
                if not name or sym["st_shndx"] == "SHN_UNDEF":
                    continue
                key = (name, address, size)
                if key in seen:
                    continue
                seen.add(key)
                symbol = Symbol(name, address, size, binding, sym_type)
                self.symbols.append(symbol)
                if sym_type == "STT_FUNC":
                    existing = self._function_symbols.get(address)
                    if existing is None or _prefer_symbol(symbol, existing):
                        self._function_symbols[address] = symbol

    def function_symbol_at(self, address: int) -> Optional[Symbol]:
        return self._function_symbols.get(address)

    def symbol_containing(self, address: int, functions_only: bool = False) -> Optional[Symbol]:
        """Return the best symbol whose [address, address+size) contains ``address``."""
        best: Optional[Symbol] = None
        for sym in self.symbols:
            if functions_only and not sym.is_function:
                continue
            if sym.address <= address and (
                sym.size == 0 and sym.address == address
                or sym.address + sym.size > address
            ):
                if best is None or sym.address > best.address or (
                    sym.address == best.address and sym.size > best.size
                ):
                    best = sym
        return best

    def function_name_at(self, address: int) -> Optional[str]:
        sym = self.function_symbol_at(address)
        if sym is not None:
            return sym.name
        sym = self.symbol_containing(address, functions_only=True)
        return sym.name if sym else None

    # ------------------------------------------------------------------ #
    # DWARF line table
    # ------------------------------------------------------------------ #
    def _load_line_table(self) -> None:
        self._line_entries: list[tuple[int, LineRow]] = []
        try:
            dwarf = self._elf.get_dwarf_info()
        except Exception:
            dwarf = None

        if dwarf is not None:
            for cu in dwarf.iter_CUs():
                try:
                    line_program = dwarf.line_program_for_CU(cu)
                except Exception:
                    continue
                if line_program is None:
                    continue
                files = _line_program_files(line_program)
                # DWARF <= 4 file numbers are 1-based, DWARF 5 is 0-based.
                file_base = 0 if int(line_program["version"]) >= 5 else 1
                sequence: list[tuple[int, int, int, int, int, bool]] = []

                def flush_sequence() -> None:
                    if len(sequence) < 1:
                        sequence.clear()
                        return
                    # Each row applies up to the next row's address.  The
                    # final row of a sequence has no extent on its own.
                    for i in range(len(sequence) - 1):
                        addr, file_idx, line, col, disc, is_stmt = sequence[i]
                        end = sequence[i + 1][0]
                        if end <= addr:
                            continue
                        resolved_idx = max(0, file_idx - file_base)
                        file_name = (
                            files[resolved_idx] if resolved_idx < len(files) else ""
                        )
                        row = LineRow(
                            address=addr,
                            sequence_end=end,
                            file=file_name,
                            line=line,
                            column=col,
                            discriminator=disc,
                            is_stmt=is_stmt,
                        )
                        self._line_entries.append((addr, row))
                    sequence.clear()

                for entry in line_program.get_entries():
                    state = entry.state
                    if state is None:
                        continue
                    if state.end_sequence:
                        if sequence:
                            # Close the last real row at the sequence end.
                            last_addr = sequence[-1][0]
                            if state.address > last_addr:
                                sequence.append(
                                    (state.address, 0, 0, 0, 0, False)
                                )
                        flush_sequence()
                        continue
                    sequence.append(
                        (
                            int(state.address),
                            int(state.file),
                            int(state.line),
                            int(state.column),
                            int(getattr(state, "discriminator", 0) or 0),
                            bool(state.is_stmt),
                        )
                    )
                flush_sequence()

        # Sort by address.  Prefer rows that actually carry line information.
        self._line_entries.sort(key=lambda item: (item[0], not item[1].is_stmt))
        self._line_starts = [item[0] for item in self._line_entries]

    def row_for_address(self, address: int) -> Optional[LineRow]:
        """Return the DWARF line row covering ``address`` (or ``None``)."""
        if not self._line_entries:
            return None
        index = bisect.bisect_right(self._line_starts, address) - 1
        # Walk back at most a few entries in case of overlapping CUs.
        for _ in range(4):
            if index < 0:
                return None
            row = self._line_entries[index][1]
            if row.address <= address < row.sequence_end:
                return row
            index -= 1
        return None

    def rows_in_range(self, start: int, end: int) -> list[LineRow]:
        """Return line rows whose start address lies in ``[start, end)``."""
        lo = bisect.bisect_left(self._line_starts, start)
        hi = bisect.bisect_left(self._line_starts, end)
        return [self._line_entries[i][1] for i in range(lo, hi)]

    # ------------------------------------------------------------------ #
    # BB address map helpers
    # ------------------------------------------------------------------ #
    def bb_at(self, address: int) -> Optional[tuple[int, int, int, int, object]]:
        """Return the BB entry containing ``address`` (or ``None``)."""
        if not self._bb_entries:
            return None
        index = bisect.bisect_right(self._bb_starts, address) - 1
        if index < 0:
            return None
        start, fi, ri, bi, bb = self._bb_entries[index]
        if start <= address < start + bb.size:
            return self._bb_entries[index]
        return None

    def bb_exact(self, address: int) -> Optional[tuple[int, int, int, int, object]]:
        """Return the BB entry that starts exactly at ``address``."""
        index = bisect.bisect_left(self._bb_starts, address)
        if index < len(self._bb_entries) and self._bb_entries[index][0] == address:
            return self._bb_entries[index]
        return None

    def iter_bb_functions(self) -> Iterable[tuple[int, BBAddrFunction]]:
        for fi, func in enumerate(self.bb_addr_map):
            yield fi, func


def _prefer_symbol(candidate: Symbol, existing: Symbol) -> bool:
    if existing.binding == "STB_LOCAL" and candidate.binding != "STB_LOCAL":
        return True
    if existing.binding != "STB_LOCAL" and candidate.binding == "STB_LOCAL":
        return False
    return len(candidate.name) < len(existing.name)


def _decode_bytes(value: bytes | str) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _entry_get(entry, key: str, default=None):
    try:
        return entry[key]
    except (KeyError, TypeError, IndexError):
        pass
    try:
        return entry.get(key, default)
    except AttributeError:
        return getattr(entry, key, default)


def _line_program_files(line_program) -> list[str]:
    header = line_program.header
    file_entries = header.get("file_entry", []) or []

    directories: list[str] = []
    if "directories" in header and header["directories"]:
        for entry in header["directories"]:
            if isinstance(entry, (bytes, str)):
                directories.append(_decode_bytes(entry))
            else:
                directories.append(
                    _decode_bytes(_entry_get(entry, "DW_LNCT_path", b""))
                )
    include_dirs = header.get("include_directory", []) or []
    include_dirs = [_decode_bytes(d) for d in include_dirs]
    if not directories:
        directories = include_dirs

    files: list[str] = []
    for entry in file_entries:
        if isinstance(entry, (bytes, str)):
            name = _decode_bytes(entry)
            dir_index = 0
        else:
            name = _decode_bytes(_entry_get(entry, "name", b""))
            dir_index = _entry_get(entry, "dir_index", 0) or 0
        if not name:
            files.append("")
            continue
        if os.path.isabs(name) or (len(name) > 1 and name[1] == ":"):
            files.append(name)
            continue
        if directories:
            # DWARF <= 4 uses dir_index into include_directory (0 = comp dir);
            # DWARF 5 uses directories[dir_index].
            if "directories" in header and header["directories"]:
                if 0 <= dir_index < len(directories):
                    directory = directories[dir_index]
                elif directories:
                    directory = directories[0]
                else:
                    directory = ""
            else:
                directory = directories[dir_index] if dir_index < len(directories) else directories[0]
            files.append(os.path.join(directory, name) if directory else name)
        else:
            files.append(name)
    return files
