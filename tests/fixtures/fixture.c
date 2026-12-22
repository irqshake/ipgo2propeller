/* Freestanding layout-sensitive fixture used for local converter experiments.
 * Builds either as a Linux ELF (for BB-address-map / DWARF / disassembly) or
 * as a Windows PE that collects an LLVM instrumentation profile. */
typedef unsigned int uint32_t;
typedef unsigned long long uint64_t;

#if defined(_WIN32)
#define NOINLINE __declspec(noinline)
#else
#define NOINLINE __attribute__((noinline))
#endif

#define MIX2(v) do { (v) ^= (v) << 13; (v) += 0x9e3779b9u; (v) ^= (v) >> 17; } while (0)
#define MIX8(v) do { MIX2(v); MIX2(v); MIX2(v); MIX2(v); MIX2(v); MIX2(v); MIX2(v); MIX2(v); } while (0)
#define BULK(v) do { MIX8(v); MIX8(v); (v) += 0x7f4a7c15u; MIX8(v); } while (0)

static uint64_t rng_state = 0x9e3779b97f4a7c15ULL;

static uint64_t next_rand(void) {
  uint64_t x = rng_state;
  x ^= x << 13;
  x ^= x >> 7;
  x ^= x << 17;
  rng_state = x;
  return x;
}

NOINLINE static uint32_t chain_d(uint32_t v) {
  return (v * 2654435761u) ^ (v >> 15);
}

NOINLINE static uint32_t chain_c(uint32_t v) {
  return chain_d(v + 0x9e37u) + (v << 5);
}

NOINLINE static uint32_t chain_b(uint32_t v) {
  return chain_c(v ^ 0x5bd1e995u) + 0x7f4a7c15u;
}

NOINLINE static uint32_t chain_a(uint32_t v) {
  return chain_b(v * 1664525u + 1013904223u) ^ (v >> 3);
}

NOINLINE static uint32_t handle_a(uint32_t v) {
  if (v >= 0xe0000000u) {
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
  if ((v & 0x7ffu) == 0x7ffu) {
    BULK(v);
    return ~v;
  }
  return v ^ (v >> 11);
}

NOINLINE static uint32_t handle_b(uint32_t v) {
  switch ((v >> 29) & 7u) {
    case 0: return (v << 3) ^ 0x1111u;
    case 1: return (v >> 5) + 0x2222u;
    case 2: return (v * 33u) ^ (v >> 7);
    case 3: return v + chain_a(v);
    case 4: return (v ^ 0x4444u) * 9u;
    case 5: return (v << 1) + chain_a(v >> 3);
    case 6: BULK(v); return v ^ 0x6666u;
    default: BULK(v); BULK(v); return v + 0x7777u;
  }
}

NOINLINE static uint32_t handle_c(uint32_t v) {
  if (v & 0x100u) {
    v += 0x01234567u;
  } else if ((v & 0xffffu) < 0x40u) {
    BULK(v);
    v ^= 0xbeefu;
  } else {
    v ^= v >> 13;
  }
  if (v == 0xdeadbeefu) {
    BULK(v);
    BULK(v);
  }
  return v + 17u;
}

NOINLINE static uint32_t handle_d(uint32_t v) {
  unsigned n = (v & 7u) == 0u ? 4u : 1u;
  for (unsigned i = 0; i < n; i++) {
    v = v * 1103515245u + 12345u;
    if ((v & 0xffu) == 0u) {
      BULK(v);
    }
  }
  return v ^ (v >> 16);
}

NOINLINE static uint32_t e_hot(uint32_t v) { return (v ^ (v >> 8)) + 0x55u; }

NOINLINE static uint32_t e_cold(uint32_t v) {
  BULK(v);
  BULK(v);
  return v * 3u + 1u;
}

NOINLINE static uint32_t handle_e(uint32_t v) {
  if ((v & 0x3fu) == 0x3fu) return e_cold(v);
  return e_hot(v) ^ (v << 2);
}

NOINLINE static uint32_t cold_cleanup(uint32_t v) {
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

NOINLINE uint32_t run_workload(uint64_t iters) {
  uint32_t acc = 0x13579bdfu;
  for (uint64_t i = 0; i < iters; i++) {
    uint64_t r = next_rand();
    unsigned sel = (unsigned)((r >> 32) % 100u);
    uint32_t v = (uint32_t)r ^ acc;
    if (sel < 30) acc += handle_a(v);
    else if (sel < 50) acc ^= handle_b(v);
    else if (sel < 65) acc += handle_c(v);
    else if (sel < 77) acc ^= handle_d(v);
    else if (sel < 88) acc += handle_e(v);
    else if (sel < 97) acc += chain_a(v);
    else acc ^= cold_cleanup(v);
    acc = (acc << 7) | (acc >> 25);
  }
  return acc;
}

#if defined(_WIN32)
int __llvm_profile_write_file(void);

int main(void) {
  volatile uint32_t result = run_workload(4000000ULL);
  (void)result;
  return __llvm_profile_write_file() != 0;
}
#else
void _start(void) {
  volatile uint32_t result = run_workload(4000000ULL);
  (void)result;
  register long code __asm__("rdi") = 0;
  __asm__ volatile("syscall" : : "a"(60L), "D"(code) : "rcx", "r11", "memory");
  __builtin_unreachable();
}
#endif
