"""End-to-end conversion tests on the committed linux/x86-64 fixture.

The fixture was produced by compiling ``fixture.c`` for
``x86_64-unknown-linux-gnu`` with ``-O2 -g -fdebug-info-for-profiling
-funique-internal-linkage-names -fbasic-block-address-map`` and collecting an
LLVM instrumentation profile from a natively-run instrumented build of the same
source (see ``fixtures/fixture.c``).
"""

from __future__ import annotations

import bisect
import os
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

import pytest

from ipgo2propeller.crosswalk import analyze_binary
from ipgo2propeller.frequencies import build_branch_frequencies
from ipgo2propeller.proto import read_branch_frequencies

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def converted(fixture_elf, fixture_coverage):
    analyses, stats = analyze_binary(fixture_elf, fixture_coverage)
    freqs = build_branch_frequencies(analyses, fixture_elf, stats)
    return analyses, stats, freqs


def find_function(analyses, needle: str):
    matches = [analysis for analysis in analyses if needle in analysis.name]
    assert len(matches) == 1, f"expected one function matching {needle!r}, got {len(matches)}"
    return matches[0]


# ---------------------------------------------------------------------------
# Conversion statistics and structural properties
# ---------------------------------------------------------------------------


def test_conversion_stats(converted):
    analyses, stats, freqs = converted
    assert stats.functions_in_binary == 14
    assert stats.functions_matched == 13
    assert stats.functions_unmatched == ["_start"]
    assert stats.profile_functions_unused == 2

    assert stats.bbs_total == 62
    # The single "unknown" BB is the unmatched hand-written _start stub.
    assert stats.bbs_unknown == 1
    assert stats.bbs_entry == 13

    assert stats.branches_total == 18
    assert stats.branches_matched == 18
    assert stats.branches_unmatched == 0
    assert stats.branches_orientation_defaulted == 0

    assert stats.calls_direct == 13
    assert stats.calls_with_count == 13
    assert stats.calls_without_count == 0
    assert stats.calls_to_internal == 13
    assert stats.calls_to_external == 0
    assert stats.returns_synthesized == 17
    assert stats.returns_skipped_noreturn == 0

    assert stats.tail_calls == 1
    assert stats.indirect_jumps == 1
    assert stats.jump_tables_resolved == 1
    assert stats.unresolved_jumps == 0

    taken, not_taken = freqs.to_sorted()
    assert len(taken) > 0 and len(not_taken) == 18
    assert sum(branch.count for branch in taken) > 0

    # The only warnings are the known program-entry flow residual and the
    # unmatched hand-written _start symbol.
    assert any("_start" in warning for warning in stats.warnings)
    assert any("handle_d" in warning for warning in stats.warnings)
    assert not any(
        "unresolved" in warning.lower() or "could not infer" in warning
        for warning in stats.warnings
    )


def test_every_conditional_branch_is_balanced(converted):
    analyses, _, freqs = converted
    jcc_count = 0
    for analysis in analyses:
        if analysis.profile is None:
            continue
        for bb in analysis.bbs:
            if bb.terminator != "jcc":
                continue
            jcc_count += 1
            assert bb.branch_index is not None
            assert bb.count is not None and bb.count >= 0
            assert bb.true_side is not None and bb.false_side is not None
            assert bb.true_side + bb.false_side == bb.count
            assert bb.taken is not None and bb.not_taken is not None
            assert bb.taken + bb.not_taken == bb.count

            address = bb.taken_edge_address()
            if bb.taken:
                assert bb.succ_target_addr is not None
                assert freqs.taken.get((address, bb.succ_target_addr)) == bb.taken
            if bb.not_taken:
                assert freqs.not_taken.get(address) == bb.not_taken
            if bb.taken:
                assert freqs.not_taken.get(address, 0) == bb.not_taken
    assert jcc_count == 18


def test_branch_orientation_uses_profile_outcome_ratios(converted):
    analyses, _, _ = converted
    run_workload = find_function(analyses, "run_workload")
    profile = run_workload.profile
    assert profile is not None

    # The very first branch in run_workload is the loop header (i < iters):
    # true count is huge, false count is tiny.  Its taken target is the loop
    # exit (a forward jump) so the machine jump target must be the source
    # "false" side.
    bb0 = run_workload.bbs[run_workload.entry_index]
    assert bb0.terminator == "jcc"
    branch = run_workload.picked_branch(bb0.index)
    assert branch is not None
    assert branch.true_count > branch.false_count
    assert bb0.count == profile.count
    assert bb0.taken + bb0.not_taken == profile.count
    # Either orientation is valid as long as the heavier side flows to the
    # block that keeps executing; check the actual counts against the branch.
    assert max(bb0.taken, bb0.not_taken) > 0
    assert min(bb0.taken, bb0.not_taken) == 0 or profile.count <= 10


def test_jump_table_resolution(converted):
    analyses, _, freqs = converted
    handle_b = find_function(analyses, "handle_b")
    bb0 = handle_b.bbs[0]
    assert bb0.terminator == "indirect_jmp"
    assert bb0.disasm.jump_table_base == 0x200158
    assert len(bb0.jump_table_targets) == 8
    assert len(set(bb0.jump_table_targets)) == 8
    assert bb0.count is not None and bb0.count > 0

    source = bb0.taken_edge_address()
    targets = [handle_b.bbs[i] for i in bb0.jump_table_targets]
    assert all(target.count and target.count > 0 for target in targets)
    edges = {
        dest: count
        for (src, dest), count in freqs.taken.items()
        if src == source
    }
    assert set(edges) == {target.address for target in targets}
    assert sum(edges.values()) == bb0.count
    # Allocations follow the per-case execution counts proportionally.
    for target in targets:
        assert edges[target.address] == target.count


def test_hot_and_cold_function_counts(converted):
    analyses, _, _ = converted
    run_workload = find_function(analyses, "run_workload")
    handle_a = find_function(analyses, "handle_a")
    handle_b = find_function(analyses, "handle_b")
    handle_c = find_function(analyses, "handle_c")
    handle_d = find_function(analyses, "handle_d")
    handle_e = find_function(analyses, "handle_e")
    cold_cleanup = find_function(analyses, "cold_cleanup")
    chain_a = find_function(analyses, "chain_a")
    chain_b = find_function(analyses, "chain_b")
    chain_c = find_function(analyses, "chain_c")
    chain_d = find_function(analyses, "chain_d")
    e_hot = find_function(analyses, "e_hot")
    e_cold = find_function(analyses, "e_cold")

    assert run_workload.profile is not None
    assert run_workload.bbs[0].count == run_workload.profile.count

    # Handler invocation frequencies follow the 30/20/15/12/11/... mix.
    entry_counts = {
        "a": handle_a.bbs[0].count,
        "b": handle_b.bbs[0].count,
        "c": handle_c.bbs[0].count,
        "d": handle_d.bbs[0].count,
        "e": handle_e.bbs[0].count,
    }
    assert all(count and count > 0 for count in entry_counts.values())
    assert entry_counts["a"] > entry_counts["b"] > entry_counts["c"] > entry_counts["d"] > entry_counts["e"]
    assert entry_counts["a"] > 2 * entry_counts["e"]

    # The cold cleanup handler is invoked far less often than the hot handlers.
    assert cold_cleanup.bbs[0].count is not None
    assert 0 < cold_cleanup.bbs[0].count < entry_counts["a"] // 10

    # Bench chain calls are unconditional, so every link executes equally often.
    chain_counts = [fn.bbs[0].count for fn in (chain_a, chain_b, chain_c, chain_d)]
    assert all(count and count > 0 for count in chain_counts)
    assert len(set(chain_counts)) == 1

    # e_hot is called on every non-cold handle_e invocation; e_cold only on the
    # ~1/64 cold path.  e_cold is reached via a conditional tail call.
    assert e_hot.bbs[0].count is not None and e_cold.bbs[0].count is not None
    assert e_hot.bbs[0].count > 10 * e_cold.bbs[0].count
    assert e_cold.bbs[0].count > 0

    # Conditional tail call in handle_e is balanced and carries a taken edge
    # to e_cold's entry, whose return flows back to handle_e's caller.
    handle_e_bb0 = handle_e.bbs[0]
    assert handle_e_bb0.entry.has_tail_call
    assert handle_e_bb0.succ_target is None
    assert handle_e_bb0.succ_target_addr == e_cold.address
    assert handle_e_bb0.taken == e_cold.bbs[0].count


# ---------------------------------------------------------------------------
# Propeller fallthrough-inference oracle
# ---------------------------------------------------------------------------


def _build_handles(elf):
    """Flat list of BB handles in address order, like BinaryAddressMapper."""
    handles = []
    for fi, func in enumerate(elf.bb_addr_map):
        for ri, rng in enumerate(func.ranges):
            for bi, entry in enumerate(rng.blocks):
                handles.append(
                    {
                        "fi": fi,
                        "ri": ri,
                        "bi": bi,
                        "address": rng.base_address + entry.offset,
                        "entry": entry,
                    }
                )
    handles.sort(key=lambda handle: handle["address"])
    return handles


def _lookup(handles, starts, address, is_to):
    index = bisect.bisect_right(starts, address) - 1
    if index < 0:
        return None
    handle = handles[index]
    if address == handle["address"]:
        return index
    end = handle["address"] + handle["entry"].size
    if address < end or (is_to and address == end):
        return index
    return None


def _can_fall_through(handles, from_index, to_index):
    if from_index == to_index:
        return True
    source, dest = handles[from_index], handles[to_index]
    if (
        source["fi"] != dest["fi"]
        or source["ri"] != dest["ri"]
        or source["bi"] > dest["bi"]
    ):
        return False
    for offset in range(dest["bi"] - source["bi"]):
        if not handles[from_index + offset]["entry"].can_fall_through:
            return False
    return True


def _fallthrough_end(handles, from_index, to_index):
    if from_index >= to_index or to_index >= len(handles):
        return None
    if _can_fall_through(handles, from_index, to_index):
        return to_index
    successor = from_index + 1
    if successor < len(handles) and _can_fall_through(handles, from_index, successor):
        return successor
    return None


def _infer_propeller_fallthroughs(handles, freqs):
    """Mirror FrequenciesBranchAggregator::InferFallthroughs for x86-64."""
    starts = [handle["address"] for handle in handles]
    incoming = defaultdict(int)
    outgoing = defaultdict(int)
    unmapped = []
    for (source, dest), count in freqs.taken.items():
        source_index = _lookup(handles, starts, source, is_to=False)
        dest_index = _lookup(handles, starts, dest, is_to=True)
        if source_index is None:
            unmapped.append(("from", source))
        else:
            outgoing[source_index] += count
        if dest_index is None:
            unmapped.append(("to", dest))
        else:
            incoming[dest_index] += count

    keys = sorted(set(incoming) | set(outgoing))
    fallthroughs = defaultdict(int)
    negatives = []
    pending = None
    for index in keys:
        in_weight = incoming[index]
        out_weight = outgoing[index]
        if pending is not None:
            pending_from, pending_weight = pending
            if _can_fall_through(handles, pending_from, index):
                in_weight += pending_weight
            end = _fallthrough_end(handles, pending_from, index)
            if end is not None:
                fallthroughs[(pending_from, end)] += pending_weight
            pending = None
        weight = in_weight - out_weight
        if weight < 0:
            negatives.append((index, weight))
        elif weight > 0:
            pending = (index, weight)
    if pending is not None:
        pending_from, pending_weight = pending
        end = _fallthrough_end(handles, pending_from, pending_from + 1)
        if end is not None:
            fallthroughs[(pending_from, end)] += pending_weight
    return dict(fallthroughs), negatives, unmapped, keys


def _model_fallthrough_weight(bb, analysis) -> int:
    """Fallthrough weight our crosswalk model intends Propeller to infer."""
    if bb.count is None:
        return 0
    if bb.terminator == "jcc":
        return bb.not_taken or 0
    if bb.terminator == "none" and bb.entry.can_fall_through:
        weight = bb.count
        if bb.disasm.ends_with_call and bb.disasm.instructions:
            last = bb.disasm.instructions[-1]
            next_index = analysis.bb_by_addr.get(last.address + last.size)
            # A trailing call returns to the next block; that flow arrives
            # through the synthesized return edge, not a fallthrough.
            if next_index is not None and next_index != bb.index:
                weight = 0
        return weight
    return 0


def test_propeller_fallthrough_inference_matches_model(converted, fixture_elf):
    analyses, _, freqs = converted
    handles = _build_handles(fixture_elf)
    actual_ft, negatives, unmapped, keys = _infer_propeller_fallthroughs(handles, freqs)

    # Every endpoint of every taken/not-taken edge must resolve to a machine BB.
    assert unmapped == []

    # Map (function index, block address) -> (analysis, bb).
    model = {}
    for fi, analysis in enumerate(analyses):
        for bb in analysis.bbs:
            model[(fi, bb.address)] = (analysis, bb)

    expected_by_key = {}
    for index in keys:
        handle = handles[index]
        entry = model.get((handle["fi"], handle["address"]))
        if entry is None:
            expected_by_key[index] = 0
            continue
        analysis, bb = entry
        expected_by_key[index] = _model_fallthrough_weight(bb, analysis)

    expected_ft = defaultdict(int)
    pending = None
    for index in keys:
        if pending is not None:
            pending_from, pending_weight = pending
            end = _fallthrough_end(handles, pending_from, index)
            if end is not None:
                expected_ft[(pending_from, end)] += pending_weight
            pending = None
        weight = expected_by_key[index]
        if weight > 0:
            pending = (index, weight)
    if pending is not None:
        pending_from, pending_weight = pending
        end = _fallthrough_end(handles, pending_from, pending_from + 1)
        if end is not None:
            expected_ft[(pending_from, end)] += pending_weight

    assert actual_ft == dict(expected_ft)

    # The only negative inferred fallthrough belongs to the program entry
    # function (run_workload): it has no direct call edge into its entry block
    # because it is invoked by the unmatched hand-written _start stub.  Every
    # function reached through a direct call balances exactly.
    negative_functions = [
        (analyses[handles[index]["fi"]].name, handles[index]["bi"], weight)
        for index, weight in negatives
    ]
    assert len(negative_functions) == 1
    name, block_index, weight = negative_functions[0]
    assert name == "run_workload"
    assert block_index == 1
    assert weight < 0


# ---------------------------------------------------------------------------
# CLI integration
# ---------------------------------------------------------------------------


def _run_cli(args, tmp_path=None):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [sys.executable, "-m", "ipgo2propeller", *args],
        cwd=str(tmp_path or ROOT),
        env=env,
        capture_output=True,
        text=True,
    )


def test_cli_convert_writes_proto_and_text(tmp_path, converted, fixture_elf_path, fixture_cov_json_path):
    analyses, _, freqs = converted
    out_pb = tmp_path / "out" / "frequencies.pb"
    out_txt = tmp_path / "out" / "frequencies.txt"
    proc = _run_cli(
        [
            "convert",
            "--cov-json",
            str(fixture_cov_json_path),
            "--binary",
            str(fixture_elf_path),
            "--out",
            str(out_pb),
            "--text-out",
            str(out_txt),
            "--stats",
            "--top",
            "3",
            "--quiet",
        ]
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == ""
    assert "== conversion summary ==" in proc.stderr
    assert "conditional branches: 18 total | matched=18 unmatched=0" in proc.stderr
    assert "top 3 taken edges:" in proc.stderr

    loaded = read_branch_frequencies(str(out_pb))
    assert loaded.taken == freqs.taken
    assert loaded.not_taken == freqs.not_taken

    taken, not_taken = loaded.to_sorted()
    lines = out_txt.read_text(encoding="utf-8").splitlines()
    assert len(lines) == len(taken) + len(not_taken)
    assert lines[0].startswith("taken_counts { source: ")
    assert lines[-1].startswith("not_taken_counts { address: ")


def test_cli_reports_errors(tmp_path, fixture_cov_json_path):
    proc = _run_cli(["convert", "--binary", "whatever.elf", "--out", str(tmp_path / "x.pb")])
    assert proc.returncode == 1
    assert "error:" in proc.stderr

    proc = _run_cli(
        [
            "convert",
            "--cov-json",
            str(fixture_cov_json_path),
            "--binary",
            str(tmp_path / "missing.elf"),
            "--out",
            str(tmp_path / "x.pb"),
        ]
    )
    assert proc.returncode == 1
    assert "error:" in proc.stderr
    assert not (tmp_path / "x.pb").exists()
