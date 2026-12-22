# ipgo2propeller

[![CI](https://github.com/irqshake/ipgo2propeller/actions/workflows/ci.yml/badge.svg)](https://github.com/irqshake/ipgo2propeller/actions/workflows/ci.yml)
[![Propeller E2E](https://github.com/irqshake/ipgo2propeller/actions/workflows/propeller-e2e.yml/badge.svg)](https://github.com/irqshake/ipgo2propeller/actions/workflows/propeller-e2e.yml)

Convert LLVM instrumentation PGO (i-PGO) profiles into Propeller
`FREQUENCIES_PROTO` (`BranchFrequenciesProto`) data for post-link optimization.

Propeller normally consumes hardware LBR/SPE samples collected with `perf`.
This project instead bridges **compiler-level LLVM instrumentation profiles**
(`-fprofile-instr-generate` / `.profdata`) to the machine basic blocks of a
linked ELF binary, so Propeller can be driven from a portable, deterministic
profile that does not require PMU/LBR access.

The repository also contains:

- `examples/bench.c` — a small layout-sensitive C workload for the demo.
- `workflow/run_workflow.sh` — a Linux end-to-end workflow:
  baseline + instrumented build → `.profdata` → `FREQUENCIES_PROTO` →
  `generate_propeller_profiles` → four-way benchmark (#1 No PGO + No
  Propeller, #2 PGO + our Propeller profile, #3 PGO-only, #4 Propeller-only
  with profiles generated from a matching No-PGO address-map binary).
- `tools/prebuilt/linux-x86_64/generate_propeller_profiles` — a stripped
  prebuilt of Propeller's profile generator used by the Linux workflow and
  GitHub Actions so LLVM/Propeller do not have to be compiled on every run.
- `tests/` — unit and integration tests, including a committed Linux x86-64
  ELF fixture, coverage JSON, and a Propeller fallthrough-inference oracle.

## How it works

```
instrumented binary + .profdata
        │
        │  llvm-cov export
        ▼
source regions & branches (JSON)
        │
        │  source locations (DWARF line table)
        ▼
machine basic blocks (.llvm_bb_addr_map)
        │
        │  crosswalk + flow conservation + call/return synthesis
        ▼
BranchFrequenciesProto  ──►  generate_propeller_profiles --profile_type=FREQUENCIES_PROTO
                                      │
                                      ├── cc_profile.txt  (-fbasic-block-sections=list=...)
                                      └── ld_profile.txt  (--symbol-ordering-file=...)
```

The converter (`ipgo2propeller/crosswalk.py`) maps source-level counters onto
the machine basic blocks of a target ELF built with
`-fbasic-block-address-map`:

1. **Source-location evidence** — DWARF line-table rows distinguish
   instructions by file/line/column/discriminator and are matched against the
   innermost `llvm-cov export` code region. This immediately gives counts for
   many blocks.
2. **Branch outcome ratios** — LLVM frontend branch records provide the
   true/false counts at each source conditional branch. The corresponding
   machine `jcc` receives those counts, with its target orientation chosen to
   satisfy flow conservation against neighboring block counts.
3. **Flow conservation** — Gauss–Seidel fixed-point propagation balances
   every arithmetic, fallthrough, jump and jump-table edge from function entry.
   Source counts act as soft evidence rather than hard truth, so blocks whose
   source region was merged, split or loop-rotated by the optimizer are
   corrected automatically.
4. **Control-transfer synthesis** — Direct calls, tail calls, returns from
   multiple `ret` blocks, noreturn functions, and x86-64/AArch64 relative and
   absolute jump tables are emitted as Propeller taken-branch edges. Calls and
   their return edges balance the block weights Propeller uses to infer
   fallthroughs.

## Requirements

- Python 3.10+
- `pyelftools` and `capstone` (see `requirements.txt`)
- For the full Linux workflow:
  - Linux x86-64
  - Clang 19 or newer with Propeller/BB-address-map support, plus
    `llvm-profdata`, `llvm-cov`, and `ld.lld`
  - `generate_propeller_profiles` from
    [`google/llvm-propeller`](https://github.com/google/llvm-propeller). On
    Linux x86-64, `workflow/run_workflow.sh` and CI use the committed prebuilt
    binary described below unless you override `GENERATE_PROPELLER_PROFILES`.
  - Prefer a recent LLVM revision for clang/lld/llvm-cov; `.llvm_bb_addr_map`
    encodings and Propeller consumer profiles evolve across releases. The
    prebuilt generator writes grouped-branch (`g`) entries in its compiler
    profile; rebuilding with `-fbasic-block-sections=list=` requires Clang 23
    or newer (Clang 20 rejects the `g` specifier). `ci.yml` uses LLVM 20 for
    the conversion-only job and `propeller-e2e.yml` uses LLVM 23 for the full
    rebuild/benchmark pipeline, both from `apt.llvm.org`.

### Prebuilt `generate_propeller_profiles`

`google/llvm-propeller` does not publish releases, tags, or prebuilt binaries,
and `generate_propeller_profiles` is not part of the LLVM release tools. The
Linux x86-64 binary in `tools/prebuilt/linux-x86_64/` is therefore extracted
unmodified from the CachyOS `llvm-propeller` distribution package
(`20260727.e81e4fe45bf-2`), which builds upstream `google/llvm-propeller`
commit `e81e4fe45bfb60fd018df97fbf3788659421980c`. Neither this repository nor
its workflows compile LLVM or Propeller.

`tools/prebuilt/linux-x86_64/` contains:

- `generate_propeller_profiles` — unmodified 64-bit Linux ELF executable from
  the package (24,903,368 bytes, SHA-256
  `989c6901f7936363d65a84a805dd89c275b1f7c5b71b9a79992ad45c11549efe`).
- `lib/libcrypto.so.4` — unmodified OpenSSL 4 runtime library from the Arch
  Linux `openssl` 4.1.1-1 package. The distribution binary links
  `libcrypto.so.4`, while Ubuntu 24.04 only ships `libcrypto.so.3`.
- `SHA256SUMS` — checksums for the binary and bundled library, verified by the
  E2E workflow (`sha256sum -c tools/prebuilt/linux-x86_64/SHA256SUMS`).
- `metadata.json` — upstream commit, package URLs and checksums, runtime
  requirements.
- `README.md`, `LICENSE-llvm-propeller.txt`, `lib/LICENSE-OpenSSL.txt` —
  provenance and license notes.

`workflow/run_workflow.sh` picks this binary automatically on Linux x86-64 when
`GENERATE_PROPELLER_PROFILES` is unset and no `generate_propeller_profiles` is
on `PATH`, and prepends `lib/` to `LD_LIBRARY_PATH`. To run the binary directly:

```bash
LD_LIBRARY_PATH=tools/prebuilt/linux-x86_64/lib \
  tools/prebuilt/linux-x86_64/generate_propeller_profiles --help
```

On Ubuntu 24.04 install its system runtime dependencies with
`sudo apt-get install -y libelf1t64 zlib1g libbrotli1 libzstd1` (the binary
needs glibc >= 2.38 and GLIBCXX >= 3.4.32). To refresh the prebuilt, download a
newer distribution package built from `google/llvm-propeller`, extract
`usr/bin/generate_propeller_profiles`, update `metadata.json`, `SHA256SUMS`,
and the directory README, and re-run the Propeller E2E workflow.

To build `generate_propeller_profiles` yourself instead:

```bash
git clone https://github.com/google/llvm-propeller
cd llvm-propeller
cmake -G Ninja -B build -DCMAKE_BUILD_TYPE=Release -DLLVM_TARGETS_TO_BUILD=X86
ninja -C build generate_propeller_profiles
# binary: build/generate_propeller_profiles
```

See the Propeller README for its CMake/Bazel dependencies.

## Installation

From this repository:

```bash
python3 -m pip install -e .          # runtime package + `ipgo2propeller` command
python3 -m pip install -e ".[dev]"  # also installs pytest
```

Or just install the two runtime dependencies and run
`python3 -m ipgo2propeller ...` from the repository root:

```bash
python3 -m pip install -r requirements.txt
```

## Quick start: Linux workflow

On Linux x86-64 the committed prebuilt generator is picked up automatically
when `GENERATE_PROPELLER_PROFILES` is unset and no `generate_propeller_profiles`
is on `PATH`. Install the small set of runtime libraries it needs (see
[Prebuilt `generate_propeller_profiles`](#prebuilt-generate_propeller_profiles))
and run:

```bash
workflow/run_workflow.sh          # or: bash workflow/run_workflow.sh
```

To use your own Propeller build instead:

```bash
export GENERATE_PROPELLER_PROFILES=/path/to/llvm-propeller/build/generate_propeller_profiles
workflow/run_workflow.sh
```

If your LLVM tools are version-suffixed, override them, e.g.
`CC=clang-20 LLVM_PROFDATA=llvm-profdata-20 LLVM_COV=llvm-cov-20 workflow/run_workflow.sh`.

The script builds and benchmarks `examples/bench.c`, writing all artifacts to
`workflow-out/` (override with `OUT_DIR`). It runs fourteen stages:

1. Build the plain **baseline** binary (#1, `bench_baseline`): No PGO and No
   Propeller, using the common optimization/debug/link flags.
2. Build an instrumented binary:
   `-O2 -g -fdebug-info-for-profiling -funique-internal-linkage-names
   -fprofile-instr-generate -fcoverage-mapping`.
3. Run the workload, merge `.profraw` files with `llvm-profdata`, and export
   source regions/branches with `llvm-cov export`.
4. Build the PGO-optimized **profile binary** (`bench_pgo_profiled`) with
   `-fprofile-use=... -fbasic-block-address-map` and unique internal linkage
   names. This is Propeller's analysis input; it is not benchmarked.
5. Convert the instrumentation profile into `bench.frequencies.pb` with
   `ipgo2propeller convert --binary bench_pgo_profiled`.
6. Run `generate_propeller_profiles --profile_type=FREQUENCIES_PROTO` against
   `bench_pgo_profiled` to produce `bench_cc_profile.txt` and
   `bench_ld_profile.txt`.
7. Build a **No-PGO profile binary** (`bench_no_pgo_profiled`) with
   `-fbasic-block-address-map`, `-funique-internal-linkage-names`, and **no**
   `-fprofile-use`. This is the analysis input for #4; it is not benchmarked.
8. Convert the instrumentation profile against `bench_no_pgo_profiled` into
   `bench_no_pgo.frequencies.pb`.
9. Run `generate_propeller_profiles --profile_type=FREQUENCIES_PROTO` against
   `bench_no_pgo_profiled` to produce `bench_no_pgo_cc_profile.txt` and
   `bench_no_pgo_ld_profile.txt`.
10. Build the **PGO+Propeller** binary (#2, `bench_pgo_propeller`):
    `-fprofile-use=<profdata>` plus the PGO `cc_profile` and `ld_profile`.
11. Build the **PGO-only** binary (#3, `bench_pgo_only`): `-fprofile-use` with
    the common flags and **no** Propeller cc/ld profiles. Comparing #2 against
    #3 isolates Propeller's contribution on top of PGO.
12. Build the **Propeller-only** binary (#4, `bench_propeller_only`): **no**
    `-fprofile-use`, with `-fbasic-block-sections=list=<no_pgo_cc_profile>`
    and the No-PGO `ld_profile`. Generating those profiles from the matching
    No-PGO address-map binary keeps their basic-block IDs and CFG aligned with
    this build.
13. Verify all four binaries print the same checksum and dump their section
    headers (`readelf -SW`) and sorted symbols (`nm -n`) into
    `workflow-out/layout/` so the resulting layout can be inspected.
14. Benchmark the four binaries in `BENCH_RUNS` interleaved rounds with a
    rotating execution order. The summary reports per-config samples,
    min/median/mean/stdev, and speedups: #2 vs #1 (full pipeline vs baseline),
    #3 vs #1 (PGO alone vs baseline), #4 vs #1 (Propeller-only with matched
    profiles vs baseline), **#2 vs #3** (Propeller on top of PGO), and **#2 vs
    #4** (PGO on top of Propeller-only), each with per-round paired win counts.
    With `USE_PERF_STAT=1`, `perf stat` counters are collected for all four
    configs.

Benchmark outputs use stable labels:

| Config | Binary | Timings | Output |
| --- | --- | --- | --- |
| #1 baseline (No PGO + No Propeller) | `bench_baseline` | `times_baseline.txt` | `baseline.output` |
| #2 PGO+Propeller (PGO + our Propeller profile) | `bench_pgo_propeller` | `times_pgo_propeller.txt` | `pgo_propeller.output` |
| #3 PGO-only (PGO + No Propeller) | `bench_pgo_only` | `times_pgo_only.txt` | `pgo_only.output` |
| #4 Propeller-only (No PGO + matching Propeller profile) | `bench_propeller_only` | `times_propeller_only.txt` | `propeller_only.output` |

The No-PGO profile artifacts for #4 are `bench_no_pgo.frequencies.pb`,
`bench_no_pgo_cc_profile.txt`, and `bench_no_pgo_ld_profile.txt`; the PGO
profiles remain `bench.frequencies.pb`, `bench_cc_profile.txt`, and
`bench_ld_profile.txt`.

Useful environment overrides:

| Variable | Default | Meaning |
| --- | --- | --- |
| `CC` | `clang` | C compiler |
| `LLVM_PROFDATA` / `LLVM_COV` | from `PATH` | LLVM tools |
| `GENERATE_PROPELLER_PROFILES` | from `PATH`, else prebuilt | Propeller profile generator |
| `PYTHON` | `python3` | Python interpreter |
| `SRC` | `examples/bench.c` | Workload source |
| `OUT_DIR` | `workflow-out` | Output directory |
| `OPT_FLAGS` | `-O2` | Optimization flags |
| `PROFILE_ITERS` | `5000000` | Iterations for profile collection |
| `BENCH_ITERS` | `30000000` | Iterations per benchmark run |
| `BENCH_RUNS` / `BENCH_WARMUP` | `7` / `1` | Interleaved timed rounds / warmups per binary |
| `LDFLAGS_COMMON` | `-Wl,-z,keep-text-section-prefix` | Extra common linker flags |
| `USE_PERF_STAT` | `0` | Set to `1` to add `perf stat` |
| `PERF_EVENTS` | cycles, instructions, branches, branch-misses, L1-icache-misses, iTLB-misses | `perf stat` events |
| `STOP_AFTER` | unset | Set to `convert` to stop after conversion and skip `generate_propeller_profiles` (used by the CI smoke test) |

Run `workflow/run_workflow.sh --help` to print the header documentation.

## Manual pipeline for another workload

The same commands apply to any C/C++ executable or DSO built as a single
translation unit or with consistent flags across all objects.

### 1. Collect an instrumentation profile

```bash
SRC=myprog.c
clang -O2 -g -fdebug-info-for-profiling -funique-internal-linkage-names \
  -fprofile-instr-generate -fcoverage-mapping "$SRC" -o myprog_instrumented

LLVM_PROFILE_FILE='profraw/myprog_%p.profraw' ./myprog_instrumented <args>
llvm-profdata merge -sparse profraw/*.profraw -o myprog.profdata
llvm-cov export -instr-profile=myprog.profdata myprog_instrumented \
  > myprog_cov.json
```

For a multi-object C/C++ project, compile every object with the same
`-funique-internal-linkage-names -fdebug-info-for-profiling -g` flags and
`-fprofile-instr-generate -fcoverage-mapping`. Using unique internal linkage
names consistently is important: it keeps local function symbols identical
between the instrumented build, the PGO build, and the coverage JSON.

### 2. Build the PGO-optimized profile binary with a BB address map

This is the binary Propeller computes the layout for; the converter reads its
`.llvm_bb_addr_map`, DWARF line table and machine code.

```bash
clang -O2 -g -fdebug-info-for-profiling -funique-internal-linkage-names \
  -fprofile-use=myprog.profdata -fbasic-block-address-map \
  myprog.c -fuse-ld=lld -Wl,-z,keep-text-section-prefix \
  -o myprog_pgo_profiled
```

### 3. Convert to `FREQUENCIES_PROTO`

```bash
ipgo2propeller convert \
  --profile myprog.profdata --cov-binary myprog_instrumented \
  --binary myprog_pgo_profiled \
  --out myprog.frequencies.pb \
  --text-out myprog.frequencies.txtproto \
  --stats --top 10
```

`--profile` + `--cov-binary` invokes `llvm-cov export` internally (looked up as
`$LLVM_COV` or on `PATH`, or pass `--llvm-cov`). To avoid rerunning coverage
export, save the JSON once and use `--cov-json myprog_cov.json` instead, as
the workflow does.

The `.pb` file is the Propeller input. The `.txtproto` file is a human-readable
debug dump only and must **not** be passed to `generate_propeller_profiles`.

### 4. Generate Propeller cc/ld profiles

```bash
generate_propeller_profiles \
  --binary=myprog_pgo_profiled \
  --profile=myprog.frequencies.pb \
  --profile_type=FREQUENCIES_PROTO \
  --cc_profile=myprog_cc_profile.txt \
  --ld_profile=myprog_ld_profile.txt
```

### 5. Rebuild with PGO + Propeller

```bash
clang -O2 -g -fdebug-info-for-profiling -funique-internal-linkage-names \
  -fprofile-use=myprog.profdata \
  -fbasic-block-sections=list=myprog_cc_profile.txt \
  myprog.c -fuse-ld=lld \
  -Wl,--symbol-ordering-file=myprog_ld_profile.txt \
  -Wl,--no-warn-symbol-ordering \
  -Wl,-z,keep-text-section-prefix \
  -o myprog_pgo_propeller
```

With ThinLTO/FullLTO, also pass the equivalent `-Wl,--lto-basic-block-sections=...`
(or `-Wl,--lto-basic-block-address-map` when producing the profile binary), as
in Propeller's `ArtifactEvaluation/Scripts/optimize_clang.sh`.

## CLI reference

```
ipgo2propeller convert --binary TARGET --out OUT.pb [input options] [reporting]
```

| Option | Description |
| --- | --- |
| `--binary PATH` | Target ELF (executable or DSO) built with `-fbasic-block-address-map -g -fdebug-info-for-profiling -funique-internal-linkage-names`. Required. |
| `--out PATH` | Output binary `BranchFrequenciesProto`. Required. |
| `--profile PATH` | Merged LLVM instrumentation profile (`.profdata`). Required unless `--cov-json` is used. |
| `--cov-binary PATH` | Instrumented binary used to collect `--profile`. Required with `--profile`. |
| `--llvm-cov PATH` | `llvm-cov` executable (default `$LLVM_COV` or `PATH`). |
| `--cov-json PATH` | Pre-generated `llvm-cov export` JSON; skips running `llvm-cov`. |
| `--text-out PATH` | Optional human-readable textproto dump. |
| `--stats` | Print conversion statistics, warnings and flow summary to stderr. |
| `--dump-bbs` | Dump per-basic-block inferred counts (with `--stats`). |
| `--top N` | Print the `N` hottest taken edges (with `--stats`). |
| `--quiet` | Suppress the normal progress line. |
| `--max-exhaustive-jumps N` | Functions with up to `N` conditional branches use exhaustive branch-orientation search (default `10`). |
| `--max-descent-passes N` | Coordinate-descent passes for larger functions (default `12`). |

Exit status is `0` on success, `1` on converter/input errors, and `2` for CLI
usage errors.

## Output format

Propeller reads `FREQUENCIES_PROTO` files with
`google::protobuf::ParseFromIstream`, i.e. binary protobuf wire format of
`propeller/branch_frequencies.proto`:

```proto
message TakenBranchCount {
  uint64 source = 1;   // branch/call/ret instruction address
  uint64 dest   = 2;   // taken destination address
  int64  count  = 3;
}
message NotTakenBranchCount {
  uint64 address = 1;  // conditional branch instruction address
  int64  count   = 2;
}
message BranchFrequenciesProto {
  repeated TakenBranchCount     taken_counts     = 1;
  repeated NotTakenBranchCount  not_taken_counts = 2;
}
```

The encoder is implemented directly in `ipgo2propeller/proto.py` (no `protoc`
or edition-2023 runtime needed). Output is deterministic: entries are sorted by
address and duplicate edges are merged.

## Continuous integration

Two GitHub Actions workflows are included:

- **`.github/workflows/ci.yml`** runs on every push and pull request:
  - `pytest` on Ubuntu (Python 3.10, 3.12, 3.13) and Windows (Python 3.13),
    plus CLI and `workflow/run_workflow.sh` syntax/help smoke checks.
  - `linux-ipgo`: installs Clang/LLD/LLVM 20 from `apt.llvm.org`, runs the
    real workflow with `STOP_AFTER=convert` against `examples/bench.c`
    (instrumented build, `.profraw` collection, PGO profile binary with
    `.llvm_bb_addr_map`, conversion to `bench.frequencies.pb`), validates the
    decoded protobuf, and uploads the generated artifacts.
- **`.github/workflows/propeller-e2e.yml`** runs on pushes to `main`, pull
  requests, a weekly schedule, and `workflow_dispatch`. It installs LLVM 23 and
  the prebuilt's runtime libraries, verifies
  `tools/prebuilt/linux-x86_64/SHA256SUMS`, checks with `ldd` that all shared
  libraries resolve, and runs the full `workflow/run_workflow.sh` pipeline with
  the committed prebuilt: conversion for both the PGO and No-PGO analysis
  binaries, Propeller cc/ld profile generation for each, four-way rebuild
  (#1 baseline, #2 PGO+Propeller, #3 PGO-only, #4 Propeller-only),
  identical-output check, layout dumps, and interleaved wall-clock benchmark.
  It validates the generated files and uploads both sets of protobufs and
  profiles, timings, layout dumps, built benchmark binaries, and
  `benchmark_summary.txt`. It does **not** compile llvm-propeller.

## Tests and local verification

```bash
python -m pip install -e ".[dev]"
python -m pytest -q
```

The test-suite covers:

- `tests/test_proto.py` — varint encoding, deterministic wire bytes, unknown
  field skipping, truncation/error handling, textproto and file round-trips.
- `tests/test_bbaddrmap.py` — synthetic `.llvm_bb_addr_map` v4/v5 payloads
  (multi-range functions, callsite offsets, hashes, PGO-analysis payloads) and
  shape checks on the committed fixture.
- `tests/test_coverage.py` — `llvm-cov export` JSON ingestion, region/branch
  matching, line/column containment.
- `tests/test_disasm.py` — x86-64/AArch64 branch, call, return and jump-table
  classification, including LLVM/GCC AArch64 switch-table sequences.
- `tests/test_crosswalk.py` — Hamilton apportionment, name matching with
  `<file>:` prefixes and `.__uniq.<hash>` suffixes, duplicate local names, and
  AArch64 jump-table resolution and unresolved-jump accounting.
- `tests/test_frequencies.py` — branch/jump/call/return/noreturn/jump-table
  edge emission.
- `tests/test_integration.py` — CLI end-to-end conversion on the committed
  fixture, statistics, balanced branches, jump-table allocation and hot/cold
  counts, plus an oracle mirroring Propeller's
  `FrequenciesBranchAggregator::InferFallthroughs` to verify that the emitted
  edges make Propeller infer exactly the flow model's fallthroughs.

The fixture is:

- `tests/fixtures/fixture.elf` — Linux x86-64 ELF built from `fixture.c` with
  `-O2 -g -fdebug-info-for-profiling -funique-internal-linkage-names
  -fbasic-block-address-map` (14 functions, 62 basic blocks).
- `tests/fixtures/fixture_cov.json.gz` — compressed `llvm-cov export` JSON
  collected from a natively run instrumented build of the same source.
- `tests/fixtures/fixture.c` — the fixture source.

On this fixture the converter matches 13/14 functions (`_start` is unmatched
hand-written assembly), all 62 basic blocks, 18/18 conditional branches, 13/13
direct calls (17 synthesized return edges), 1 tail call, and 1 resolved
eight-target jump table. The only warnings are the unmatched `_start` and a
known loop-rotation flow residual in the small `handle_d` loop; counts remain
exactly flow-balanced.

### Verification status

- All 75 tests pass on Windows with Python 3.13 against the committed
  cross-compiled Linux ELF and real instrumentation profile JSON.
- The converter output was decoded back into `BranchFrequenciesProto` and
  checked byte-for-byte round-trip.
- `workflow/run_workflow.sh` was syntax-checked with `bash -n` and its
  `--help` output was exercised.
- The full Linux pipeline runs in GitHub Actions on `ubuntu-24.04`:
  - `ci.yml` (`linux-ipgo`) runs the LLVM 20 conversion-only smoke test.
  - `propeller-e2e.yml` runs the complete four-way pipeline with the
    committed prebuilt and Clang/LLD/LLVM 23.1.8. In run
    [`51032290069`](https://github.com/irqshake/ipgo2propeller/actions/runs/51032290069)
    the PGO converter emitted 85 taken edges and 21 not-taken branches (71
    basic blocks, 14/14 functions), and `generate_propeller_profiles` parsed
    them into 14 CFGs, 71 nodes, and 108 edges while improving its ext-TSP
    layout score (+1.4% intra-function, +0.8% inter-function). For #4, the
    No-PGO converter emitted 86 taken edges and 25 not-taken branches (70
    basic blocks, 14/14 functions), and `generate_propeller_profiles` parsed
    them into 14 CFGs and 70 nodes while improving its ext-TSP layout score
    (+13.8% intra-function, +19.9% inter-function). All four binaries produced
    the same output checksum (`7529e461`).
  - Layout dumps confirm the rebuilds were applied: the baseline has one
    `.text` section with functions in source order; #3 PGO-only has PGO's own
    `.text` + `.text.hot` split (large cold functions in `.text`, `main` and
    handlers in `.text.hot`, still source order) without Propeller profiles.
    #2 PGO+Propeller and #4 Propeller-only each have `.text`, `.text.hot`, and
    `.text.split`; #2's `nm -n` symbol order matches `bench_ld_profile.txt`
    and #4's matches `bench_no_pgo_ld_profile.txt` exactly (`main`,
    `handle_c`, `handle_d`, `handle_e`, `e_hot`, `handle_f`, `cold_cleanup`,
    `e_cold`, `handle_a`, `handle_b`, `chain_a`..`chain_d`, then `main.cold`
    in `.text.split`). Section sizes: baseline `.text` 0x489c; #3 PGO-only
    `.text` 0x1932 + `.text.hot` 0x2f3c; #2 `.text` 0xec + `.text.hot` 0x475c
    + `.text.split` 0x31; #4 `.text` 0xec + `.text.hot` 0x478c + `.text.split`
    0x25.
  - Four-way benchmark (7 interleaved, rotating-order rounds at 10,000,000
    iterations on `examples/bench.c`):

    | Config | Median (ms) | Mean (ms) | Stdev (ms) | Speedup vs #1 | Rounds won |
    | --- | ---: | ---: | ---: | ---: | ---: |
    | #1 baseline (No PGO + No Propeller) | 279.65 | 279.65 | 0.76 | — | — |
    | #2 PGO+Propeller (PGO + our profile) | 270.55 | 270.90 | 1.00 | 1.034x | 7/7 |
    | #3 PGO-only (PGO + No Propeller) | 278.91 | 279.21 | 0.66 | 1.003x | 5/7 |
    | #4 Propeller-only (No PGO + matched profile) | 279.27 | 279.27 | 0.54 | 1.001x | 6/7 |

    **#2 vs #3 = 1.031x (7/7 rounds)** and **#2 vs #4 = 1.032x (7/7 rounds)**.
    With matching No-PGO profiles, #4 was essentially flat versus baseline
    (1.001x, 6/7 rounds), avoiding the earlier regression when a PGO-derived
    cc profile was applied to a non-PGO build. On this workload PGO alone
    (#3 vs #1) was +0.3% and PGO+Propeller (#2 vs #1) was +3.4%. This is a
    small demo workload, and absolute times and ratios vary across CI runners;
    treat the percentages as a pipeline sanity check, not a general speedup
    claim.

## Limitations and notes

- **ELF only**, for x86-64 and AArch64. The target must contain
  `.llvm_bb_addr_map` (compile with `-fbasic-block-address-map` and link with a
  recent `lld`). Mach-O and PE are not supported.
- **Jump tables**: the common x86-64 PIC pattern (`lea` table base, indexed
  4-byte relative or 8-byte absolute load, `add` base, indirect `jmp`) is
  resolved. Common AArch64 LLVM and GCC switch tables are also resolved:
  `adrp`+`add` (or `adr`) table address, an `adr` target anchor, indexed
  `ldrb`/`ldrh`/`ldrsw`/`ldr` loads with zero/sign-extended 1/2/4-byte entries,
  scaled `add` (`lsl #2`, `sxtb`/`sxth`/`sxtw`), and `br`; absolute 8-byte
  pointer tables (`ldr xN` + `br xN`) are handled as well. Other indirect-jump
  shapes (for example unindexed computed branches, `movz`/`movk`
  large-code-model table bases, or tables reached through a GOT/literal load)
  are counted in `unresolved-jumps` in `--stats` and are not given synthetic
  edges.
- **Profile/binary coherence**: the `.profdata` counters must come from the same
  source and optimization/linkage flags as the target profile binary. Use
  `-funique-internal-linkage-names` on both the instrumented and PGO builds.
  Compiler-version or flag differences that change function symbols, inlining
  or layout make the crosswalk less accurate
  (`--stats` reports matched/unmatched functions and branches).
- **Program-entry functions**: Propeller infers fallthroughs from incoming
  taken edges. A function entered from outside the profiled binary (e.g. `main`
  invoked by libc startup, or a function called from unmatched `_start`) has no
  synthetic incoming call edge. Propeller may therefore infer zero/negative
  fallthrough on its entry chain. This is inherent to Propeller's inference
  from branch frequencies, not a flow imbalance in the converter; all functions
  reached through direct calls in the profile balance exactly.
- **Instrumentation vs. sampling**: this uses frontend source counters rather
  than hardware branch records, so it captures outcomes of frontend-instrumented
  branches rather than arbitrary machine branches from library code. Code in
  external libraries and PLT stubs is not scored by the converter; call/return
  edges still pass weight through external calls to keep the caller balanced.
- **Loop rotation / tail duplication**: optimized machine loops can have more or
  fewer test blocks than the source branch. Source outcome ratios are reused
  across matching jumps and flow conservation corrects block counts; a residual
  warning may appear when the approximation cannot fit every direct count
  exactly.

## Repository layout

```
ipgo2propeller/       Python package
  bbaddrmap.py        .llvm_bb_addr_map decoder (versions 2-5)
  elf.py              ELF sections, symbols, DWARF line table, BB map view
  coverage.py         llvm-cov export ingestion + region/branch matching
  disasm.py           capstone disassembly, terminators, calls, x86/AArch64 jump tables
  crosswalk.py        name matching, source-to-machine crosswalk, flow solver
  frequencies.py      Propeller edge emission, call/return synthesis
  proto.py            BranchFrequenciesProto binary encode/decode, textproto
  cli.py              `ipgo2propeller convert` CLI
examples/bench.c      Layout-sensitive Linux benchmark workload
workflow/run_workflow.sh  End-to-end Linux iPGO -> Propeller workflow
tools/prebuilt/linux-x86_64/  Prebuilt generate_propeller_profiles, libcrypto.so.4, metadata
.github/workflows/    CI and Propeller E2E workflows
tests/                Unit/integration tests and committed fixture
```
