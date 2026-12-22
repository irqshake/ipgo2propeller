"""Command-line interface for ipgo2propeller."""

from __future__ import annotations

import argparse
import os
import sys
from typing import Optional, Sequence

from . import __version__
from .coverage import (
    CoverageError,
    export_coverage_json,
    load_coverage_json_file,
    parse_coverage_export,
)
from .crosswalk import analyze_binary
from .elf import ElfError, ElfImage
from .frequencies import build_branch_frequencies
from .proto import format_textproto, write_branch_frequencies


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ipgo2propeller",
        description=(
            "Convert LLVM instrumentation PGO profile data (.profdata + "
            "instrumented binary) into a Propeller FREQUENCIES_PROTO file."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    convert = sub.add_parser(
        "convert",
        help="convert an instrumentation profile into BranchFrequenciesProto",
        description=(
            "Crosswalk source-level LLVM instrumentation counters onto the "
            "machine basic blocks of a target ELF built with "
            "-fbasic-block-address-map and write a binary "
            "BranchFrequenciesProto for generate_propeller_profiles."
        ),
    )
    convert.add_argument(
        "--profile",
        help="merged LLVM instrumentation profile (.profdata). Required unless "
        "--cov-json is given.",
    )
    convert.add_argument(
        "--cov-binary",
        help="instrumented binary that was used to collect --profile "
        "(compiled with -fprofile-instr-generate -fcoverage-mapping). "
        "Required to run llvm-cov; not needed with --cov-json.",
    )
    convert.add_argument(
        "--cov-json",
        help="pre-generated 'llvm-cov export' JSON file (skips running llvm-cov).",
    )
    convert.add_argument(
        "--llvm-cov",
        help="path to llvm-cov (default: $LLVM_COV or llvm-cov on PATH).",
    )
    convert.add_argument(
        "--binary",
        required=True,
        help="target ELF (executable or DSO) built with "
        "-fbasic-block-address-map -g -fdebug-info-for-profiling "
        "-funique-internal-linkage-names.",
    )
    convert.add_argument(
        "--out",
        required=True,
        help="output path for the binary BranchFrequenciesProto.",
    )
    convert.add_argument(
        "--text-out",
        help="optional path for a human-readable textproto dump of the result.",
    )
    convert.add_argument(
        "--stats",
        action="store_true",
        help="print conversion statistics and warnings to stderr.",
    )
    convert.add_argument(
        "--dump-bbs",
        action="store_true",
        help="with --stats, also dump per-basic-block inferred counts.",
    )
    convert.add_argument(
        "--top",
        type=int,
        default=0,
        metavar="N",
        help="with --stats, print the N highest-frequency taken edges.",
    )
    convert.add_argument(
        "--quiet",
        action="store_true",
        help="suppress non-error progress output.",
    )
    convert.add_argument(
        "--max-exhaustive-jumps",
        type=int,
        default=10,
        help="functions with at most this many conditional branches get an "
        "exhaustive branch-orientation search (default: 10).",
    )
    convert.add_argument(
        "--max-descent-passes",
        type=int,
        default=12,
        help="coordinate-descent passes for larger functions (default: 12).",
    )
    return parser


def _load_coverage(args: argparse.Namespace):
    if args.cov_json:
        return load_coverage_json_file(args.cov_json)
    if not args.profile:
        raise CoverageError("--profile is required unless --cov-json is used")
    if not args.cov_binary:
        raise CoverageError("--cov-binary is required unless --cov-json is used")
    llvm_cov = args.llvm_cov or os.environ.get("LLVM_COV")
    payload = export_coverage_json(args.profile, args.cov_binary, llvm_cov)
    return parse_coverage_export(payload)


def _print_stats(analyses, stats, frequencies, top: int) -> None:
    out = sys.stderr
    print("", file=out)
    print("== conversion summary ==", file=out)
    print(
        f"functions: {stats.functions_matched}/{stats.functions_in_binary} "
        f"matched to profile; {stats.profile_functions_unused} profile "
        "functions unused",
        file=out,
    )
    print(
        f"basic blocks: {stats.bbs_total} total | entry={stats.bbs_entry} "
        f"region={stats.bbs_region} branch={stats.bbs_branch} "
        f"flow={stats.bbs_flow} unknown={stats.bbs_unknown}",
        file=out,
    )
    print(
        f"conditional branches: {stats.branches_total} total | "
        f"matched={stats.branches_matched} unmatched={stats.branches_unmatched} "
        f"shared-source={stats.branches_reused_source} "
        f"orientation-searched={stats.branches_orientation_searched} "
        f"orientation-defaulted={stats.branches_orientation_defaulted}",
        file=out,
    )
    print(
        f"direct calls: {stats.calls_direct} total | "
        f"with-count={stats.calls_with_count} "
        f"without-count={stats.calls_without_count} "
        f"internal={stats.calls_to_internal} external={stats.calls_to_external}",
        file=out,
    )
    print(
        f"return edges synthesized: {stats.returns_synthesized}; "
        f"noreturn returns skipped: {stats.returns_skipped_noreturn}",
        file=out,
    )
    print(
        f"other: tail-calls={stats.tail_calls} "
        f"indirect-jumps={stats.indirect_jumps} "
        f"unresolved-jumps={stats.unresolved_jumps}",
        file=out,
    )
    taken, not_taken = frequencies.to_sorted()
    total_taken = sum(b.count for b in taken)
    print(
        f"output: {len(taken)} taken edges "
        f"({total_taken} weighted executions), "
        f"{len(not_taken)} not-taken branches",
        file=out,
    )
    if stats.warnings:
        print(f"warnings ({len(stats.warnings)}):", file=out)
        for warning in stats.warnings:
            print(f"  - {warning}", file=out)
    if top > 0 and taken:
        print(f"top {top} taken edges:", file=out)
        for branch in sorted(taken, key=lambda b: (-b.count, b.source, b.dest))[:top]:
            print(
                f"  {branch.source:#x} -> {branch.dest:#x}  {branch.count}",
                file=out,
            )


def _dump_bbs(analyses, stream) -> None:
    for analysis in analyses:
        print(f"== {analysis.name} @ {analysis.address:#x}", file=stream)
        if analysis.profile is None:
            print("   (no matching profile function)", file=stream)
            continue
        for bb in analysis.bbs:
            tgt = (
                f"{bb.succ_target_addr:#x}"
                if bb.succ_target_addr is not None
                else "-"
            )
            calls = ",".join(
                f"{c.address:#x}->{c.target:#x}({bb.call_counts.get(c.address)})"
                for c in bb.disasm.call_sites
            )
            print(
                f"   bb{bb.index:<3} {bb.address:#x} size={bb.size:<4} "
                f"term={bb.terminator:<12} count={bb.count} "
                f"src={bb.count_source:<14} taken={bb.taken} "
                f"not_taken={bb.not_taken} target={tgt} "
                f"fallthrough={bb.succ_fallthrough} calls=[{calls}]",
                file=stream,
            )


def run_convert(args: argparse.Namespace) -> int:
    coverage = _load_coverage(args)
    image = ElfImage(args.binary)
    analyses, stats = analyze_binary(
        image,
        coverage,
        max_exhaustive_jumps=args.max_exhaustive_jumps,
        max_descent_passes=args.max_descent_passes,
    )
    frequencies = build_branch_frequencies(analyses, image, stats)

    out_dir = os.path.dirname(os.path.abspath(args.out))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    write_branch_frequencies(args.out, frequencies)

    if args.text_out:
        text_dir = os.path.dirname(os.path.abspath(args.text_out))
        if text_dir:
            os.makedirs(text_dir, exist_ok=True)
        with open(args.text_out, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(format_textproto(frequencies))

    if not args.quiet:
        taken, not_taken = frequencies.to_sorted()
        print(
            f"wrote {args.out}: {len(taken)} taken edges, "
            f"{len(not_taken)} not-taken branches "
            f"({stats.bbs_total} basic blocks in "
            f"{stats.functions_matched}/{stats.functions_in_binary} matched "
            "functions)",
            file=sys.stderr,
        )
    if args.stats:
        _print_stats(analyses, stats, frequencies, args.top)
    if args.dump_bbs:
        _dump_bbs(analyses, sys.stderr)
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "convert":
            return run_convert(args)
    except (CoverageError, ElfError, OSError, ValueError) as exc:
        print(f"ipgo2propeller: error: {exc}", file=sys.stderr)
        return 1
    parser.error(f"unknown command {args.command!r}")
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
