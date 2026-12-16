# Native Plugin & GPU Playbook (Optional)

Use this card only when `write_scope` or `test_scope` includes C, C++, GPU
kernel sources, build manifests, or native media plugins (`native_mode` in the
brief). Pure Python tasks skip it. Run everything against `SWARM_WORKDIR`; when
`SWARM_SIDECAR_ROOT` is set, keep only native code and ordinary tests in the
target repo and leak zero design/spec/feature files.

## Host vs. Target Hardware

- **Local host (x86/host):** strict warning-free builds (`-Wall -Wextra
  -Werror`), static analysis (`clang-tidy`, `cppcheck`), static anti-pattern
  audit (`sf native audit`), unit tests under Address/Undefined/Leak and Thread
  sanitizers (`ASan`/`UBSan`/`LSan`/`TSan`), and `sf native soak`.
- **Target GPU and media hardware via `sf remote`:** targeted kernel builds with
  register/spill checks (`ptxas`), GPU memory and race sanity checks
  (`compute-sanitizer`), plugin ABI and symbol inspection (`sf native abi`,
  `gst-inspect-1.0`), media buffer leak tracing (`GST_TRACERS=leaks`),
  multi-minute hardware soak (RSS, open FDs, swap, FPS, thermals via
  `tegrastats`), and real GPU kernel/timeline profiling (`nsys`, `ncu`,
  `trtexec`). Never run commands against a `protected: true` production remote.

## Guardrails

1. **RAII owns every resource.** Wrap raw buffer maps, device pointers, file
   descriptors, and mutexes in scope guards so early returns cannot leak a
   buffer or lock.
2. **Exception firewall at every C entrypoint.** Never let a C++ exception
   escape an `extern "C"` plugin symbol; catch at the boundary and return a
   crisp status code.
3. **Stream-ordered async execution only.** Never drop a blocking whole-device
   `cudaDeviceSynchronize` inside streaming callbacks or probes; synchronize on
   the plugin's `cudaStream_t` and keep unified zero-copy `NVMM` buffers flowing.
4. **Verify kernel launches and registers.** Check `cudaGetLastError()`
   immediately after every launch and watch `ptxas` for local-memory register
   spills.
5. **Zero stalls, zero creeping leaks.** Before shipping a media or plugin
   change, prove a multi-minute soak: zero leaked buffers, zero FD growth, flat
   post-warmup RSS slope, zero swap pressure, and steady end-to-end latency.

## Native Tooling

```sh
python3 $PACK/tools/sf.py native check [--remote <name>]
python3 $PACK/tools/sf.py native audit <paths...> [--embedded] [--strict]
python3 $PACK/tools/sf.py native abi <lib.so> [--remote <name>] [--require-symbol <sym>]
python3 $PACK/tools/sf.py native run <ptxas|sanitizer|gst-leaks|nsys|ncu|tegrastats> [--remote <name>] -- <cmd...>
python3 $PACK/tools/sf.py native soak [--duration 120] [--remote <name>] -- <cmd...>
python3 $PACK/tools/sf.py remote probe [<name>]
python3 $PACK/tools/sf.py native arch [path...]
```

- Inline exception only when genuinely justified and always naming the reason:
  `// sf-native: ignore <rule-id>`.
- ThreadSanitizer on Linux kernels with high PIE ASLR
  (`FATAL: ThreadSanitizer: unexpected memory mapping`): wrap the binary with
  `setarch $(uname -m) -R <bin>`.
- `sf native` gates running inside `SWARM_WB` write parsed JSON receipts to
  `$SWARM_GATES_DIR/receipts/`, beside the gate receipts. Soak output and
  one-off probe scripts go in `$SWARM_SCRATCH_DIR`.
- Structural and gate proof: `sf native arch` for C/C++ parity (`#include`
  cycles, Dependency Rule, per-function CRAP), plus `sf arch check` and
  `sf gate verify-task [--tag <t>]` from the worktree; `sf gate full` runs per
  integrated batch or standalone before final `main` integration.

## Done When

Host and target checks for the touched native surface pass; warnings are zero
under the configured flags; sanitizers report zero errors; `ptxas` shows no
spills; soak shows zero leaks, zero FD growth, flat RSS, and stable latency;
`sf native arch` and `sf arch check` exit `0`; `verify-task` and `full` exit `0`
on the current tree hash; receipts match the tree; and scopes plus sidecar are
clean.
