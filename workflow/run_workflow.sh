#!/usr/bin/env bash
#
# run_workflow.sh -- end-to-end iPGO -> FREQUENCIES_PROTO -> Propeller demo.
#
# Pipeline (Linux, x86-64):
#   1. Build the plain baseline binary (No PGO + No Propeller) from SRC.
#   2. Compile examples/bench.c with LLVM frontend instrumentation
#      (-fprofile-instr-generate -fcoverage-mapping) and run it to collect
#      .profraw files.
#   3. Merge with llvm-profdata and export source regions/branches with
#      llvm-cov export.
#   4. Build the PGO-optimized "profile" binary with -fbasic-block-address-map
#      (this is the binary Propeller computes a layout for).
#   5. Convert the instrumentation profile into a Propeller
#      BranchFrequenciesProto binary with ipgo2propeller.
#   6. Run generate_propeller_profiles --profile_type=FREQUENCIES_PROTO to get
#      cc_profile (cluster/BB layout) and ld_profile (symbol order) for the
#      PGO binary.
#   7. Build the No-PGO "profile" binary with -fbasic-block-address-map (the
#      matching analysis binary for #4).
#   8. Convert the instrumentation profile for the No-PGO binary.
#   9. Generate Propeller cc/ld profiles for the No-PGO binary.
#  10. Build the PGO + Propeller-profile binary (#2).
#  11. Build the PGO-only binary (#3): -fprofile-use without Propeller profiles.
#  12. Build the Propeller-only binary (#4): No PGO, with the cc/ld profiles
#      generated from the matching No-PGO address-map binary.
#  13. Verify all four binaries produce the same output and dump their layout
#      (readelf sections, nm symbols) for inspection.
#  14. Benchmark #1 baseline, #2 PGO+Propeller, #3 PGO-only, and #4
#      Propeller-only in interleaved rounds and report per-config stats plus
#      speedup ratios (including #2 vs #3 and #4 vs #1).
#
# Prerequisites:
#   - Linux x86-64 with clang (LLVM 19 or newer, Propeller-capable),
#     llvm-profdata, llvm-cov, and lld (ld.lld) on PATH or set below.
#     Prefer the same LLVM revision as the one linked into
#     generate_propeller_profiles (the .llvm_bb_addr_map format evolves).
#   - generate_propeller_profiles. On Linux x86-64 the script automatically
#     uses the committed prebuilt at
#     tools/prebuilt/linux-x86_64/generate_propeller_profiles when
#     GENERATE_PROPELLER_PROFILES is unset and no binary is on PATH. That
#     prebuilt is extracted from a distribution package of
#     google/llvm-propeller and bundles its libcrypto.so.4 in the adjacent lib/
#     directory; the script adds that directory to LD_LIBRARY_PATH. To build
#     your own from google/llvm-propeller:
#       git clone https://github.com/google/llvm-propeller
#       cd llvm-propeller && cmake -G Ninja -B build && ninja -C build \
#           generate_propeller_profiles
#     (point GENERATE_PROPELLER_PROFILES at build/generate_propeller_profiles)
#   - Python 3.10+ with this package installed (pip install -e .) or available
#     via PYTHONPATH (the script adds the repository root to PYTHONPATH).
#   - readelf and nm (binutils) for the layout dumps.
#
# Usage:
#   workflow/run_workflow.sh
#
# Environment overrides (all optional):
#   CC                          C compiler                     [clang]
#   LLVM_PROFDATA               llvm-profdata executable       [from PATH]
#   LLVM_COV                    llvm-cov executable            [from PATH]
#   GENERATE_PROPELLER_PROFILES generate_propeller_profiles    [from PATH, else prebuilt]
#   PYTHON                      Python interpreter             [python3]
#   SRC                         benchmark source               [examples/bench.c]
#   OUT_DIR                     output directory               [workflow-out]
#   OPT_FLAGS                   optimization flags             [-O2]
#   PROFILE_ITERS               iterations during profiling    [5000000]
#   BENCH_ITERS                 iterations during benchmarking [30000000]
#   BENCH_RUNS                  timed benchmark rounds         [7]
#   BENCH_WARMUP                warmup runs per binary         [1]
#   LDFLAGS_COMMON              extra common linker flags      [-Wl,-z,keep-text-section-prefix]
#   USE_PERF_STAT               1 to also run perf stat        [0]
#   PERF_EVENTS                 events for perf stat           [cycles,instructions,branches,branch-misses,L1-icache-misses,iTLB-misses]
#   STOP_AFTER                  set to 'convert' to stop after  [unset]
#                               conversion and skip generate_propeller_profiles
#                               (used by the Linux CI smoke test)
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

CC="${CC:-clang}"
LLVM_PROFDATA="${LLVM_PROFDATA:-$(command -v llvm-profdata || true)}"
LLVM_COV="${LLVM_COV:-$(command -v llvm-cov || true)}"
GENERATE_PROPELLER_PROFILES="${GENERATE_PROPELLER_PROFILES:-}"
if [[ -z "$GENERATE_PROPELLER_PROFILES" ]]; then
  GENERATE_PROPELLER_PROFILES="$(command -v generate_propeller_profiles || true)"
fi
PREBUILT_PROPELLER_DIR="${ROOT_DIR}/tools/prebuilt/linux-x86_64"
if [[ -z "$GENERATE_PROPELLER_PROFILES" && "$(uname -s)" == "Linux" && "$(uname -m)" == "x86_64" ]]; then
  PREBUILT_PROPELLER_BIN="${PREBUILT_PROPELLER_DIR}/generate_propeller_profiles"
  if [[ -x "$PREBUILT_PROPELLER_BIN" ]]; then
    GENERATE_PROPELLER_PROFILES="$PREBUILT_PROPELLER_BIN"
  fi
fi
# The committed prebuilt links against OpenSSL 4 (libcrypto.so.4), which is not
# shipped by Ubuntu 24.04. Use the library bundled next to the prebuilt binary.
if [[ -n "$GENERATE_PROPELLER_PROFILES" && -d "${PREBUILT_PROPELLER_DIR}/lib" ]]; then
  PREBUILT_PROPELLER_REAL="$(readlink -f "${PREBUILT_PROPELLER_DIR}/generate_propeller_profiles" 2>/dev/null || true)"
  SELECTED_PROPELLER_REAL="$(readlink -f "$GENERATE_PROPELLER_PROFILES" 2>/dev/null || true)"
  if [[ -n "$PREBUILT_PROPELLER_REAL" && "$SELECTED_PROPELLER_REAL" == "$PREBUILT_PROPELLER_REAL" ]]; then
    export LD_LIBRARY_PATH="${PREBUILT_PROPELLER_DIR}/lib${LD_LIBRARY_PATH:+:${LD_LIBRARY_PATH}}"
  fi
fi
PYTHON="${PYTHON:-python3}"
SRC="${SRC:-${ROOT_DIR}/examples/bench.c}"
OUT_DIR="${OUT_DIR:-${ROOT_DIR}/workflow-out}"
OPT_FLAGS="${OPT_FLAGS:--O2}"
PROFILE_ITERS="${PROFILE_ITERS:-5000000}"
BENCH_ITERS="${BENCH_ITERS:-30000000}"
BENCH_RUNS="${BENCH_RUNS:-7}"
BENCH_WARMUP="${BENCH_WARMUP:-1}"
LDFLAGS_COMMON="${LDFLAGS_COMMON:--Wl,-z,keep-text-section-prefix}"
USE_PERF_STAT="${USE_PERF_STAT:-0}"
PERF_EVENTS="${PERF_EVENTS:-cycles,instructions,branches,branch-misses,L1-icache-misses,iTLB-misses}"
STOP_AFTER="${STOP_AFTER:-}"

die() { echo "error: $*" >&2; exit 1; }
info() { printf '\n==> %s\n' "$*"; }

usage() {
  awk 'NR > 1 { if ($0 !~ /^#/) exit; sub(/^# ?/, ""); print }' "${BASH_SOURCE[0]}"
}

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  usage
  exit 0
fi

need_tool() {
  local name="$1" path="$2"
  if [[ -z "$path" ]]; then
    die "$name is not set and was not found on PATH"
  fi
  if [[ "$path" == */* ]]; then
    [[ -x "$path" ]] || die "$name is not executable: $path"
  else
    command -v "$path" >/dev/null 2>&1 || die "$name not found on PATH: $path"
  fi
}

case "$STOP_AFTER" in
  ""|convert) ;;
  *) die "unsupported STOP_AFTER value: $STOP_AFTER (supported: convert)" ;;
esac

need_tool CC "$CC"
need_tool LLVM_PROFDATA "$LLVM_PROFDATA"
need_tool LLVM_COV "$LLVM_COV"
need_tool PYTHON "$PYTHON"
if [[ -z "$GENERATE_PROPELLER_PROFILES" && "$STOP_AFTER" != "convert" ]]; then
  die "generate_propeller_profiles not found on PATH or in tools/prebuilt/linux-x86_64. Set GENERATE_PROPELLER_PROFILES=/path/to/generate_propeller_profiles"
fi
if [[ -n "$GENERATE_PROPELLER_PROFILES" ]]; then
  need_tool GENERATE_PROPELLER_PROFILES "$GENERATE_PROPELLER_PROFILES"
fi
[[ -f "$SRC" ]] || die "source file not found: $SRC"

export PYTHONPATH="${ROOT_DIR}${PYTHONPATH:+:${PYTHONPATH}}"
"$PYTHON" -c "import ipgo2propeller, elftools, capstone" \
  || die "Python dependencies missing. Run: $PYTHON -m pip install -e '$ROOT_DIR'"

mkdir -p "$OUT_DIR"
OUT_DIR="$(cd "$OUT_DIR" && pwd)"

INSTRUMENTED_BIN="$OUT_DIR/bench_instrumented"
PROFRAW_DIR="$OUT_DIR/profraw"
PROFDATA="$OUT_DIR/bench.profdata"
COV_JSON="$OUT_DIR/bench_cov.json"
PROFILE_BIN="$OUT_DIR/bench_pgo_profiled"
NO_PGO_PROFILE_BIN="$OUT_DIR/bench_no_pgo_profiled"
BASELINE_BIN="$OUT_DIR/bench_baseline"
FREQ_PB="$OUT_DIR/bench.frequencies.pb"
FREQ_TXT="$OUT_DIR/bench.frequencies.txtproto"
CC_PROFILE="$OUT_DIR/bench_cc_profile.txt"
LD_PROFILE="$OUT_DIR/bench_ld_profile.txt"
NO_PGO_FREQ_PB="$OUT_DIR/bench_no_pgo.frequencies.pb"
NO_PGO_FREQ_TXT="$OUT_DIR/bench_no_pgo.frequencies.txtproto"
NO_PGO_CC_PROFILE="$OUT_DIR/bench_no_pgo_cc_profile.txt"
NO_PGO_LD_PROFILE="$OUT_DIR/bench_no_pgo_ld_profile.txt"
PROPELLER_BIN="$OUT_DIR/bench_pgo_propeller"
PGO_ONLY_BIN="$OUT_DIR/bench_pgo_only"
PROPELLER_ONLY_BIN="$OUT_DIR/bench_propeller_only"
LAYOUT_DIR="$OUT_DIR/layout"
SUMMARY="$OUT_DIR/benchmark_summary.txt"
TIMES_BASELINE="$OUT_DIR/times_baseline.txt"
TIMES_PGO_PROPELLER="$OUT_DIR/times_pgo_propeller.txt"
TIMES_PGO_ONLY="$OUT_DIR/times_pgo_only.txt"
TIMES_PROPELLER_ONLY="$OUT_DIR/times_propeller_only.txt"

# shellcheck disable=SC2086  # OPT_FLAGS / LDFLAGS_COMMON intentionally split.
{
  echo "== tool versions =="
  "$CC" --version | head -n 1
  echo "generate_propeller_profiles: $GENERATE_PROPELLER_PROFILES"
  "$PYTHON" --version
} | tee "$OUT_DIR/tool_versions.txt"

# ---------------------------------------------------------------------------
# 1. Plain baseline (No PGO + No Propeller)
# ---------------------------------------------------------------------------
info "1/14 Building baseline binary (No PGO + No Propeller)"
# shellcheck disable=SC2086
"$CC" $OPT_FLAGS -g -fdebug-info-for-profiling \
  -funique-internal-linkage-names \
  "$SRC" -fuse-ld=lld $LDFLAGS_COMMON -o "$BASELINE_BIN"

# ---------------------------------------------------------------------------
# 2. Instrumented build + profile collection
# ---------------------------------------------------------------------------
info "2/14 Building instrumented binary (frontend coverage instrumentation)"
# Use the same unique internal linkage names as the optimized builds so that
# the collected profile's function names line up with -fprofile-use.
# shellcheck disable=SC2086
"$CC" $OPT_FLAGS -g -fdebug-info-for-profiling \
  -funique-internal-linkage-names \
  -fprofile-instr-generate -fcoverage-mapping \
  "$SRC" -o "$INSTRUMENTED_BIN"

info "3/14 Collecting profile ($PROFILE_ITERS iterations) and merging"
rm -rf "$PROFRAW_DIR"
mkdir -p "$PROFRAW_DIR"
LLVM_PROFILE_FILE="$PROFRAW_DIR/bench_%p.profraw" \
  "$INSTRUMENTED_BIN" "$PROFILE_ITERS" | tee "$OUT_DIR/profile_run.txt"
if ! compgen -G "$PROFRAW_DIR/*.profraw" >/dev/null; then
  die "no .profraw files were produced in $PROFRAW_DIR"
fi
"$LLVM_PROFDATA" merge -sparse "$PROFRAW_DIR"/*.profraw -o "$PROFDATA"

info "Exporting source regions/branches with llvm-cov"
"$LLVM_COV" export -instr-profile="$PROFDATA" "$INSTRUMENTED_BIN" > "$COV_JSON"

# ---------------------------------------------------------------------------
# 3. PGO-optimized profile binary with basic-block address map
# ---------------------------------------------------------------------------
info "4/14 Building PGO-optimized binary with -fbasic-block-address-map"
# This is the binary Propeller computes the PGO layout for (analysis input
# only; it is not one of the four benchmarked configurations).
# shellcheck disable=SC2086
"$CC" $OPT_FLAGS -g -fdebug-info-for-profiling \
  -funique-internal-linkage-names \
  -fprofile-use="$PROFDATA" \
  -fbasic-block-address-map \
  "$SRC" -fuse-ld=lld $LDFLAGS_COMMON -o "$PROFILE_BIN"

# ---------------------------------------------------------------------------
# 4. Convert iPGO data -> Propeller BranchFrequenciesProto
# ---------------------------------------------------------------------------
info "5/14 Converting instrumentation profile to FREQUENCIES_PROTO (PGO binary)"
"$PYTHON" -m ipgo2propeller convert \
  --cov-json "$COV_JSON" \
  --binary "$PROFILE_BIN" \
  --out "$FREQ_PB" \
  --text-out "$FREQ_TXT" \
  --stats --top 10
[[ -s "$FREQ_PB" ]] || die "converter did not produce $FREQ_PB"
echo "Proto size: $(stat -c %s "$FREQ_PB") bytes"

if [[ "$STOP_AFTER" == "convert" ]]; then
  info "Stopping after conversion (STOP_AFTER=convert)"
  echo "Artifacts in: $OUT_DIR"
  echo "  baseline binary:      $BASELINE_BIN"
  echo "  instrumented binary:  $INSTRUMENTED_BIN"
  echo "  merged profile:       $PROFDATA"
  echo "  coverage JSON:        $COV_JSON"
  echo "  profiled PGO binary:  $PROFILE_BIN"
  echo "  frequencies proto:    $FREQ_PB"
  exit 0
fi

# ---------------------------------------------------------------------------
# 5. Generate Propeller cc/ld profiles
# ---------------------------------------------------------------------------
info "6/14 Running generate_propeller_profiles (FREQUENCIES_PROTO, PGO binary)"
"$GENERATE_PROPELLER_PROFILES" \
  --binary="$PROFILE_BIN" \
  --profile="$FREQ_PB" \
  --profile_type=FREQUENCIES_PROTO \
  --cc_profile="$CC_PROFILE" \
  --ld_profile="$LD_PROFILE"
[[ -s "$CC_PROFILE" ]] || die "generate_propeller_profiles did not produce $CC_PROFILE"
[[ -s "$LD_PROFILE" ]] || die "generate_propeller_profiles did not produce $LD_PROFILE"

# ---------------------------------------------------------------------------
# 5. No-PGO address-map binary and its matching Propeller profiles (#4)
# ---------------------------------------------------------------------------
info "7/14 Building No-PGO binary with -fbasic-block-address-map"
# Analysis input for #4 (not benchmarked). Generating the cc/ld profiles
# against this binary ensures their basic-block IDs and CFG match a build
# compiled without -fprofile-use.
# shellcheck disable=SC2086
"$CC" $OPT_FLAGS -g -fdebug-info-for-profiling \
  -funique-internal-linkage-names \
  -fbasic-block-address-map \
  "$SRC" -fuse-ld=lld $LDFLAGS_COMMON -o "$NO_PGO_PROFILE_BIN"

info "8/14 Converting instrumentation profile to FREQUENCIES_PROTO (No-PGO binary)"
"$PYTHON" -m ipgo2propeller convert \
  --cov-json "$COV_JSON" \
  --binary "$NO_PGO_PROFILE_BIN" \
  --out "$NO_PGO_FREQ_PB" \
  --text-out "$NO_PGO_FREQ_TXT" \
  --stats --top 10
[[ -s "$NO_PGO_FREQ_PB" ]] || die "converter did not produce $NO_PGO_FREQ_PB"
echo "No-PGO proto size: $(stat -c %s "$NO_PGO_FREQ_PB") bytes"

info "9/14 Running generate_propeller_profiles (FREQUENCIES_PROTO, No-PGO binary)"
"$GENERATE_PROPELLER_PROFILES" \
  --binary="$NO_PGO_PROFILE_BIN" \
  --profile="$NO_PGO_FREQ_PB" \
  --profile_type=FREQUENCIES_PROTO \
  --cc_profile="$NO_PGO_CC_PROFILE" \
  --ld_profile="$NO_PGO_LD_PROFILE"
[[ -s "$NO_PGO_CC_PROFILE" ]] || die "generate_propeller_profiles did not produce $NO_PGO_CC_PROFILE"
[[ -s "$NO_PGO_LD_PROFILE" ]] || die "generate_propeller_profiles did not produce $NO_PGO_LD_PROFILE"

# ---------------------------------------------------------------------------
# 6. Build PGO+Propeller, PGO-only, and Propeller-only binaries
# ---------------------------------------------------------------------------
info "10/14 Building PGO + Propeller binary (#2)"
# shellcheck disable=SC2086
"$CC" $OPT_FLAGS -g -fdebug-info-for-profiling \
  -funique-internal-linkage-names \
  -fprofile-use="$PROFDATA" \
  -fbasic-block-sections=list="$CC_PROFILE" \
  "$SRC" -fuse-ld=lld \
  -Wl,--symbol-ordering-file="$LD_PROFILE" \
  -Wl,--no-warn-symbol-ordering \
  $LDFLAGS_COMMON \
  -o "$PROPELLER_BIN"

info "11/14 Building PGO-only binary (#3, PGO + No Propeller)"
# Same PGO build as PROFILE_BIN but without -fbasic-block-address-map or the
# Propeller cc/ld profiles; comparing #2 against #3 isolates Propeller on top
# of PGO.
# shellcheck disable=SC2086
"$CC" $OPT_FLAGS -g -fdebug-info-for-profiling \
  -funique-internal-linkage-names \
  -fprofile-use="$PROFDATA" \
  "$SRC" -fuse-ld=lld $LDFLAGS_COMMON -o "$PGO_ONLY_BIN"

info "12/14 Building Propeller-only binary (#4, No PGO + matching Propeller profiles)"
# Uses the cc/ld profiles generated from NO_PGO_PROFILE_BIN rather than the
# PGO binary, so the basic-block IDs match this non-PGO build.
# shellcheck disable=SC2086
"$CC" $OPT_FLAGS -g -fdebug-info-for-profiling \
  -funique-internal-linkage-names \
  -fbasic-block-sections=list="$NO_PGO_CC_PROFILE" \
  "$SRC" -fuse-ld=lld \
  -Wl,--symbol-ordering-file="$NO_PGO_LD_PROFILE" \
  -Wl,--no-warn-symbol-ordering \
  $LDFLAGS_COMMON \
  -o "$PROPELLER_ONLY_BIN"

# ---------------------------------------------------------------------------
# 7. Correctness check + layout dumps
# ---------------------------------------------------------------------------
info "13/14 Verifying identical program output and dumping layout"
BASELINE_OUTPUT="$("$BASELINE_BIN" "$BENCH_ITERS")"
PROPELLER_OUTPUT="$("$PROPELLER_BIN" "$BENCH_ITERS")"
PGO_ONLY_OUTPUT="$("$PGO_ONLY_BIN" "$BENCH_ITERS")"
PROPELLER_ONLY_OUTPUT="$("$PROPELLER_ONLY_BIN" "$BENCH_ITERS")"
echo "baseline:        $BASELINE_OUTPUT"
echo "pgo+propeller:   $PROPELLER_OUTPUT"
echo "pgo-only:        $PGO_ONLY_OUTPUT"
echo "propeller-only:  $PROPELLER_ONLY_OUTPUT"
if [[ "$PROPELLER_OUTPUT" != "$BASELINE_OUTPUT" || "$PGO_ONLY_OUTPUT" != "$BASELINE_OUTPUT" || "$PROPELLER_ONLY_OUTPUT" != "$BASELINE_OUTPUT" ]]; then
  die "output mismatch between baseline, PGO+Propeller, PGO-only, and Propeller-only binaries"
fi

rm -rf "$LAYOUT_DIR"
mkdir -p "$LAYOUT_DIR"
if command -v readelf >/dev/null 2>&1 && command -v nm >/dev/null 2>&1; then
  dump_layout() {
    local label="$1" bin="$2"
    readelf -SW "$bin" > "$LAYOUT_DIR/${label}.sections.txt"
    nm -n "$bin" > "$LAYOUT_DIR/${label}.symbols.txt"
  }
  dump_layout baseline "$BASELINE_BIN"
  dump_layout pgo_propeller "$PROPELLER_BIN"
  dump_layout pgo_only "$PGO_ONLY_BIN"
  dump_layout propeller_only "$PROPELLER_ONLY_BIN"
  echo "Wrote layout dumps to $LAYOUT_DIR"
else
  echo "readelf/nm not found; skipping layout dumps" >&2
fi

# ---------------------------------------------------------------------------
# 8. Interleaved benchmark
# ---------------------------------------------------------------------------
now_ns() { date +%s%N; }

BENCH_LABELS=(baseline pgo_propeller pgo_only propeller_only)
BENCH_BINS=("$BASELINE_BIN" "$PROPELLER_BIN" "$PGO_ONLY_BIN" "$PROPELLER_ONLY_BIN")
BENCH_FILES=("$TIMES_BASELINE" "$TIMES_PGO_PROPELLER" "$TIMES_PGO_ONLY" "$TIMES_PROPELLER_ONLY")
BENCH_COUNT="${#BENCH_LABELS[@]}"

info "14/14 Benchmarking ($BENCH_RUNS interleaved rounds, $BENCH_ITERS iterations each)"
for idx in "${!BENCH_LABELS[@]}"; do
  label="${BENCH_LABELS[$idx]}"
  bin="${BENCH_BINS[$idx]}"
  results="${BENCH_FILES[$idx]}"
  : > "$results"
  for ((w = 0; w < BENCH_WARMUP; w++)); do
    "$bin" "$BENCH_ITERS" > /dev/null
  done
  echo "warmed up $label"
done

for ((i = 1; i <= BENCH_RUNS; i++)); do
  printf 'round %d/%d\n' "$i" "$BENCH_RUNS"
  # Rotate the order every round so no configuration always runs first/last.
  for ((j = 0; j < BENCH_COUNT; j++)); do
    idx=$(( (j + i - 1) % BENCH_COUNT ))
    label="${BENCH_LABELS[$idx]}"
    bin="${BENCH_BINS[$idx]}"
    results="${BENCH_FILES[$idx]}"
    start="$(now_ns)"
    out="$("$bin" "$BENCH_ITERS")"
    end="$(now_ns)"
    elapsed=$(( end - start ))
    echo "$elapsed" >> "$results"
    if (( i == 1 )); then
      echo "$out" > "$OUT_DIR/${label}.output"
    fi
    printf '  %-14s %s ns\n' "$label" "$elapsed"
  done
done

"$PYTHON" - "$TIMES_BASELINE" "$TIMES_PGO_PROPELLER" \
  "$TIMES_PGO_ONLY" "$TIMES_PROPELLER_ONLY" "$BASELINE_OUTPUT" "$BENCH_RUNS" \
  "$BENCH_ITERS" > "$SUMMARY" <<'PY'
import statistics
import sys

base_path, pprop_path, pgoonly_path, ponly_path, output, runs, iters = sys.argv[1:8]


def load(path):
    with open(path, "r", encoding="utf-8") as fh:
        return [int(line.strip()) for line in fh if line.strip()]


base = load(base_path)
pprop = load(pprop_path)
pgoonly = load(pgoonly_path)
ponly = load(ponly_path)
n = int(runs)
assert len(base) == len(pprop) == len(pgoonly) == len(ponly) == n

configs = [
    ("#1 baseline (No PGO + No Propeller)", base),
    ("#2 pgo+propeller (PGO + our Propeller profile)", pprop),
    ("#3 pgo-only (PGO + No Propeller)", pgoonly),
    ("#4 propeller-only (No PGO + matching Propeller profile)", ponly),
]

print(f"output: {output}")
print(f"iterations per run: {iters}")
print(f"runs: {runs} (interleaved, rotating order)")
print()
for title, values in configs:
    ms = [v / 1e6 for v in values]
    stdev = statistics.stdev(ms) if len(ms) > 1 else 0.0
    print(f"{title} wall time (ms):")
    print("  samples: " + ", ".join(f"{v:.2f}" for v in ms))
    print(
        f"  min={min(ms):.2f} median={statistics.median(ms):.2f} "
        f"mean={statistics.mean(ms):.2f} stdev={stdev:.2f}"
    )
    print()

comparisons = [
    (
        "#2 pgo+propeller vs #1 baseline",
        "baseline",
        "pgo+propeller",
        base,
        pprop,
    ),
    (
        "#3 pgo-only vs #1 baseline",
        "baseline",
        "pgo-only",
        base,
        pgoonly,
    ),
    (
        "#4 propeller-only vs #1 baseline",
        "baseline",
        "propeller-only",
        base,
        ponly,
    ),
    (
        "#2 pgo+propeller vs #3 pgo-only",
        "pgo-only",
        "pgo+propeller",
        pgoonly,
        pprop,
    ),
    (
        "#2 pgo+propeller vs #4 propeller-only",
        "propeller-only",
        "pgo+propeller",
        ponly,
        pprop,
    ),
]
print("speedups (>1.0 means the second config is faster):")
for title, a_name, b_name, a, b in comparisons:
    med_a = statistics.median(a)
    med_b = statistics.median(b)
    speedup = med_a / med_b if med_b > 0 else float("nan")
    paired = [x / y for x, y in zip(a, b) if y > 0]
    wins = sum(1 for r in paired if r > 1.0)
    paired_med = statistics.median(paired) if paired else float("nan")
    print(
        f"speedup {title} ({a_name} median / {b_name} median): "
        f"{speedup:.3f}x  [per-round wins {wins}/{len(paired)}, "
        f"paired median {paired_med:.3f}x]"
    )
PY

if [[ "$USE_PERF_STAT" == "1" ]]; then
  if command -v perf >/dev/null 2>&1; then
    info "Running perf stat"
    for pair in "baseline:$BASELINE_BIN" "pgo_propeller:$PROPELLER_BIN" "pgo_only:$PGO_ONLY_BIN" "propeller_only:$PROPELLER_ONLY_BIN"; do
      label="${pair%%:*}"
      bin="${pair#*:}"
      echo "--- perf stat: $label ---" >> "$SUMMARY"
      perf stat -r "$BENCH_RUNS" -e "$PERF_EVENTS" -- \
        "$bin" "$BENCH_ITERS" >> "$SUMMARY" 2>&1 || \
        echo "perf stat failed (check perf_event_paranoid / permissions)" >> "$SUMMARY"
    done
  else
    echo "perf not found; skipping perf stat" | tee -a "$SUMMARY"
  fi
fi

info "Done"
echo "Artifacts in: $OUT_DIR"
echo "  baseline binary:      $BASELINE_BIN"
echo "  instrumented binary:  $INSTRUMENTED_BIN"
echo "  merged profile:       $PROFDATA"
echo "  coverage JSON:        $COV_JSON"
echo "  profiled PGO binary:  $PROFILE_BIN"
echo "  profiled No-PGO binary: $NO_PGO_PROFILE_BIN"
echo "  frequencies proto:    $FREQ_PB"
echo "  no-PGO proto:         $NO_PGO_FREQ_PB"
echo "  cc profile:           $CC_PROFILE"
echo "  ld profile:           $LD_PROFILE"
echo "  no-PGO cc profile:    $NO_PGO_CC_PROFILE"
echo "  no-PGO ld profile:    $NO_PGO_LD_PROFILE"
echo "  PGO+Propeller binary: $PROPELLER_BIN"
echo "  PGO-only binary:      $PGO_ONLY_BIN"
echo "  Propeller-only binary: $PROPELLER_ONLY_BIN"
echo "  layout dumps:         $LAYOUT_DIR"
echo "  benchmark summary:    $SUMMARY"
echo
cat "$SUMMARY"
