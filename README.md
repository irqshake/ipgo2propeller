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
  instrumented build → `.profdata` → `FREQUENCIES_PROTO` →
  `generate_propeller_profiles` → PGO+Propeller rebuild → benchmark.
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
   multiple `ret` blocks, noreturn functions, and x86-64 relative/absolute
   jump tables are emitted as Propeller taken-branch edges. Calls and their
   return edges balance the block weights Propeller uses to infer fallthroughs.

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
  - Prefer the same LLVM revision for clang/lld/llvm-cov and the LLVM linked
    into `generate_propeller_profiles`; `.llvm_bb_addr_map` encodings evolve
    across releases. The CI workflows install Clang/LLD/LLVM 20 from
    `apt.llvm.org`.

### Prebuilt `generate_propeller_profiles`

`tools/prebuilt/linux-x86_64/` contains:

- `generate_propeller_profiles` — stripped 64-bit Linux ELF executable built
  from `google/llvm-propeller` at the pinned commit recorded in
  `metadata.json`.
- `metadata.json` — Propeller commit, LLVM commit fetched by Propeller's CMake,
  build date, size and SHA-256.
- `generate_propeller_profiles.sha256` — checksum verified by the E2E workflow
  before use (`sha256sum -c tools/prebuilt/linux-x86_64/generate_propeller_profiles.sha256`).
- `README.md` — generated notes for the prebuilt.

The E2E workflow and `workflow/run_workflow.sh` use this binary directly, so a
normal CI run does not build LLVM or Propeller. To refresh it, trigger the
**Build Propeller Prebuilt** workflow (`.github/workflows/build-propeller-prebuilt.yml`)
with the desired `propeller_commit` and `update_main=true` (the default).
That workflow builds `generate_propeller_profiles` against Propeller's pinned
LLVM, strips it, uploads an artifact, and commits the updated directory to
`main`. ccache is cached between builds.

To build manually instead:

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
is on `PATH`:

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
`workflow-out/` (override with `OUT_DIR`). It runs nine stages:

1. Build an instrumented binary:
   `-O2 -g -fdebug-info-for-profiling -funique-internal-linkage-names
   -fprofile-instr-generate -fcoverage-mapping`.
2. Run the workload, merge `.profraw` files with `llvm-profdata`, and export
   source regions/branches with `llvm-cov export`.
3. Build the PGO-optimized **profile binary** with `-fprofile-use=...`
   `-fbasic-block-address-map` and unique internal linkage names.
4. Convert the instrumentation profile into `bench.frequencies.pb` with
   `ipgo2propeller convert`.
5. Run `generate_propeller_profiles --profile_type=FREQUENCIES_PROTO` to
   produce the compiler (`cc_profile`) and linker (`ld_profile`) profiles.
6. Build a plain **PGO-only baseline** with the same flags (without the BB
   address map or Propeller profiles) for a fair comparison.
7. Rebuild with `-fprofile-use=... -fbasic-block-sections=list=<cc_profile>`
   and link with lld `--symbol-ordering-file=<ld_profile>
   --no-warn-symbol-ordering`.
8. Verify both binaries print the same checksum.
9. Run wall-clock timings (min/median/mean, speedup) and, with
   `USE_PERF_STAT=1`, `perf stat` hardware counters.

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
| `BENCH_RUNS` / `BENCH_WARMUP` | `7` / `1` | Timed repetitions / warmups |
| `LDFLAGS_COMMON` | `-Wl,-z,keep-text-section-prefix` | Extra common linker flags |
| `USE_PERF_STAT` | `0` | Set to `1` to add `perf stat` |
| `PERF_EVENTS` | cycles, instructions, branches, branch-misses, L1-icache-misses, iTLB-misses | `perf stat` events |
| `STOP_AFTER` | unset | Set to `convert` to stop after step 4 and skip `generate_propeller_profiles` (used by the CI smoke test) |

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

Three GitHub Actions workflows are included:

- **`.github/workflows/ci.yml`** runs on every push and pull request:
  - `pytest` on Ubuntu (Python 3.10, 3.12, 3.13) and Windows (Python 3.13),
    plus CLI and `workflow/run_workflow.sh` syntax/help smoke checks.
  - `linux-ipgo`: installs Clang/LLD/LLVM 20 from `apt.llvm.org`, runs the
    real workflow with `STOP_AFTER=convert` against `examples/bench.c`
    (instrumented build, `.profraw` collection, PGO profile binary with
    `.llvm_bb_addr_map`, conversion to `bench.frequencies.pb`), validates the
    decoded protobuf, and uploads the generated artifacts.
- **`.github/workflows/propeller-e2e.yml`** runs on pushes to `main`, pull
  requests and `workflow_dispatch`. It installs LLVM 20, verifies the committed
  prebuilt `generate_propeller_profiles` checksum, and runs the full
  `workflow/run_workflow.sh` pipeline: conversion, Propeller cc/ld profile
  generation, PGO-only vs PGO+Propeller rebuild, identical-output check, and
  wall-clock benchmark. It validates the generated files and uploads the
  protobuf, profiles, and `benchmark_summary.txt`. It does **not** compile
  llvm-propeller.
- **`.github/workflows/build-propeller-prebuilt.yml`** is a manual workflow
  (`workflow_dispatch`) that builds `generate_propeller_profiles` from a
  selected `google/llvm-propeller` commit against Propeller's pinned LLVM,
  strips it, uploads an artifact, and (when `update_main=true`) commits the
  updated binary, metadata, checksum, and README to
  `tools/prebuilt/linux-x86_64/` on `main`. ccache is cached between builds.
  Use it to refresh the prebuilt binary when updating Propeller.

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
  classification.
- `tests/test_crosswalk.py` — Hamilton apportionment, name matching with
  `<file>:` prefixes and `.__uniq.<hash>` suffixes, duplicate local names.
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

### What was verified locally

- All 75 tests pass on Windows with Python 3.13 against the committed
  cross-compiled Linux ELF and real instrumentation profile JSON.
- The converter output was decoded back into `BranchFrequenciesProto` and
  checked byte-for-byte round-trip.
- `workflow/run_workflow.sh` was syntax-checked with `bash -n` and its
  `--help` output was exercised.
- The full Linux end-to-end pipeline (building/running the instrumented Linux
  binary, `generate_propeller_profiles`, Propeller relink and benchmarks)
  requires the Linux LLVM/Propeller toolchain and was not executed in this
  Windows development environment.

## Limitations and notes

- **ELF only**, for x86-64 and AArch64. The target must contain
  `.llvm_bb_addr_map` (compile with `-fbasic-block-address-map` and link with a
  recent `lld`). Mach-O and PE are not supported.
- **Jump tables**: the common x86-64 PIC pattern (`lea` table base, indexed
  4-byte relative or 8-byte absolute load, `add` base, indirect `jmp`) is
  resolved. Other indirect-jump shapes and AArch64 jump tables are reported as
  unresolved in `--stats` and are not given synthetic edges.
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
  disasm.py           capstone disassembly, terminators, calls, x86 jump tables
  crosswalk.py        name matching, source-to-machine crosswalk, flow solver
  frequencies.py      Propeller edge emission, call/return synthesis
  proto.py            BranchFrequenciesProto binary encode/decode, textproto
  cli.py              `ipgo2propeller convert` CLI
examples/bench.c      Layout-sensitive Linux benchmark workload
workflow/run_workflow.sh  End-to-end Linux iPGO -> Propeller workflow
tools/prebuilt/linux-x86_64/  Committed prebuilt generate_propeller_profiles
.github/workflows/    CI, Propeller E2E, and prebuilt-builder workflows
tests/                Unit/integration tests and committed fixture
```
