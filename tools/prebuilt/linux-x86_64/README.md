# Prebuilt `generate_propeller_profiles` (Linux x86-64)

This directory contains a prebuilt `generate_propeller_profiles` binary that is
used by `workflow/run_workflow.sh` and GitHub Actions instead of building
LLVM/Propeller from source.

## Provenance

Neither `google/llvm-propeller` nor `llvm/llvm-project` publishes official
prebuilt binaries of `generate_propeller_profiles` (the upstream repository has
no releases or prebuilt artifacts, and Propeller's tools are not part of the
LLVM release tools). This binary is therefore extracted unmodified from a
distribution package that builds the upstream `google/llvm-propeller` source:

- Package: CachyOS `llvm-propeller` `20260727.e81e4fe45bf-2`
  (`https://mirror.cachyos.org/repo/x86_64/cachyos/llvm-propeller-20260727.e81e4fe45bf-2-x86_64.pkg.tar.zst`)
- Upstream source: `google/llvm-propeller` commit
  `e81e4fe45bfb60fd018df97fbf3788659421980c` (2026-07-27)
- Extracted file: `usr/bin/generate_propeller_profiles` ->
  `generate_propeller_profiles` (unmodified, permissions set to executable)
- Size: 24,903,368 bytes
- SHA-256:
  `989c6901f7936363d65a84a805dd89c275b1f7c5b71b9a79992ad45c11549efe`

See `metadata.json` for package checksums and full details.

## Bundled runtime library

The CachyOS binary is dynamically linked against `libcrypto.so.4` (OpenSSL 4).
Ubuntu 24.04 only provides OpenSSL 3 (`libcrypto.so.3`), so the matching unmodified
library from the Arch Linux `openssl` 4.1.1-1 package is bundled at
`lib/libcrypto.so.4`:

- `https://archlinux.org/packages/core/x86_64/openssl/download/`
- SHA-256:
  `18054ceab01fb11f262db5581812fb05869343b1ef7725e101960fd15d145c6f`

`workflow/run_workflow.sh` prepends this `lib/` directory to `LD_LIBRARY_PATH`
automatically when it selects the prebuilt binary. To run the binary directly:

```bash
LD_LIBRARY_PATH=tools/prebuilt/linux-x86_64/lib \
  tools/prebuilt/linux-x86_64/generate_propeller_profiles --help
```

On Ubuntu 24.04 install the remaining runtime dependencies with:

```bash
sudo apt-get install -y libelf1t64 zlib1g libbrotli1 libzstd1
```

The binary requires glibc >= 2.38, GLIBCXX >= 3.4.32, `libelf.so.1`, and
`libz.so.1`; `lib/libcrypto.so.4` also uses `libbrotlidec.so.1`,
`libbrotlienc.so.1`, and `libzstd.so.1`.

## Verification

From the repository root:

```bash
sha256sum -c tools/prebuilt/linux-x86_64/SHA256SUMS
```

## Licensing

- `LICENSE-llvm-propeller.txt` is the Apache-2.0 license from the
  `google/llvm-propeller` package.
- `lib/LICENSE-OpenSSL.txt` is the Apache-2.0 license from the Arch Linux
  OpenSSL package.

## Updating

To refresh, download a newer distribution package built from
`google/llvm-propeller`, extract `usr/bin/generate_propeller_profiles`, update
`metadata.json`, `SHA256SUMS`, and this README, and re-run the Propeller E2E
workflow. Do not rebuild LLVM/Propeller in CI.
