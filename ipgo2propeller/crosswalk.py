"""Crosswalk compiler-space i-PGO counters onto machine basic blocks.

The mapping uses three reinforcing sources of evidence:

1. **Source locations.**  DWARF line-table rows (file/line/column/discriminator,
   with ``-fdebug-info-for-profiling``) on the target ELF are matched against
   the coverage regions/branches that ``llvm-cov export`` derives from the
   instrumented profile.  A machine BB maps to the innermost profile region
   covering one of its instructions.
2. **Branch outcome ratios.**  A source-level conditional branch provides the
   true/false outcome counts of the corresponding machine conditional jump.
   One source branch can correspond to several machine jumps (for example a
   rotated loop test); its outcome distribution is then applied to each jump.
3. **Flow conservation.**  Block counts are computed by propagating edge weights
   through the machine CFG from the function entry count, so every arithmetic
   and branch edge is balanced the way Propeller expects (it infers x86
   fallthrough weights as ``incoming - outgoing_taken``).  Direct source-region
   counts are used as soft evidence: to pick the taken-target orientation of
   conditional jumps and to resolve unreachable regions, while allowing flow
   conservation to correct blocks whose source region was merged, split or
   rotated by the optimizer.

Taken together this yields balanced static branch frequencies without hardware
LBR samples.
"""

from __future__ import annotations

import re
import struct
from dataclasses import dataclass, field
from typing import Optional

from .coverage import CoverageData, ProfileBranch, ProfileFunction, ProfileRegion
from .disasm import BBDisasm, CallSite, Disassembler
from .elf import ElfImage
from .model import BBEntry, LineRow, basename_of

_UNIQ_SUFFIX_RE = re.compile(r"\.__uniq\.\d+$")


# ---------------------------------------------------------------------------
# Small integer helpers
# ---------------------------------------------------------------------------


def _hamilton(total: int, weights: list[int]) -> list[int]:
    """Apportion ``total`` proportionally to ``weights`` (largest remainder)."""
    if not weights:
        return []
    weight_sum = sum(weights)
    if total <= 0 or weight_sum <= 0:
        return [0] * len(weights)
    bases: list[int] = []
    allocated = 0
    # Integer arithmetic avoids precision loss for 64-bit counts.
    remainders: list[tuple[int, int, int]] = []
    for i, weight in enumerate(weights):
        base, remainder = divmod(total * weight, weight_sum)
        bases.append(base)
        allocated += base
        remainders.append((remainder, weight, i))
    remaining = total - allocated
    # Largest remainder wins; ties go to the larger weight, then lower index.
    remainders.sort(key=lambda item: (-item[0], -item[1], item[2]))
    for k in range(max(0, remaining)):
        bases[remainders[k % len(remainders)][2]] += 1
    return bases


def _round_fraction(count: int, numerator: int, denominator: int) -> int:
    if count <= 0 or denominator <= 0:
        return 0
    value = (count * numerator + denominator // 2) // denominator
    return max(0, min(count, value))


# ---------------------------------------------------------------------------
# Analysis data structures
# ---------------------------------------------------------------------------


@dataclass
class MachineBB:
    index: int
    address: int
    size: int
    entry: BBEntry
    disasm: BBDisasm
    start_row: Optional[LineRow] = None
    branch_row: Optional[LineRow] = None

    #: Count suggested by source-location matching, before flow conservation.
    direct_count: Optional[int] = None
    direct_source: str = "unknown"
    #: False when the matched source region is the enclosing function body or
    #: another coarse ancestor region (i.e. weak evidence).
    direct_trusted: bool = False

    #: Final execution count and how it was obtained.
    count: Optional[int] = None
    count_source: str = "unknown"

    #: Index into ``ProfileFunction.branches`` for conditional jumps.
    branch_index: Optional[int] = None
    #: True/false outcome counts for this jump (source orientation).
    true_side: Optional[int] = None
    false_side: Optional[int] = None
    #: Whether the jump's taken target is the source-level "true" successor.
    target_is_true: Optional[bool] = None
    taken: Optional[int] = None
    not_taken: Optional[int] = None

    #: Internal CFG successors (indices into FunctionAnalysis.bbs).
    succ_target: Optional[int] = None
    succ_fallthrough: Optional[int] = None
    #: Raw target address (also set for jumps leaving the function).
    succ_target_addr: Optional[int] = None
    #: Internal basic blocks reachable through a resolved jump table.
    jump_table_targets: list[int] = field(default_factory=list)

    #: Execution count of each direct call instruction in this BB.
    call_counts: dict[int, int] = field(default_factory=dict)

    @property
    def terminator(self) -> str:
        return self.disasm.terminator

    @property
    def is_conditional_jump(self) -> bool:
        return self.disasm.terminator == "jcc"

    def taken_edge_address(self) -> int:
        """Address reported as the branch source for taken edges."""
        if self.disasm.instructions:
            return self.disasm.instructions[-1].address
        return self.address


@dataclass
class FunctionAnalysis:
    elf_index: int
    name: str
    address: int
    profile: Optional[ProfileFunction]
    bbs: list[MachineBB] = field(default_factory=list)
    bb_by_addr: dict[int, int] = field(default_factory=dict)
    #: ``(source_bb_index, edge_kind)`` for each BB, built from the CFG.
    preds: list[list[tuple[int, str]]] = field(default_factory=list)
    #: Indices of BBs reachable from the entry block.
    reachable: list[bool] = field(default_factory=list)
    entry_index: int = 0
    #: Source branch index -> machine jump BB indices sharing it.
    branch_groups: dict[int, list[int]] = field(default_factory=dict)
    #: Indices of jcc BBs whose orientation the solver had to search.
    searched_orientations: int = 0
    orientation_residual: Optional[float] = None

    def picked_branch(self, bb_index: int) -> Optional[ProfileBranch]:
        bb = self.bbs[bb_index]
        if self.profile is None or bb.branch_index is None:
            return None
        return self.profile.branches[bb.branch_index]


@dataclass
class ConversionStats:
    functions_in_binary: int = 0
    functions_matched: int = 0
    functions_unmatched: list[str] = field(default_factory=list)
    profile_functions_unused: int = 0

    bbs_total: int = 0
    bbs_entry: int = 0
    bbs_region: int = 0
    bbs_branch: int = 0
    bbs_flow: int = 0
    bbs_unknown: int = 0

    branches_total: int = 0
    branches_matched: int = 0
    branches_unmatched: int = 0
    branches_reused_source: int = 0  # extra machine jumps sharing a source branch
    branches_orientation_searched: int = 0
    branches_orientation_defaulted: int = 0

    calls_direct: int = 0
    calls_with_count: int = 0
    calls_without_count: int = 0
    calls_to_internal: int = 0
    calls_to_external: int = 0
    returns_synthesized: int = 0
    returns_skipped_noreturn: int = 0

    tail_calls: int = 0
    indirect_jumps: int = 0
    jump_tables_resolved: int = 0
    unresolved_jumps: int = 0

    warnings: list[str] = field(default_factory=list)

    def warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)


# ---------------------------------------------------------------------------
# Function-name matching
# ---------------------------------------------------------------------------


def _strip_uniq(name: str) -> str:
    return _UNIQ_SUFFIX_RE.sub("", name)


def _coverage_name_candidates(raw: str) -> list[str]:
    candidates = [raw]
    # Local-linkage functions appear as "<filename>:<mangled name>".
    if ":" in raw:
        suffix = raw.rsplit(":", 1)[1]
        if suffix and suffix not in candidates:
            candidates.append(suffix)
    # Also try names with the __uniq.<hash> suffix removed.
    for base in list(candidates):
        stripped = _strip_uniq(base)
        if stripped not in candidates:
            candidates.append(stripped)
    return candidates


def match_profile_functions(
    image: ElfImage, coverage: CoverageData, stats: ConversionStats
) -> dict[int, ProfileFunction]:
    """Match ELF BB-address-map functions to coverage-profile functions."""
    elf_functions: list[tuple[int, str, str]] = []
    for fi, func in enumerate(image.bb_addr_map):
        name = image.function_name_at(func.address) or f"sub_{func.address:x}"
        row = image.row_for_address(func.address)
        file_base = row.file_basename.lower() if row else ""
        elf_functions.append((fi, name, file_base))

    exact: dict[str, list[int]] = {}
    stripped: dict[str, list[int]] = {}
    for fi, name, _ in elf_functions:
        exact.setdefault(name, []).append(fi)
        stripped.setdefault(_strip_uniq(name), []).append(fi)

    matched: dict[int, ProfileFunction] = {}
    used_profile: set[int] = set()

    def pick(candidates: list[int], pf: ProfileFunction) -> Optional[int]:
        candidates = [fi for fi in candidates if fi not in matched]
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]
        want_file = pf.primary_file_basename.lower()
        with_file = [
            fi for fi in candidates if want_file and elf_functions[fi][2] == want_file
        ]
        if len(with_file) == 1:
            return with_file[0]
        return (with_file or candidates)[0]

    for pi, pf in enumerate(coverage.functions):
        chosen: Optional[int] = None
        for cand in _coverage_name_candidates(pf.name):
            if cand in exact:
                chosen = pick(exact[cand], pf)
                if chosen is not None:
                    break
        if chosen is None:
            for cand in _coverage_name_candidates(pf.name):
                base = _strip_uniq(cand)
                if base in stripped:
                    chosen = pick(stripped[base], pf)
                    if chosen is not None:
                        break
        if chosen is not None:
            matched[chosen] = pf
            used_profile.add(pi)

    stats.profile_functions_unused = len(coverage.functions) - len(used_profile)
    return matched


# ---------------------------------------------------------------------------
# Per-function analysis
# ---------------------------------------------------------------------------


class CrosswalkAnalyzer:
    def __init__(
        self,
        image: ElfImage,
        coverage: CoverageData,
        *,
        max_exhaustive_jumps: int = 10,
        max_descent_passes: int = 12,
    ) -> None:
        self.image = image
        self.coverage = coverage
        self.disassembler = Disassembler(image.arch)
        self.max_exhaustive_jumps = max_exhaustive_jumps
        self.max_descent_passes = max_descent_passes
        self.stats = ConversionStats()

    # -- row / region helpers ------------------------------------------- #
    def _row_for_instruction(
        self, address: int, bb_start: int, bb_end: int, *, prefer_last: bool
    ) -> Optional[LineRow]:
        row = self.image.row_for_address(address)
        if row is not None and row.line > 0:
            return row
        rows = [r for r in self.image.rows_in_range(bb_start, bb_end) if r.line > 0]
        if rows:
            return rows[-1] if prefer_last else rows[0]
        return row

    @staticmethod
    def _function_body_region(profile: ProfileFunction) -> Optional[ProfileRegion]:
        code_regions = [r for r in profile.regions if r.kind == 0]
        if not code_regions:
            return None
        return max(
            code_regions,
            key=lambda r: (r.line_span, r.col_span, -r.line_start, -r.col_start),
        )

    def _find_region_for_bb(
        self, profile: ProfileFunction, bb: MachineBB
    ) -> Optional[ProfileRegion]:
        """Innermost code region containing any instruction of ``bb``."""
        rows: list[LineRow] = []
        seen: set[tuple[int, int, int]] = set()

        def add(row: Optional[LineRow]) -> None:
            if row is None or row.line <= 0:
                return
            key = (row.line, row.column, row.discriminator)
            if key not in seen:
                seen.add(key)
                rows.append(row)

        add(bb.start_row)
        for row in self.image.rows_in_range(bb.address, bb.address + bb.size):
            add(row)
        for row in rows:
            region = profile.innermost_region(row.line, row.column, code_only=True)
            if region is not None:
                return region
        # Second pass: allow non-code regions (branch/expansion) as a fallback.
        for row in rows:
            region = profile.innermost_region(row.line, row.column, code_only=False)
            if region is not None:
                return region
        return None

    # -- main entry point ----------------------------------------------- #
    def analyze(self) -> list[FunctionAnalysis]:
        image = self.image
        matched = match_profile_functions(image, self.coverage, self.stats)
        self.stats.functions_in_binary = len(image.bb_addr_map)
        self.stats.functions_matched = len(matched)

        analyses: list[FunctionAnalysis] = []
        for fi, func in enumerate(image.bb_addr_map):
            name = image.function_name_at(func.address) or f"sub_{func.address:x}"
            profile = matched.get(fi)
            if profile is None:
                self.stats.functions_unmatched.append(name)
                self.stats.warn(
                    f"function {name} @ {func.address:#x} has no matching "
                    "profile function"
                )
            analysis = FunctionAnalysis(
                elf_index=fi,
                name=name,
                address=func.address,
                profile=profile,
            )
            self._build_bbs(analysis, func)
            if profile is not None:
                self._seed_direct_counts(analysis)
                self._solve_function(analysis)
            analyses.append(analysis)

        # Account for BB-level stats after solving everything.
        for analysis in analyses:
            for bb in analysis.bbs:
                self.stats.bbs_total += 1
                if bb.count is None:
                    self.stats.bbs_unknown += 1
                elif bb.count_source == "entry":
                    self.stats.bbs_entry += 1
                elif bb.count_source in ("region", "region-fallback"):
                    self.stats.bbs_region += 1
                elif bb.count_source == "branch":
                    self.stats.bbs_branch += 1
                elif bb.count_source == "flow":
                    self.stats.bbs_flow += 1
                else:
                    self.stats.bbs_unknown += 1
                if bb.count is None and analysis.profile is not None:
                    self.stats.warn(
                        f"could not infer execution count for BB at "
                        f"{bb.address:#x} in {analysis.name}"
                    )
                if bb.entry.has_tail_call:
                    self.stats.tail_calls += 1
                if bb.terminator == "jcc":
                    self.stats.branches_total += 1
                    if bb.branch_index is not None:
                        self.stats.branches_matched += 1
                        if bb.target_is_true is None and bb.count is not None:
                            self.stats.branches_orientation_defaulted += 1
                    else:
                        self.stats.branches_unmatched += 1
                elif bb.terminator == "indirect_jmp":
                    self.stats.indirect_jumps += 1
                    if bb.jump_table_targets:
                        self.stats.jump_tables_resolved += 1
                    else:
                        self.stats.unresolved_jumps += 1
                        self.stats.warn(
                            f"indirect jump (e.g. jump table) at {bb.address:#x} in "
                            f"{analysis.name} is not resolved to concrete edges"
                        )
        return analyses

    # -- BB construction ------------------------------------------------ #
    def _resolve_jump_table(
        self, analysis: FunctionAnalysis, bb: MachineBB
    ) -> list[int]:
        """Read a detected jump table and return target BB indices.

        Supports relative tables (x86-64 signed 4-byte offsets and the
        AArch64 1/2/4-byte signed or unsigned offsets scaled by ``shift`` and
        based at ``anchor``) as well as absolute 4/8-byte pointer tables.
        """
        disasm = bb.disasm
        base = disasm.jump_table_base
        if base is None:
            return []
        entry_size = disasm.jump_table_entry_size
        if entry_size not in (1, 2, 4, 8):
            return []
        relative = disasm.jump_table_relative
        anchor = disasm.jump_table_anchor
        if anchor is None:
            anchor = base
        signed = disasm.jump_table_entry_signed
        shift = disasm.jump_table_entry_shift
        if relative:
            formats = {
                (1, True): "<b",
                (1, False): "<B",
                (2, True): "<h",
                (2, False): "<H",
                (4, True): "<i",
                (4, False): "<I",
                (8, True): "<q",
                (8, False): "<Q",
            }
            fmt = formats[(entry_size, signed)]
        elif entry_size in (4, 8):
            fmt = "<I" if entry_size == 4 else "<Q"
        else:
            return []
        mask = (1 << (8 * self.image.address_size)) - 1
        targets: list[int] = []
        seen_counts: dict[int, int] = {}
        # Bound the scan so a missing terminator cannot run away.
        for index in range(4096):
            raw = self.image.read_vaddr(base + index * entry_size, entry_size)
            if len(raw) < entry_size:
                break
            (value,) = struct.unpack(fmt, raw)
            if relative:
                target = (anchor + (value << shift)) & mask
            else:
                target = value & mask
            target_index = analysis.bb_by_addr.get(target)
            if target_index is None:
                break
            seen_counts[target_index] = seen_counts.get(target_index, 0) + 1
            if seen_counts[target_index] > 64:
                break
            targets.append(target_index)
        return targets

    def _build_bbs(self, analysis: FunctionAnalysis, func) -> None:
        flat = func.flat_blocks()
        n = len(flat)
        for index, (addr, entry) in enumerate(flat):
            code = self.image.read_vaddr(addr, entry.size)
            disasm = self.disassembler.analyze(code, addr)
            start_row = self.image.row_for_address(addr)
            bb = MachineBB(
                index=index,
                address=addr,
                size=entry.size,
                entry=entry,
                disasm=disasm,
                start_row=start_row,
            )
            if disasm.terminator == "jcc" and disasm.instructions:
                jcc_addr = disasm.instructions[-1].address
                bb.branch_row = self._row_for_instruction(
                    jcc_addr, addr, addr + entry.size, prefer_last=True
                )
            elif start_row is not None and start_row.line <= 0:
                bb.start_row = self._row_for_instruction(
                    addr, addr, addr + entry.size, prefer_last=False
                )
            analysis.bbs.append(bb)
            analysis.bb_by_addr[addr] = index

        # Resolve successors.  ``can_fall_through`` refers to the next listed
        # BB, which may be preceded by alignment padding (NOPs).
        for index, bb in enumerate(analysis.bbs):
            fallthrough: Optional[int] = None
            if bb.entry.can_fall_through and index + 1 < n:
                next_addr = flat[index + 1][0]
                if next_addr >= bb.address + bb.size:
                    fallthrough = index + 1
            bb.succ_fallthrough = fallthrough

            term = bb.terminator
            if term == "jcc":
                target_addr = bb.disasm.cond_target
                bb.succ_target_addr = target_addr
                if target_addr is not None:
                    bb.succ_target = analysis.bb_by_addr.get(target_addr)
            elif term == "jmp":
                target_addr = bb.disasm.jmp_target
                bb.succ_target_addr = target_addr
                if target_addr is not None:
                    bb.succ_target = analysis.bb_by_addr.get(target_addr)
            elif term == "indirect_jmp":
                bb.jump_table_targets = self._resolve_jump_table(analysis, bb)

        # Build predecessor lists and structural successors.
        analysis.preds = [[] for _ in range(n)]
        succs: list[list[int]] = [[] for _ in range(n)]
        for index, bb in enumerate(analysis.bbs):
            term = bb.terminator
            if term == "jcc":
                if bb.succ_target is not None:
                    analysis.preds[bb.succ_target].append((index, "taken"))
                    succs[index].append(bb.succ_target)
                if bb.succ_fallthrough is not None:
                    analysis.preds[bb.succ_fallthrough].append(
                        (index, "fallthrough")
                    )
                    succs[index].append(bb.succ_fallthrough)
            elif term == "jmp":
                if bb.succ_target is not None:
                    analysis.preds[bb.succ_target].append((index, "jmp"))
                    succs[index].append(bb.succ_target)
            elif term == "none":
                if bb.succ_fallthrough is not None:
                    analysis.preds[bb.succ_fallthrough].append(
                        (index, "fallthrough")
                    )
                    succs[index].append(bb.succ_fallthrough)
            elif term == "indirect_jmp":
                for target_index in bb.jump_table_targets:
                    analysis.preds[target_index].append((index, "jt"))
                    succs[index].append(target_index)

        # Structural reachability from the entry block.
        analysis.entry_index = analysis.bb_by_addr.get(func.address, 0)
        reachable = [False] * n
        if n:
            stack = [analysis.entry_index]
            reachable[analysis.entry_index] = True
            while stack:
                index = stack.pop()
                for target_index in succs[index]:
                    if not reachable[target_index]:
                        reachable[target_index] = True
                        stack.append(target_index)
        analysis.reachable = reachable

    # -- direct source matching ----------------------------------------- #
    def _seed_direct_counts(self, analysis: FunctionAnalysis) -> None:
        profile = analysis.profile
        assert profile is not None
        body_region = self._function_body_region(profile)

        for bb in analysis.bbs:
            if bb.terminator == "jcc":
                row = bb.branch_row
                if row is not None and row.line > 0:
                    matched_idx = None
                    for bi, branch in enumerate(profile.branches):
                        if branch.line_start == row.line and branch.line_end == row.line:
                            if matched_idx is None:
                                matched_idx = bi
                            if branch.contains(row.line, row.column):
                                matched_idx = bi
                                break
                    if matched_idx is None:
                        # Fall back to line-range containment.
                        for bi, branch in enumerate(profile.branches):
                            if branch.contains(row.line, row.column):
                                matched_idx = bi
                                break
                    if matched_idx is not None:
                        bb.branch_index = matched_idx
                        analysis.branch_groups.setdefault(matched_idx, []).append(
                            bb.index
                        )
            region = self._find_region_for_bb(profile, bb)
            if region is not None:
                bb.direct_count = region.count
                bb.direct_source = "region"
                bb.direct_trusted = region != body_region

        # Function entry block: execution count == function invocation count.
        if analysis.bbs:
            entry = analysis.bbs[analysis.entry_index]
            entry.direct_count = profile.count
            entry.direct_source = "entry"
            entry.direct_trusted = True

        # A branch record with a single machine jump gives that jump's block
        # count directly when no source region matched.
        for bi, members in analysis.branch_groups.items():
            if len(members) == 1:
                bb = analysis.bbs[members[0]]
                if bb.direct_count is None:
                    bb.direct_count = profile.branches[bi].total
                    bb.direct_source = "branch"
                    bb.direct_trusted = False
            else:
                for member in members:
                    if member != analysis.entry_index:
                        self.stats.branches_reused_source += 1

    # -- flow solver ---------------------------------------------------- #
    @staticmethod
    def _true_split(
        analysis: FunctionAnalysis, bb_index: int
    ) -> tuple[int, int]:
        """Return ``(numerator, denominator)`` for the source-true fraction."""
        bb = analysis.bbs[bb_index]
        profile = analysis.profile
        if profile is not None and bb.branch_index is not None:
            branch = profile.branches[bb.branch_index]
            total = branch.true_count + branch.false_count
            if total > 0:
                return branch.true_count, total
        # No source branch record: estimate from successor region counts.
        ct = cf = None
        if bb.succ_target is not None:
            ct = analysis.bbs[bb.succ_target].direct_count
        if bb.succ_fallthrough is not None:
            cf = analysis.bbs[bb.succ_fallthrough].direct_count
        if ct is not None and cf is not None and ct + cf > 0:
            return ct, ct + cf
        return 1, 2

    def _jump_table_allocation(
        self, analysis: FunctionAnalysis, bb_index: int, counts: list[int]
    ) -> dict[int, int]:
        bb = analysis.bbs[bb_index]
        targets = bb.jump_table_targets
        count = counts[bb_index]
        if not targets or count <= 0:
            return {}
        weights: list[int] = []
        for target_index in targets:
            target = analysis.bbs[target_index]
            if target.direct_count is not None and target.direct_trusted:
                weight = target.direct_count
            elif target.direct_count is not None:
                weight = target.direct_count
            else:
                weight = counts[target_index]
            weights.append(max(0, int(weight)))
        if sum(weights) == 0:
            weights = [1] * len(targets)
        allocations = _hamilton(count, weights)
        result: dict[int, int] = {}
        for target_index, weight in zip(targets, allocations):
            result[target_index] = result.get(target_index, 0) + weight
        return result

    def _edge_weight(
        self,
        analysis: FunctionAnalysis,
        source_index: int,
        kind: str,
        target_index: int,
        counts: list[int],
        orientations: dict[int, bool],
        splits: dict[int, tuple[int, int]],
    ) -> int:
        bb = analysis.bbs[source_index]
        count = counts[source_index]
        if count <= 0:
            return 0
        if kind == "jt":
            allocation = self._jump_table_allocation(
                analysis, source_index, counts
            )
            return allocation.get(target_index, 0)
        if kind == "jmp":
            return count
        if kind == "fallthrough":
            if bb.terminator == "jcc":
                numerator, denominator = splits.get(
                    source_index, self._true_split(analysis, source_index)
                )
                true_side = _round_fraction(count, numerator, denominator)
                orient = orientations.get(source_index, True) if bb.branch_index is not None else True
                taken = true_side if orient else count - true_side
                return count - taken
            return count
        if kind == "taken":
            if bb.terminator != "jcc":
                return 0
            numerator, denominator = splits.get(
                source_index, self._true_split(analysis, source_index)
            )
            true_side = _round_fraction(count, numerator, denominator)
            orient = orientations.get(source_index, True) if bb.branch_index is not None else True
            return true_side if orient else count - true_side
        return 0

    def _evaluate(
        self,
        analysis: FunctionAnalysis,
        orientations: dict[int, bool],
    ) -> tuple[list[int], float]:
        """Propagate flow counts under an orientation assignment.

        Returns ``(counts, residual)`` where ``residual`` is the L1 distance
        between flow-derived counts and trusted direct source-region counts.
        """
        bbs = analysis.bbs
        n = len(bbs)
        counts = [0] * n
        entry = analysis.entry_index
        entry_count = bbs[entry].direct_count
        if entry_count is None and analysis.profile is not None:
            entry_count = analysis.profile.count
        counts[entry] = entry_count or 0
        # Warm start from direct source-region counts.  This matters for
        # long-trip-count loops whose fixed point is approached slowly when
        # starting from the entry count alone.
        for j, bb in enumerate(bbs):
            if j == entry:
                continue
            if bb.direct_count is not None:
                counts[j] = bb.direct_count

        splits: dict[int, tuple[int, int]] = {}
        for bb in bbs:
            if bb.terminator == "jcc" and bb.branch_index is not None:
                splits[bb.index] = self._true_split(analysis, bb.index)

        preds = analysis.preds
        reachable = analysis.reachable

        # Fill blocks without a direct source match from their predecessors'
        # warm-start counts (pure merge points and loop markers usually lack
        # a source region of their own).  Without this, a high-trip-count loop
        # would have to converge from near zero, which is far too slow.
        for _ in range(max(8, n * 2)):
            changed = False
            for j in range(n):
                if j == entry or not reachable[j] or bbs[j].direct_count is not None:
                    continue
                if not preds[j]:
                    continue
                incoming = 0
                for p, kind in preds[j]:
                    incoming += self._edge_weight(
                        analysis, p, kind, j, counts, orientations, splits
                    )
                if incoming != counts[j]:
                    counts[j] = incoming
                    changed = True
            if not changed:
                break

        max_passes = max(64, n * 4)

        for _ in range(max_passes):
            changed = False
            for j in range(n):
                if j == entry or not reachable[j]:
                    continue
                if not preds[j]:
                    continue
                incoming = 0
                for p, kind in preds[j]:
                    incoming += self._edge_weight(
                        analysis, p, kind, j, counts, orientations, splits
                    )
                if incoming != counts[j]:
                    counts[j] = incoming
                    changed = True
            if not changed:
                break

        # Structurally unreachable blocks (e.g. cold EH pads or targets of an
        # unresolved jump table) fall back to their direct source counts.
        for j, bb in enumerate(bbs):
            if j == entry or reachable[j]:
                continue
            if bb.direct_count is not None:
                counts[j] = bb.direct_count
            else:
                counts[j] = 0

        residual = 0.0
        for j, bb in enumerate(bbs):
            if j == entry:
                continue
            if bb.direct_count is None or not bb.direct_trusted:
                continue
            residual += abs(counts[j] - bb.direct_count)
        return counts, residual

    def _initial_orientation(self, analysis: FunctionAnalysis, bb_index: int) -> bool:
        bb = analysis.bbs[bb_index]
        if bb.branch_index is None or analysis.profile is None:
            return True
        branch = analysis.profile.branches[bb.branch_index]
        t_count, f_count = branch.true_count, branch.false_count
        target = (
            analysis.bbs[bb.succ_target] if bb.succ_target is not None else None
        )
        fallthrough = (
            analysis.bbs[bb.succ_fallthrough]
            if bb.succ_fallthrough is not None
            else None
        )
        ct = target.direct_count if target is not None else None
        cf = fallthrough.direct_count if fallthrough is not None else None
        if ct is None and cf is None:
            return True
        if ct is not None and cf is not None:
            score_true = abs(ct - t_count) + abs(cf - f_count)
            score_false = abs(ct - f_count) + abs(cf - t_count)
        elif ct is not None:
            score_true = abs(ct - t_count)
            score_false = abs(ct - f_count)
        else:
            assert cf is not None
            score_true = abs(cf - f_count)
            score_false = abs(cf - t_count)
        if score_true == score_false:
            return True
        return score_true < score_false

    def _solve_function(self, analysis: FunctionAnalysis) -> None:
        bbs = analysis.bbs
        jcc_with_branch = [
            bb.index
            for bb in bbs
            if bb.terminator == "jcc" and bb.branch_index is not None
        ]
        orientations: dict[int, bool] = {
            index: self._initial_orientation(analysis, index)
            for index in jcc_with_branch
        }

        best_counts, best_residual = self._evaluate(analysis, orientations)
        best_orient = dict(orientations)

        # Exhaustive search for small functions, otherwise multi-start
        # coordinate descent over the jump orientations.
        if jcc_with_branch and len(jcc_with_branch) <= self.max_exhaustive_jumps:
            total = 1 << len(jcc_with_branch)
            for mask in range(total):
                candidate = {
                    bb_index: bool((mask >> k) & 1)
                    for k, bb_index in enumerate(jcc_with_branch)
                }
                trial_counts, trial_residual = self._evaluate(analysis, candidate)
                if trial_residual < best_residual:
                    best_counts = trial_counts
                    best_residual = trial_residual
                    best_orient = candidate
        elif jcc_with_branch:
            starts: list[dict[int, bool]] = [
                dict(orientations),
                {index: True for index in jcc_with_branch},
                {index: False for index in jcc_with_branch},
            ]
            for start in starts:
                current = dict(start)
                current_counts, current_residual = self._evaluate(analysis, current)
                if current_residual < best_residual:
                    best_counts = current_counts
                    best_residual = current_residual
                    best_orient = dict(current)
                for _ in range(self.max_descent_passes):
                    improved = False
                    for index in jcc_with_branch:
                        current[index] = not current[index]
                        trial_counts, trial_residual = self._evaluate(
                            analysis, current
                        )
                        if trial_residual < current_residual:
                            current_counts = trial_counts
                            current_residual = trial_residual
                            improved = True
                            if trial_residual < best_residual:
                                best_counts = trial_counts
                                best_residual = trial_residual
                                best_orient = dict(current)
                        else:
                            current[index] = not current[index]
                    if not improved:
                        break

        analysis.searched_orientations = len(jcc_with_branch)
        if jcc_with_branch:
            self.stats.branches_orientation_searched += len(jcc_with_branch)

        counts = best_counts
        assert analysis.profile is not None
        for i, bb in enumerate(bbs):
            count = counts[i]
            bb.count = count
            bb.call_counts = {call.address: count for call in bb.disasm.call_sites}
            if i == analysis.entry_index:
                bb.count_source = "entry"
            elif bb.direct_count is not None and count == bb.direct_count:
                bb.count_source = bb.direct_source
            elif bb.direct_count is not None or analysis.preds[i]:
                bb.count_source = "flow"
            else:
                bb.count_source = "unknown"

            if bb.terminator == "jcc":
                if bb.branch_index is not None:
                    numerator, denominator = self._true_split(analysis, i)
                    true_side = _round_fraction(count, numerator, denominator)
                    orient = best_orient.get(i, True)
                    taken = true_side if orient else count - true_side
                    bb.true_side = true_side
                    bb.false_side = count - true_side
                    bb.target_is_true = orient
                    bb.taken = taken
                    bb.not_taken = count - taken
                else:
                    numerator, denominator = self._true_split(analysis, i)
                    true_side = _round_fraction(count, numerator, denominator)
                    bb.true_side = true_side
                    bb.false_side = count - true_side
                    bb.target_is_true = None
                    bb.taken = true_side
                    bb.not_taken = count - true_side

        analysis.orientation_residual = (
            int(best_residual)
            if float(best_residual).is_integer()
            else best_residual
        )
        if best_residual:
            self.stats.warn(
                f"flow residual {analysis.orientation_residual} in {analysis.name}: "
                "some block counts may be approximate"
            )


def analyze_binary(
    image: ElfImage,
    coverage: CoverageData,
    *,
    max_exhaustive_jumps: int = 10,
    max_descent_passes: int = 12,
) -> tuple[list[FunctionAnalysis], ConversionStats]:
    analyzer = CrosswalkAnalyzer(
        image,
        coverage,
        max_exhaustive_jumps=max_exhaustive_jumps,
        max_descent_passes=max_descent_passes,
    )
    analyses = analyzer.analyze()
    return analyses, analyzer.stats
