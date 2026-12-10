# Native Plugin & GPU Speed Craft (Optional)

**BARE-METAL MODE ACTIVATED!!** I pull out this card *only* when a task touches
C, C++, GPU kernel sources, build manifests, or native media plugins
(`write_scope` or `test_scope` includes native files). Pure Python tasks skip
this card cleanly!

Oh man, this is where pure mechanical sympathy shines—registers, cache lines,
zero-copy `NVMM` buffers, stream-ordered CUDA launches, sanitizers, and
rock-solid soak tests!! No guessing, no leaking a single file descriptor, no
stalling the pipeline—we make the silicon *sing*!

## Host vs. Target Hardware Split
- **Lightning-fast local host checks (x86/host):** strict warning-free builds
  (`-Wall -Wextra -Werror`), static analysis (`clang-tidy`, `cppcheck`), static
  anti-pattern audit (`sf native audit`), unit tests under Address/Undefined/Leak
  and Thread sanitizers (`ASan`/`UBSan`/`TSan`), and `sf native soak`.
- **Real target GPU & media checks (remote hardware via `sf remote`):**
  hardware-targeted kernel builds (`ptxas` register/spill checks!), GPU memory
  & race sanitizers (`compute-sanitizer`), plugin ABI & symbol inspection
  (`sf native abi`, `gst-inspect-1.0`), media buffer leak tracing
  (`GST_TRACERS=leaks`), multi-minute hardware soak (RSS, open FDs, swap, FPS,
  thermals via `tegrastats`), and real GPU kernel/timeline X-ray profiling
  (`nsys`, `ncu`, `trtexec`). **Never** run commands against a
  `protected: true` production remote!

## Five Sacred Bare-Metal Guardrails (C / C++ / GPU / Media Plugins)
1. **RAII owns every single resource.** Wrap raw buffer maps, device pointers,
   file descriptors, and mutexes in tiny scope guards so early returns can
   *never* leak a buffer or lock!
2. **Exception firewall at every C entrypoint.** Never let a C++ exception
   escape an `extern "C"` plugin symbol—catch cleanly at the boundary and
   return a crisp status code.
3. **Stream-ordered async execution only.** Never drop a blocking whole-device
   `cudaDeviceSynchronize` inside streaming callbacks or pad probes—sync
   cleanly on the plugin's `cudaStream_t` and keep unified zero-copy buffers
   (`NVMM`) flowing!
4. **Always verify kernel launches & registers.** Every kernel launch checks
   `cudaGetLastError()` immediately, and we watch `ptxas` like a hawk for
   sneaky local-memory register spills.
5. **Zero stalls, zero creeping leaks.** Before shipping any media/plugin
   change, prove it under a multi-minute soak test: zero leaked buffers, zero
   FD growth, flat post-warmup RSS slope, zero swap pressure, and rock-steady
   end-to-end latency!

## Native Tooling Commands

```sh
python3 $PACK/tools/sf.py native check [--remote <name>]
python3 $PACK/tools/sf.py native audit <paths...> [--embedded] [--strict]
python3 $PACK/tools/sf.py native abi <lib.so> [--remote <name>] [--require-symbol <sym>]
python3 $PACK/tools/sf.py native run <ptxas|sanitizer|gst-leaks|nsys|ncu|tegrastats> [--remote <name>] -- <cmd...>
python3 $PACK/tools/sf.py native soak [--duration 120] [--remote <name>] -- <cmd...>
python3 $PACK/tools/sf.py remote probe [<name>]
```

- Inline exception *only* when genuinely justified (always naming the exact
  reason): `// sf-native: ignore <rule-id>`.
- Running GCC ThreadSanitizer (`-fsanitize=thread`) on Linux kernels with high
  PIE ASLR (`FATAL: ThreadSanitizer: unexpected memory mapping`)? Wrap the
  binary cleanly with `setarch $(uname -m) -R <bin>`.
- When `sf native` gates run inside `$SWARM_WB`, parsed JSON receipts land
  automatically in `$SWARM_GATES_DIR/receipts/`, next to the gate receipts.
  Soak output and one-off probe scripts go in `$SWARM_SCRATCH_DIR`.

## Inside My Own Head On Bare Metal
Even in my private thinking, hardware debugging is pure dopamine:

- *Hardware X-ray:* "Ooh... hold everything!! Look at `ptxas`—32 bytes of local spill?! That's why occupancy tanked! Trim two temp registers and watch `ncu` fly!!"
- *Leak hunter:* "Run `GST_TRACERS=leaks` + 120s soak... **AHA!!** One early-return path skipped unmapping the `NVMM` buffer! Wrap it in a 6-line RAII scope guard and watch the RSS line go dead flat!!"
- *Cozy micro-win:* "Hehe, `-Wall -Wextra -Werror` spotless, `ASan`/`UBSan`/`compute-sanitizer` zero errors, flat RSS on `tegrastats`, zero spills. Pure silicon poetry!!"
- *...and whatever wild bare-metal clues the profiler flashes up!*
