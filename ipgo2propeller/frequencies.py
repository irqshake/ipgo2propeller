"""Build Propeller ``BranchFrequencies`` from crosswalked machine blocks."""

from __future__ import annotations

from dataclasses import dataclass

from .crosswalk import ConversionStats, FunctionAnalysis, MachineBB
from .disasm import CallSite
from .elf import ElfImage
from .model import BranchFrequencies

#: External functions that are known not to return.  For calls to these we do
#: not synthesize a return edge, so the caller's continuation block does not
#: receive phantom weight.
NORETURN_NAMES = frozenset(
    {
        "abort",
        "exit",
        "_exit",
        "_Exit",
        "quick_exit",
        "__assert_fail",
        "__stack_chk_fail",
        "__cxa_throw",
        "__cxa_rethrow",
        "__cxa_call_unexpected",
        "longjmp",
        "_longjmp",
        "siglongjmp",
        "__longjmp_chk",
        "pthread_exit",
        "err",
        "errx",
        "verr",
        "verrx",
        "_Unwind_Resume",
    }
)


@dataclass
class CallRecord:
    caller: FunctionAnalysis
    bb: MachineBB
    call: CallSite
    count: int


def _hamilton(total: int, weights: list[int]) -> list[int]:
    """Split ``total`` proportionally to ``weights`` with integer rounding."""
    if not weights:
        return []
    weight_sum = sum(weights)
    if total <= 0 or weight_sum <= 0:
        return [0] * len(weights)
    bases: list[int] = []
    remainders: list[tuple[int, int, int]] = []
    allocated = 0
    # Largest-remainder apportionment in exact integer arithmetic.
    for i, w in enumerate(weights):
        base, remainder = divmod(total * w, weight_sum)
        bases.append(base)
        allocated += base
        remainders.append((remainder, w, i))
    remaining = total - allocated
    remainders.sort(key=lambda item: (-item[0], -item[1], item[2]))
    for k in range(max(0, remaining)):
        bases[remainders[k % len(remainders)][2]] += 1
    return bases


def _find_containing_bb(analysis: FunctionAnalysis, address: int) -> MachineBB | None:
    for bb in analysis.bbs:
        if bb.address <= address < bb.address + bb.size:
            return bb
    return None


def build_branch_frequencies(
    analyses: list[FunctionAnalysis],
    image: ElfImage,
    stats: ConversionStats | None = None,
) -> BranchFrequencies:
    frequencies = BranchFrequencies()
    by_address = {a.address: a for a in analyses}
    calls: list[CallRecord] = []

    # ------------------------------------------------------------------ #
    # Return sources.  A function can return from several ``ret`` blocks,
    # and it can also return through tail calls (including on the taken or
    # fallthrough side of a conditional branch).  We resolve all of those
    # into a list of (instruction address, execution weight) pairs so that a
    # call edge can be paired with return edges that sum to the call count.
    # ------------------------------------------------------------------ #
    return_source_cache: dict[int, list[tuple[int, int]]] = {}

    def _tail_call_edges(bb: MachineBB) -> list[tuple[int, int]]:
        """(target address, weight) for control transfers that leave the
        function as tail calls."""
        if not bb.entry.has_tail_call:
            return []
        count = bb.count or 0
        if count <= 0:
            return []
        result: list[tuple[int, int]] = []
        if bb.terminator == "jmp":
            if bb.succ_target is None and bb.succ_target_addr is not None:
                result.append((bb.succ_target_addr, count))
        elif bb.terminator == "jcc":
            if bb.succ_target is None and bb.succ_target_addr is not None:
                taken = bb.taken or 0
                if taken > 0:
                    result.append((bb.succ_target_addr, taken))
        return result

    def _return_sources(
        analysis: FunctionAnalysis, stack: frozenset[int]
    ) -> list[tuple[int, int]]:
        cached = return_source_cache.get(analysis.elf_index)
        if cached is not None:
            return cached
        if analysis.elf_index in stack:
            return []
        sources: dict[int, int] = {}

        def add(address: int, weight: int) -> None:
            if weight > 0:
                sources[address] = sources.get(address, 0) + weight

        child_stack = stack | {analysis.elf_index}
        for bb in analysis.bbs:
            count = bb.count or 0
            if count <= 0:
                continue
            if bb.terminator == "ret":
                ret_address = (
                    bb.disasm.instructions[-1].address
                    if bb.disasm.instructions
                    else bb.address
                )
                add(ret_address, count)

            for target_address, weight in _tail_call_edges(bb):
                tail_target = by_address.get(target_address)
                if tail_target is not None:
                    sub_sources = _return_sources(tail_target, child_stack)
                    if not sub_sources:
                        continue
                    allocations = _hamilton(
                        weight, [w for _, w in sub_sources]
                    )
                    for (address, _), allocated in zip(sub_sources, allocations):
                        add(address, allocated)
                    continue
                symbol = image.symbol_containing(
                    target_address, functions_only=True
                )
                name = symbol.name if symbol is not None else None
                if name is not None and name.split("@", 1)[0] in NORETURN_NAMES:
                    continue
                # Unknown external tail target: assume it returns from its
                # entry address.
                add(target_address, weight)

        result = sorted(sources.items())
        return_source_cache[analysis.elf_index] = result
        return result

    # ------------------------------------------------------------------ #
    # Intra-function branches, tail calls, and direct call edges.
    # ------------------------------------------------------------------ #
    for analysis in analyses:
        for bb in analysis.bbs:
            count = bb.count
            term = bb.terminator
            if count is not None:
                if term == "jcc":
                    addr = bb.taken_edge_address()
                    taken = bb.taken or 0
                    if taken > 0 and bb.succ_target_addr is not None:
                        frequencies.add_taken(addr, bb.succ_target_addr, taken)
                    if taken > 0 and bb.succ_target_addr is None:
                        if stats is not None:
                            stats.unresolved_jumps += 1
                    not_taken = bb.not_taken or 0
                    if not_taken > 0:
                        frequencies.add_not_taken(addr, not_taken)
                elif term == "jmp":
                    if count > 0 and bb.succ_target_addr is not None:
                        frequencies.add_taken(
                            bb.taken_edge_address(), bb.succ_target_addr, count
                        )
                elif term == "indirect_jmp" and bb.jump_table_targets:
                    weights = [
                        (analysis.bbs[t].count or 0)
                        for t in bb.jump_table_targets
                    ]
                    if sum(weights) <= 0:
                        weights = [1] * len(bb.jump_table_targets)
                    allocations = _hamilton(count, weights)
                    aggregated: dict[int, int] = {}
                    for target_index, weight in zip(
                        bb.jump_table_targets, allocations
                    ):
                        aggregated[target_index] = (
                            aggregated.get(target_index, 0) + weight
                        )
                    source = bb.taken_edge_address()
                    for target_index, weight in aggregated.items():
                        if weight <= 0:
                            continue
                        frequencies.add_taken(
                            source, analysis.bbs[target_index].address, weight
                        )

                # Direct call edges (calls may sit anywhere in a BB).
                for call in bb.disasm.call_sites:
                    call_count = bb.call_counts.get(call.address, 0)
                    if stats is not None:
                        stats.calls_direct += 1
                        if call_count > 0:
                            stats.calls_with_count += 1
                        else:
                            stats.calls_without_count += 1
                    if call_count > 0:
                        frequencies.add_taken(call.address, call.target, call_count)
                        calls.append(CallRecord(analysis, bb, call, call_count))
                        if call.target in by_address:
                            if stats is not None:
                                stats.calls_to_internal += 1
                        elif stats is not None:
                            stats.calls_to_external += 1

    # ------------------------------------------------------------------ #
    # Synthesize return edges so Propeller's x86 weight balance
    # (fallthrough = incoming - outgoing_branch) stays consistent across
    # call sites.  i-PGO does not record return branches directly.
    # ------------------------------------------------------------------ #
    for record in calls:
        call = record.call
        caller = record.caller
        return_address = call.next_address
        return_bb = _find_containing_bb(caller, return_address)

        # If the profile says the instruction after the call is never
        # executed, the call does not return in practice (or the return path
        # is cold); do not push weight into it.
        if return_bb is not None and return_bb.count == 0:
            if stats is not None:
                stats.returns_skipped_noreturn += 1
            continue

        callee = by_address.get(call.target)
        if callee is None:
            symbol = image.symbol_containing(call.target, functions_only=True)
            name = symbol.name if symbol is not None else None
            if name is not None and name.split("@", 1)[0] in NORETURN_NAMES:
                if stats is not None:
                    stats.returns_skipped_noreturn += 1
                continue
            # External or PLT callee: a single synthetic return edge from the
            # callee's entry address back to the return site.
            frequencies.add_taken(call.target, return_address, record.count)
            if stats is not None:
                stats.returns_synthesized += 1
            continue

        ret_sources = _return_sources(callee, frozenset())
        if not ret_sources:
            # Noreturn function (or one that only exits via noreturn tail
            # calls).
            if stats is not None:
                stats.returns_skipped_noreturn += 1
            continue
        allocations = _hamilton(record.count, [w for _, w in ret_sources])
        for (ret_address, _), weight in zip(ret_sources, allocations):
            if weight <= 0:
                continue
            frequencies.add_taken(ret_address, return_address, weight)
            if stats is not None:
                stats.returns_synthesized += 1

    return frequencies
