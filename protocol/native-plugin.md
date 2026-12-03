# Native Plugin & GPU Verification (Optional)

Use this card **only** when a task touches C, C++, GPU kernel sources, build
manifests, or native media plugins (`write_scope` or `test_scope` includes
native files). Pure Python tasks skip this card cleanly.

## Host vs Remote Split

- **Fast local host checks (x86/host):** compilation with strict warnings
  (`-Wall -Wextra -Werror`), static analysis (`clang-tidy`, `cppcheck`), static
  anti-pattern audit (`sf native audit`), unit tests under Address/Undefined/Leak
  and Thread sanitizers (`ASan`/`UBSan`/`TSan`), and `sf native soak` harness.
- **Target hardware GPU & media checks (remote hardware via `sf remote`):**
  hardware-targeted kernel builds (`ptxas` register/spill checks), GPU memory &
  race sanitizers (`compute-sanitizer`), plugin ABI & registration inspection
  (`sf native abi`, `gst-inspect-1.0`), media buffer leak tracing
  (`GST_TRACERS=leaks`), multi-minute hardware soak (RSS, open FDs, swap, FPS,
  thermals via `tegrastats`), and GPU kernel/timeline profiling (`nsys`, `ncu`,
  `trtexec`). Never run commands against a `protected: true` production remote.

## Mandatory Craft Guardrails (Native C / C++ / GPU / Media Plugins)

1. **RAII owns every native resource.** Wrap raw buffer maps, device pointers,
   file descriptors, and mutexes in small scope guards so early returns never
   leak buffers or locks.
2. **Exception firewall on C entrypoints.** Never let a C++ exception escape an
   `extern "C"` plugin symbol; catch at the boundary and return clean status.
3. **Stream-ordered async execution.** Never call blocking whole-device sync
   (`cudaDeviceSynchronize`) inside streaming callbacks or pad probes — sync on
   the plugin's `cudaStream_t` and keep unified zero-copy buffers (`NVMM`).
4. **Always check kernel launches.** Every kernel launch checks
   `cudaGetLastError()` immediately and avoids local-memory register spills.
5. **No stalls or creeping leaks.** Run a multi-minute soak test before shipping
   any media/plugin change: zero leaked buffers, zero FD growth, flat
   post-warmup RSS slope, zero swap pressure, and bounded end-to-end latency.

## Native Tooling Commands

```sh
python3 $PACK/tools/sf.py native check [--remote <name>]
python3 $PACK/tools/sf.py native audit <paths...> [--embedded] [--strict]
python3 $PACK/tools/sf.py native abi <lib.so> [--remote <name>] [--require-symbol <sym>]
python3 $PACK/tools/sf.py native run <ptxas|sanitizer|gst-leaks|nsys|ncu|tegrastats> [--remote <name>] -- <cmd...>
python3 $PACK/tools/sf.py native soak [--duration 120] [--remote <name>] -- <cmd...>
python3 $PACK/tools/sf.py remote probe [<name>]
```

- Inline exception only when genuinely justified (name the reason cleanly):
  `// sf-native: ignore <rule-id>`.
- When running GCC ThreadSanitizer (`-fsanitize=thread`) on Linux kernels with
  high PIE ASLR (`FATAL: ThreadSanitizer: unexpected memory mapping`), wrap the
  binary with `setarch $(uname -m) -R <bin>`.
- When `sf native` gates run inside `$SWARM_WB`, parsed JSON receipts are
  written into `<PACK>/tmp/wb/<wb-id>/artifacts/receipts/`.
