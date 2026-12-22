/*
 * bench.c -- small, layout-sensitive workload for the iPGO -> Propeller demo.
 *
 * Usage: ./bench [iterations]      (default: 20000000)
 *
 * Every build variant prints the same checksum, so the benchmark harness can
 * verify that layout changes did not alter program semantics.
 *
 * Shape of the workload:
 *   - a hot dispatch loop that calls a set of noinline handlers with a fixed
 *     zipf-like mix (60/20/12/6/2 selection buckets),
 *   - each handler has data-dependent branches with strongly biased outcomes
 *     and large cold fallback blocks (BULK) that bloat the cold code,
 *   - a chain of small hot helpers (bench_chain_a -> ... -> bench_chain_d)
 *     that is meant to be laid out together by Propeller,
 *   - an almost-never-executed cleanup function with lots of cold code.
 *
 * The branch mix is deterministic, so the profiling run and the benchmark run
 * exercise the same paths.
 */
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

#if defined(_MSC_VER)
#define NOINLINE __declspec(noinline)
#define UNLIKELY(x) (x)
#else
#define NOINLINE __attribute__((noinline))
#define UNLIKELY(x) __builtin_expect(!!(x), 0)
#endif

static uint64_t rng_state = 0x9e3779b97f4a7c15ULL;

static inline uint64_t next_rand(void) {
  uint64_t x = rng_state;
  x ^= x << 13;
  x ^= x >> 7;
  x ^= x << 17;
  rng_state = x;
  return x;
}

/* Bulk arithmetic: makes cold paths genuinely large without being foldable. */
#define MIX2(v) do { (v) ^= (v) << 13; (v) += 0x9e3779b9u; (v) ^= (v) >> 17; } while (0)
#define MIX8(v) do { MIX2(v); MIX2(v); MIX2(v); MIX2(v); MIX2(v); MIX2(v); MIX2(v); MIX2(v); } while (0)
#define MIX32(v) do { MIX8(v); MIX8(v); MIX8(v); MIX8(v); } while (0)
#define BULK(v) do { MIX32(v); (v) += 0x7f4a7c15u; MIX32(v); } while (0)

/* ------------------------------------------------------------------------- */
/* Hot call chain: four small functions that should end up next to each other */
/* ------------------------------------------------------------------------- */

NOINLINE static uint32_t bench_chain_d(uint32_t v) {
  return (v * 2654435761u) ^ (v >> 15);
}

NOINLINE static uint32_t bench_chain_c(uint32_t v) {
  return bench_chain_d(v + 0x9e37u) + (v << 5);
}

NOINLINE static uint32_t bench_chain_b(uint32_t v) {
  return bench_chain_c(v ^ 0x5bd1e995u) + 0x7f4a7c15u;
}

NOINLINE static uint32_t bench_chain_a(uint32_t v) {
  return bench_chain_b(v * 1664525u + 1013904223u) ^ (v >> 3);
}

/* ------------------------------------------------------------------------- */
/* Hot handlers (30% / 20% / 15% / 12% / 11% / 8% / 3% / 1% of iterations)    */
/* ------------------------------------------------------------------------- */

NOINLINE static uint32_t bench_handle_a(uint32_t v) {
  if (UNLIKELY(v >= 0xe0000000u)) {          /* cold sanity path */
    BULK(v);
    v ^= 0x5bd1e995u;
    BULK(v);
    return v;
  }
  if (v & 1u) {
    v = v * 1664525u + 1013904223u;
  } else {
    v = (v ^ (v >> 9)) + 0x9e3779b9u;
  }
  if (UNLIKELY((v & 0x7ffu) == 0x7ffu)) {    /* ~1/2048: cold bulky tail */
    BULK(v);
    return ~v;
  }
  return v ^ (v >> 11);
}

NOINLINE static uint32_t bench_handle_b(uint32_t v) {
  switch ((v >> 29) & 7u) {
    case 0:  return (v << 3) ^ 0x1111u;
    case 1:  return (v >> 5) + 0x2222u;
    case 2:  return (v * 33u) ^ (v >> 7);
    case 3:  return v + bench_chain_a(v);
    case 4:  return (v ^ 0x4444u) * 9u;
    case 5:  return (v << 1) + bench_chain_a(v >> 3);
    case 6:  BULK(v); return v ^ 0x6666u;
    default: BULK(v); BULK(v); return v + 0x7777u;
  }
}

NOINLINE static uint32_t bench_handle_c(uint32_t v) {
  if (v & 0x100u) {
    v += 0x01234567u;
  } else if (UNLIKELY((v & 0xffffu) < 0x40u)) {   /* rare */
    BULK(v);
    v ^= 0xbeefu;
  } else {
    v ^= v >> 13;
  }
  if (UNLIKELY(v == 0xdeadbeefu)) {                /* almost never */
    BULK(v);
    BULK(v);
  }
  return v + 17u;
}

NOINLINE static uint32_t bench_handle_d(uint32_t v) {
  unsigned n = (v & 7u) == 0u ? 4u : 1u;
  for (unsigned i = 0; i < n; i++) {
    v = v * 1103515245u + 12345u;
    if (UNLIKELY((v & 0xffu) == 0u)) {
      BULK(v);
    }
  }
  return v ^ (v >> 16);
}

NOINLINE static uint32_t bench_e_hot(uint32_t v) {
  return (v ^ (v >> 8)) + 0x55u;
}

NOINLINE static uint32_t bench_e_cold(uint32_t v) {
  BULK(v);
  BULK(v);
  return v * 3u + 1u;
}

NOINLINE static uint32_t bench_handle_e(uint32_t v) {
  if (UNLIKELY((v & 0x3fu) == 0x3fu)) {      /* ~1/64 */
    return bench_e_cold(v);
  }
  return bench_e_hot(v) ^ (v << 2);
}

NOINLINE static uint32_t bench_handle_f(uint32_t v) {
  uint32_t t = (v ^ (v >> 15)) * 2246822519u;
  if (t & 0x80000000u) {
    t ^= 0x27d4eb2fu;
  }
  if (UNLIKELY((t & 0x3ffu) == 0x3ffu)) {    /* ~1/1024 */
    BULK(t);
    return t + v;
  }
  return t - (t >> 7);
}

/* ------------------------------------------------------------------------- */
/* Cold cleanup: ~1% of iterations, large body                                 */
/* ------------------------------------------------------------------------- */

NOINLINE static uint32_t bench_cold_cleanup(uint32_t v) {
  BULK(v);
  if (v & 1u) {
    BULK(v);
    v ^= 0xaaaaaaaau;
  } else {
    BULK(v);
    v += 0x55555555u;
  }
  if ((v & 15u) == 0u) {
    BULK(v);
  }
  return v;
}

int main(int argc, char **argv) {
  uint64_t iters = 20000000ULL;
  if (argc > 1) {
    iters = strtoull(argv[1], NULL, 0);
  }

  uint32_t acc = 0x13579bdfu;
  for (uint64_t i = 0; i < iters; i++) {
    uint64_t r = next_rand();
    unsigned sel = (unsigned)((r >> 32) % 100u);
    uint32_t v = (uint32_t)r ^ acc;

    if (sel < 30) {
      acc += bench_handle_a(v);
    } else if (sel < 50) {
      acc ^= bench_handle_b(v);
    } else if (sel < 65) {
      acc += bench_handle_c(v);
    } else if (sel < 77) {
      acc ^= bench_handle_d(v);
    } else if (sel < 88) {
      acc += bench_handle_e(v);
    } else if (sel < 96) {
      acc ^= bench_handle_f(v);
    } else if (sel < 99) {
      acc += bench_chain_a(v);
    } else {
      acc ^= bench_cold_cleanup(v);
    }
    acc = (acc << 7) | (acc >> 25);
  }

  printf("iterations=%llu checksum=%08x\n", (unsigned long long)iters, acc);
  return 0;
}
