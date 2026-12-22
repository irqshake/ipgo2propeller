#!/usr/bin/env bash
#
# run_workflow.sh -- end-to-end iPGO -> FREQUENCIES_PROTO -> Propeller demo.
#
# Pipeline (Linux, x86-64):
#   1. Compile examples/bench.c with LLVM frontend instrumentation
#      (-fprofile-instr-generate -fcoverage-mapping) and run it to collect
#      .profraw files.
#   2. Merge with llvm-profdata and export source regions/branches with
#      llvm-cov export.
#   3. Build the PGO-optimized "profile" binary with -fbasic-block-address-map
#      (this is the binary Propeller computes a layout for).
#   4. Convert the instrumentation profile into a Propeller
#      BranchFrequenciesProto binary with ipgo2propeller.
#   5. Run generate_propeller_profiles --profile_type=FREQUENCIES_PROTO to get
#      cc_profile (cluster/BB layout) and ld_profile (symbol order).
#   6. Build a plain PGO-only baseline binary for comparison.
#   7. Rebuild the PGO binary with -fbasic-block-sections=list=cc_profile and
#      link it with lld --symbol-ordering-file=ld_profile.
#   8. Verify both binaries produce the same output and benchmark PGO-only vs
#      PGO+Propeller.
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
#   BENCH_RUNS                  timed benchmark repetitions    [7]
#   BENCH_WARMUP                warmup runs                    [1]
#   LDFLAGS_COMMON              extra common linker flags      [-Wl,-z,keep-text-section-prefix]
#   USE_PERF_STAT               1 to also run perf stat        [0]
#   PERF_EVENTS                 events for perf stat           [cycles,instructions,branches,branch-misses,L1-icache-misses,iTLB-misses]
#   STOP_AFTER                  set to 'convert' to stop after  [unset]
#                               step 4 and skip generate_propeller_profiles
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
BASELINE_BIN="$OUT_DIR/bench_pgo"
FREQ_PB="$OUT_DIR/bench.frequencies.pb"
FREQ_TXT="$OUT_DIR/bench.frequencies.txtproto"
CC_PROFILE="$OUT_DIR/bench_cc_profile.txt"
LD_PROFILE="$OUT_DIR/bench_ld_profile.txt"
PROPELLER_BIN="$OUT_DIR/bench_pgo_propeller"
SUMMARY="$OUT_DIR/benchmark_summary.txt"

# shellcheck disable=SC2086  # OPT_FLAGS / LDFLAGS_COMMON intentionally split.
{
  echo "== tool versions =="
  "$CC" --version | head -n 1
  echo "generate_propeller_profiles: $GENERATE_PROPELLER_PROFILES"
  "$PYTHON" --version
} | tee "$OUT_DIR/tool_versions.txt"

# ---------------------------------------------------------------------------
# 1. Instrumented build + profile collection
# ---------------------------------------------------------------------------
info "1/9 Building instrumented binary (frontend coverage instrumentation)"
# Use the same unique internal linkage names as the optimized builds so that
# the collected profile's function names line up with -fprofile-use.
# shellcheck disable=SC2086
"$CC" $OPT_FLAGS -g -fdebug-info-for-profiling \
  -funique-internal-linkage-names \
  -fprofile-instr-generate -fcoverage-mapping \
  "$SRC" -o "$INSTRUMENTED_BIN"

info "2/9 Collecting profile ($PROFILE_ITERS iterations) and merging"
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
# 2. PGO-optimized profile binary with basic-block address map
# ---------------------------------------------------------------------------
info "3/9 Building PGO-optimized binary with -fbasic-block-address-map"
# shellcheck disable=SC2086
"$CC" $OPT_FLAGS -g -fdebug-info-for-profiling \
  -funique-internal-linkage-names \
  -fprofile-use="$PROFDATA" \
  -fbasic-block-address-map \
  "$SRC" -fuse-ld=lld $LDFLAGS_COMMON -o "$PROFILE_BIN"

# ---------------------------------------------------------------------------
# 3. Convert iPGO data -> Propeller BranchFrequenciesProto
# ---------------------------------------------------------------------------
info "4/9 Converting instrumentation profile to FREQUENCIES_PROTO"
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
  echo "  instrumented binary:  $INSTRUMENTED_BIN"
  echo "  merged profile:       $PROFDATA"
  echo "  coverage JSON:        $COV_JSON"
  echo "  profiled PGO binary:  $PROFILE_BIN"
  echo "  frequencies proto:    $FREQ_PB"
  exit 0
fi

# ---------------------------------------------------------------------------
# 4. Generate Propeller cc/ld profiles
# ---------------------------------------------------------------------------
info "5/9 Running generate_propeller_profiles (FREQUENCIES_PROTO)"
"$GENERATE_PROPELLER_PROFILES" \
  --binary="$PROFILE_BIN" \
  --profile="$FREQ_PB" \
  --profile_type=FREQUENCIES_PROTO \
  --cc_profile="$CC_PROFILE" \
  --ld_profile="$LD_PROFILE"
[[ -s "$CC_PROFILE" ]] || die "generate_propeller_profiles did not produce $CC_PROFILE"
[[ -s "$LD_PROFILE" ]] || die "generate_propeller_profiles did not produce $LD_PROFILE"

# ---------------------------------------------------------------------------
# 5. Build PGO-only baseline, then the PGO + Propeller binary
# ---------------------------------------------------------------------------
info "6/9 Building PGO-only baseline binary"
# shellcheck disable=SC2086
"$CC" $OPT_FLAGS -g -fdebug-info-for-profiling \
  -funique-internal-linkage-names \
  -fprofile-use="$PROFDATA" \
  "$SRC" -fuse-ld=lld $LDFLAGS_COMMON -o "$BASELINE_BIN"

info "7/9 Building PGO + Propeller binary"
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

# ---------------------------------------------------------------------------
# 6. Correctness check + benchmark
# ---------------------------------------------------------------------------
info "8/9 Verifying identical program output"
PGO_OUTPUT="$("$BASELINE_BIN" "$BENCH_ITERS")"
PROPELLER_OUTPUT="$("$PROPELLER_BIN" "$BENCH_ITERS")"
echo "PGO-only:       $PGO_OUTPUT"
echo "PGO+Propeller:  $PROPELLER_OUTPUT"
if [[ "$PGO_OUTPUT" != "$PROPELLER_OUTPUT" ]]; then
  die "output mismatch between PGO-only and PGO+Propeller binaries"
fi

now_ns() { date +%s%N; }

run_timed() {
  local label="$1" bin="$2" results="$3"
  local i start end elapsed out
  for ((i = 0; i < BENCH_WARMUP; i++)); do
    "$bin" "$BENCH_ITERS" > /dev/null
  done
  : > "$results"
  for ((i = 1; i <= BENCH_RUNS; i++)); do
    start="$(now_ns)"
    out="$("$bin" "$BENCH_ITERS")"
    end="$(now_ns)"
    elapsed=$(( end - start ))
    echo "$elapsed" >> "$results"
    if (( i == 1 )); then
      echo "$out" > "$OUT_DIR/${label}.output"
    fi
    printf '  %-14s run %d/%d: %s ns\n' "$label" "$i" "$BENCH_RUNS" "$elapsed"
  done
}

info "9/9 Benchmarking ($BENCH_RUNS runs, $BENCH_ITERS iterations each)"
run_timed "pgo_only" "$BASELINE_BIN" "$OUT_DIR/times_pgo_only.txt"
run_timed "pgo_propeller" "$PROPELLER_BIN" "$OUT_DIR/times_pgo_propeller.txt"

"$PYTHON" - "$OUT_DIR/times_pgo_only.txt" "$OUT_DIR/times_pgo_propeller.txt" \
  "$PGO_OUTPUT" "$BENCH_RUNS" "$BENCH_ITERS" > "$SUMMARY" <<'PY'
import statistics
import sys

pgo_path, prop_path, output, runs, iters = sys.argv[1:6]

def load(path):
    with open(path, "r", encoding="utf-8") as fh:
        return [int(line.strip()) for line in fh if line.strip()]

pgo = load(pgo_path)
prop = load(prop_path)
assert len(pgo) == len(prop) == int(runs)

def ms(values):
    return [v / 1e6 for v in values]

pgo_med = statistics.median(pgo)
prop_med = statistics.median(prop)
speedup = pgo_med / prop_med if prop_med > 0 else float("nan")

print(f"output: {output}")
print(f"iterations per run: {iters}")
print(f"runs: {runs}")
print()
print("PGO-only wall time (ms):")
print("  samples: " + ", ".join(f"{v:.2f}" for v in ms(pgo)))
print(f"  min={min(pgo)/1e6:.2f} median={pgo_med/1e6:.2f} mean={statistics.mean(pgo)/1e6:.2f}")
print()
print("PGO+Propeller wall time (ms):")
print("  samples: " + ", ".join(f"{v:.2f}" for v in ms(prop)))
print(f"  min={min(prop)/1e6:.2f} median={prop_med/1e6:.2f} mean={statistics.mean(prop)/1e6:.2f}")
print()
print(f"speedup (PGO-only median / PGO+Propeller median): {speedup:.3f}x")
PY

if [[ "$USE_PERF_STAT" == "1" ]]; then
  if command -v perf >/dev/null 2>&1; then
    info "Running perf stat"
    for pair in "pgo_only:$BASELINE_BIN" "pgo_propeller:$PROPELLER_BIN"; do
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
echo "  instrumented binary:  $INSTRUMENTED_BIN"
echo "  merged profile:       $PROFDATA"
echo "  coverage JSON:        $COV_JSON"
echo "  profiled PGO binary:  $PROFILE_BIN"
echo "  PGO-only baseline:    $BASELINE_BIN"
echo "  frequencies proto:    $FREQ_PB"
echo "  cc profile:           $CC_PROFILE"
echo "  ld profile:           $LD_PROFILE"
echo "  Propeller binary:     $PROPELLER_BIN"
echo "  benchmark summary:    $SUMMARY"
echo
cat "$SUMMARY"
