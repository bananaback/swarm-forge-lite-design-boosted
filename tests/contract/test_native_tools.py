"""Contract tests for the pure-stdlib ``tools/native`` package."""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[2]
if str(PACK) not in sys.path:
    sys.path.insert(0, str(PACK))

from tools.native import (
    LOCAL_NATIVE_TOOLS,
    NATIVE_EXTENSIONS,
    NATIVE_FILENAMES,
    NativeError,
    audit,
    has_native_paths,
    parsers,
    soak,
)
from tools.native import (
    __main__ as native_cli,
)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_package_constants_has_native_paths_and_rule28():
    assert ".cu" in NATIVE_EXTENSIONS
    assert ".cpp" in NATIVE_EXTENSIONS
    assert "CMakeLists.txt" in NATIVE_FILENAMES
    assert "g++" in LOCAL_NATIVE_TOOLS
    assert issubclass(NativeError, RuntimeError)

    assert has_native_paths(["src/infer.CU"])
    assert has_native_paths(["sub/CMakeLists.txt"])
    assert has_native_paths(["Makefile"])
    assert not has_native_paths(["app/main.py", "README.md", ""])
    assert not has_native_paths([])

    allowed_local = {"tools", "native", "audit", "parsers", "soak", "remote"}
    for py_file in sorted((PACK / "tools" / "native").glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported.add(node.module.split(".")[0])
        third_party = {
            mod
            for mod in imported
            if mod not in sys.stdlib_module_names and mod not in allowed_local
        }
        assert not third_party, f"{py_file.name} imports {sorted(third_party)}"


def test_audit_all_rules_and_line_preservation():
    code = """\
// comment cudaDeviceSynchronize();
/* multi
   line cudaMemcpy(a, b, 4, cudaMemcpyHostToDevice);
*/
const char* msg = "cudaDeviceSynchronize(); NvBufSurfaceMap(";
const char* raw = R"(cudaMemcpy(x); gst_buffer_map();)";

void bad_cuda() {
    cudaDeviceSynchronize();
    myKernel<<<1, 32>>>(ptr);
    int a = 1;
    int b = 2;
    int c = 3;
    int d = 4;
    int e = 5;
    int f = 6;
    int g = 7;
    cudaGetLastError();
    cudaMemcpy(dst, src, 16, cudaMemcpyHostToDevice);
    NVBUF_MEM_CUDA_DEVICE;
}

extern "C" {
void api_bad() {
    throw std::runtime_error("boom");
}
}

extern "C" int api_single_bad() {
    throw 42;
}

void maps_bad() {
    NvBufSurfaceMap(surf, 0, 0, NVBUF_MAP_READ);
    NvBufSurfaceMap(surf, 1, 0, NVBUF_MAP_READ);
    NvBufSurfaceUnMap(surf, 0, 0);
    gst_buffer_map(buf, &info, GST_MAP_READ);
}
"""
    findings = audit.audit_text(code, file="demo.cu", embedded=True)
    rules = [(f["rule"], f["line"], f["severity"]) for f in findings]

    assert ("cuda-device-sync", 9, "error") in rules
    assert ("unchecked-kernel-launch", 10, "error") in rules
    assert ("sync-memcpy", 19, "warn") in rules
    assert ("embedded-dgpu-mem", 20, "warn") in rules
    assert ("extern-c-throw", 25, "error") in rules
    assert ("extern-c-throw", 30, "error") in rules
    assert ("unmatched-nvbuf-map", 35, "error") in rules
    assert ("unmatched-gst-map", 37, "error") in rules
    assert len(findings) == 8

    # Without embedded=True and without jetson/sm_87 arch, embedded-dgpu-mem is omitted
    host_findings = audit.audit_text(code, file="demo.cu", embedded=False, arch="sm_86")
    assert all(f["rule"] != "embedded-dgpu-mem" for f in host_findings)
    # With arch=sm_87 or jetson, embedded-dgpu-mem is emitted
    jetson_findings = audit.audit_text(code, file="demo.cu", arch="sm_87")
    assert any(f["rule"] == "embedded-dgpu-mem" for f in jetson_findings)


def test_audit_clean_cases_and_suppressions(tmp_path):
    clean_code = """\
extern "C" void proto_only();

extern "C" int safe_api() {
    try {
        throw std::runtime_error("handled");
    } catch (...) {
        return -1;
    }
}

void cpp_can_throw() {
    throw std::runtime_error("ok in C++");
}

void good_cuda(cudaStream_t stream) {
    myKernel<<<1, 32, 0, stream>>>(ptr);
    cudaPeekAtLastError();
    otherKernel<<<1, 32, 0, stream>>>(ptr);
    int x = 1;
    cudaGetLastError();
    cudaMemcpyAsync(dst, src, 16, cudaMemcpyDeviceToDevice, stream);
    cudaStreamSynchronize(stream);
    NvBufSurfaceMap(surf, 0, 0, NVBUF_MAP_READ);
    NvBufSurfaceUnMap(surf, 0, 0);
    gst_buffer_map(buf, &info, GST_MAP_READ);
    gst_buffer_unmap(buf, &info);
}

void suppressed() {
    cudaDeviceSynchronize(); // sf-native: ignore
    cudaMemcpy(d, s, 4, cudaMemcpyHostToDevice); // sf-native: ignore sync-memcpy
    cudaDeviceSynchronize(); // sf-native: ignore sync-memcpy
}
"""
    findings = audit.audit_text(clean_code, file="ok.cu")
    assert len(findings) == 1
    assert findings[0]["rule"] == "cuda-device-sync"
    assert findings[0]["line"] == 32

    # audit_paths skips .git, build, node_modules, __pycache__
    _write(tmp_path / "src" / "a.cpp", "void f() { cudaDeviceSynchronize(); }\n")
    _write(tmp_path / "build" / "b.cpp", "void f() { cudaDeviceSynchronize(); }\n")
    _write(tmp_path / ".git" / "c.cpp", "void f() { cudaDeviceSynchronize(); }\n")
    _write(
        tmp_path / "node_modules" / "d.cpp", "void f() { cudaDeviceSynchronize(); }\n"
    )
    _write(
        tmp_path / "__pycache__" / "e.cpp", "void f() { cudaDeviceSynchronize(); }\n"
    )
    _write(tmp_path / "src" / "ignored.py", "cudaDeviceSynchronize()\n")

    res = audit.audit_paths([tmp_path])
    assert res["files_scanned"] == 1
    assert res["errors"] == 1
    assert res["warnings"] == 0
    assert Path(res["findings"][0]["file"]).name == "a.cpp"


def test_parse_ptxas():
    clean_out = """\
ptxas info    : Compiling entry function '_Z6kCleanPf' for 'sm_87'
ptxas info    : Function properties for _Z6kCleanPf
    0 bytes stack frame, 0 bytes spill stores, 0 bytes spill loads
ptxas info    : Used 32 registers, 1024 bytes smem, 0 bytes lmem, 384 bytes cmem[0]
"""
    ok_res = parsers.parse_ptxas(clean_out, max_regs=48)
    assert ok_res["ok"] is True
    assert ok_res["tool"] == "ptxas"
    assert ok_res["metrics"]["kernel_count"] == 1
    assert ok_res["metrics"]["max_registers"] == 32

    spill_out = """\
ptxas info    : Compiling entry function '_Z6kSpillPf' for 'sm_87'
ptxas info    : Function properties for _Z6kSpillPf
    16 bytes stack frame, 12 bytes spill stores, 8 bytes spill loads
ptxas info    : Used 64 registers, 0 bytes smem, 16 bytes lmem
"""
    fail_spill = parsers.parse_ptxas(spill_out, max_regs=48)
    assert fail_spill["ok"] is False
    rules = {f["rule"] for f in fail_spill["findings"]}
    assert rules == {"ptxas-spill", "ptxas-max-regs"}

    allow_spill = parsers.parse_ptxas(spill_out, fail_on_spill=False)
    assert allow_spill["ok"] is True


def test_parse_sanitizer_variants():
    assert parsers.parse_sanitizer("All tests passed\n")["ok"] is True

    asan = "==101==ERROR: AddressSanitizer: heap-buffer-overflow on address 0x1\n"
    res_asan = parsers.parse_sanitizer(asan)
    assert res_asan["ok"] is False
    assert "AddressSanitizer" in res_asan["metrics"]["sanitizers_triggered"]

    asan_fatal = "FATAL: AddressSanitizer: failed to allocate 0x1000 bytes\n"
    res_asan_fatal = parsers.parse_sanitizer(asan_fatal)
    assert res_asan_fatal["ok"] is False
    assert "AddressSanitizer" in res_asan_fatal["metrics"]["sanitizers_triggered"]

    lsan = (
        "==102==ERROR: LeakSanitizer: detected memory leaks\n"
        "Direct leak of 64 byte(s) in 1 object(s) allocated from:\n"
        "SUMMARY: AddressSanitizer: 64 byte(s) leaked in 1 allocation(s).\n"
    )
    res_lsan = parsers.parse_sanitizer(lsan)
    assert res_lsan["ok"] is False
    assert res_lsan["metrics"]["leaked_bytes"] == 64

    ubsan = "foo.cpp:10:5: runtime error: signed integer overflow: 2147483647 + 1\n"
    res_ubsan = parsers.parse_sanitizer(ubsan)
    assert res_ubsan["ok"] is False
    assert "UBSan" in res_ubsan["metrics"]["sanitizers_triggered"]

    tsan = "WARNING: ThreadSanitizer: data race (pid=999)\n"
    res_tsan = parsers.parse_sanitizer(tsan)
    assert res_tsan["ok"] is False
    assert "ThreadSanitizer" in res_tsan["metrics"]["sanitizers_triggered"]

    tsan_fatal = "FATAL: ThreadSanitizer: unexpected memory mapping 0x6020a4e47000-0x6020a4e48000\n"
    res_tsan_fatal = parsers.parse_sanitizer(tsan_fatal)
    assert res_tsan_fatal["ok"] is False
    assert "ThreadSanitizer" in res_tsan_fatal["metrics"]["sanitizers_triggered"]

    csan_ok = "========= COMPUTE-SANITIZER\n========= ERROR SUMMARY: 0 errors\n"
    assert parsers.parse_sanitizer(csan_ok)["ok"] is True

    csan_bad = (
        "========= Invalid __global__ write of size 4 bytes\n"
        "========= Race reported between Write access and Read access\n"
        "========= Uninitialized __shared__ memory read\n"
        "========= Barrier error detected\n"
        "========= Leaked 128 bytes at 0xdeadbeef\n"
        "========= ERROR SUMMARY: 5 errors\n"
    )
    res_csan = parsers.parse_sanitizer(csan_bad)
    assert res_csan["ok"] is False
    assert res_csan["metrics"]["leaked_bytes"] == 128
    assert res_csan["metrics"]["error_count"] == 5


def test_parse_gst_leaks():
    schema_lines = (
        "0:00:00.02 TRACE GST_TRACER gsttracerrecord.c:109:gst_tracer_record_build_format: "
        'object-alive.class, type-name=(structure)"value\\, type\\=\\(type\\)gchararray\\;";\n'
        "0:00:00.02 DEBUG GST_TRACER gsttracerrecord.c:123:gst_tracer_record_build_format: "
        "new format string: object-alive, type-name=(string)%s, address=(gpointer)%p, "
        "description=(string)%s, ref-count=(uint)%u, trace=(string)%s;\n"
    )
    clean_out = schema_lines + "0:00:01.0 TRACE GST_TRACER :0:: clean\n"
    res_clean = parsers.parse_gst_leaks(clean_out)
    assert res_clean["ok"] is True
    assert res_clean["metrics"]["total_leaked"] == 0

    leaks_out = (
        schema_lines
        + """\
0:00:05.1 123 0x1 TRACE GST_TRACER :0:: object-alive, type-name=(string)GstBuffer, address=(gpointer)0x100, ref-count=(uint)1;
0:00:05.1 123 0x1 TRACE GST_TRACER :0:: object-alive, type-name=(string)GstBuffer, address=(gpointer)0x200, ref-count=(uint)2;
0:00:05.1 123 0x1 TRACE GST_TRACER :0:: object-alive, type-name=(string)GstCaps, address=(gpointer)0x300, ref-count=(uint)1;
0:00:05.1 123 0x1 TRACE GST_TRACER :0:: Leaks detected
"""
    )
    res = parsers.parse_gst_leaks(leaks_out)
    assert res["ok"] is False
    assert res["metrics"]["total_leaked"] == 3
    assert res["metrics"]["by_type"] == {"GstBuffer": 2, "GstCaps": 1}

    banner_only = "0:00:05.1 123 0x1 TRACE GST_TRACER :0:: Leaks detected\n"
    assert parsers.parse_gst_leaks(banner_only)["ok"] is False


def test_parse_abi():
    nm_ok = (
        "0000000000001200 T NvDsInferParseCustomYolo\n0000000000001400 W helper_sym\n"
    )
    ldd_ok = (
        "\tlibcuda.so.1 => /usr/lib/aarch64-linux-gnu/libcuda.so.1 (0x0000ffff8000)\n"
    )
    res_ok = parsers.parse_abi(
        nm_ok, ldd_ok, required_symbols=["NvDsInferParseCustomYolo"]
    )
    assert res_ok["ok"] is True
    assert res_ok["metrics"]["defined_count"] == 2

    ldd_bad = (
        "\tlibnvinfer.so.10 => not found\n"
        "undefined symbol: _ZN3foo3barEv\t(./libcustom.so)\n"
    )
    res_bad = parsers.parse_abi(
        nm_ok,
        ldd_bad,
        required_symbols=["NvDsInferParseCustomYolo", "missing_fn"],
    )
    assert res_bad["ok"] is False
    assert res_bad["metrics"]["missing_required_symbols"] == ["missing_fn"]
    assert res_bad["metrics"]["missing_libs"] == ["libnvinfer.so.10"]
    assert res_bad["metrics"]["undefined_symbols"] == ["_ZN3foo3barEv"]


def test_parse_nsys_csv_and_text():
    nsys_csv = """\
Time (%),Total Time (ns),Instances,Avg (ns),Med (ns),Min (ns),Max (ns),StdDev (ns),Name
60.0,60000000,100,600000,600000,500000,700000,10000,yoloDecodeKernel(float*)
25.0,25000000,100,250000,250000,200000,300000,5000,[CUDA memcpy HtoD]
15.0,15000000,10,1500000,1500000,1400000,1600000,1000,cudaDeviceSynchronize
"""
    res_csv = parsers.parse_nsys(nsys_csv)
    assert res_csv["ok"] is True
    assert res_csv["metrics"]["top_kernels"][0]["name"] == "yoloDecodeKernel(float*)"
    assert res_csv["metrics"]["memcpy_pct"] == 25.0
    assert res_csv["metrics"]["memcpy_ms"] == 25.0
    assert res_csv["metrics"]["cuda_device_sync_calls"] == 10
    assert any(f["rule"] == "nsys-device-sync" for f in res_csv["findings"])

    nsys_text = """\
 Time (%)  Total Time (ms)  Instances   Avg (ms)                   Name
 --------  ---------------  ---------  ---------  ---------------------
     72.5            145.0         50       2.90  nmsKernel(float*, int)
     10.0             20.0         50       0.40  [CUDA memcpy DtoH]
"""
    res_text = parsers.parse_nsys(nsys_text)
    assert res_text["ok"] is True
    assert res_text["metrics"]["top_kernels"][0]["name"] == "nmsKernel(float*, int)"
    assert res_text["metrics"]["memcpy_ms"] == 20.0
    assert res_text["metrics"]["cuda_device_sync_calls"] == 0


def test_parse_ncu():
    ncu_csv = """\
==PROF== Disconnected from process 1234
"ID","Kernel Name","Achieved Occupancy","Memory Throughput","Compute (SM) Throughput","Registers Per Thread"
"","","%","%","%","register/thread"
"0","fastKernel","62.5","74.0","55.0","32"
"1","slowKernel","12.5","18.0","14.0","64"
"""
    res = parsers.parse_ncu(ncu_csv)
    assert res["ok"] is True
    assert res["metrics"]["kernel_count"] == 2
    rules = {f["rule"] for f in res["findings"]}
    assert rules == {"ncu-low-occupancy", "ncu-low-throughput"}

    ncu_tall_csv = """\
==PROF== Connected to process 3683 (/tmp/k)
==PROF== Disconnected from process 3683
"ID","Process ID","Process Name","Host Name","Kernel Name","Context","Stream","Block Size","Grid Size","Device","CC","Section Name","Metric Name","Metric Unit","Metric Value","Rule Name","Rule Type","Rule Description","Estimated Speedup Type","Estimated Speedup"
"0","3683","k","127.0.0.1","k(int *)","1","7","(32, 1, 1)","(1, 1, 1)","0","8.7","GPU Speed Of Light Throughput","Memory Throughput","%","0.90",
"0","3683","k","127.0.0.1","k(int *)","1","7","(32, 1, 1)","(1, 1, 1)","0","8.7","GPU Speed Of Light Throughput","Compute (SM) Throughput","%","0.08",
"0","3683","k","127.0.0.1","k(int *)","1","7","(32, 1, 1)","(1, 1, 1)","0","8.7","SpeedOfLight","","","","SOLBottleneck","OPT","Small grid","",""
"""
    tall_res = parsers.parse_ncu(ncu_tall_csv)
    assert tall_res["ok"] is True
    assert tall_res["metrics"]["kernel_count"] == 1
    k0 = tall_res["metrics"]["kernels"][0]
    assert k0["kernel_name"] == "k(int *)"
    assert k0["memory_throughput_pct"] == pytest.approx(0.9)
    assert k0["compute_throughput_pct"] == pytest.approx(0.08)
    assert any(f["rule"] == "ncu-low-throughput" for f in tall_res["findings"])


def test_parse_tegrastats():
    healthy = """\
11-23-2026 12:00:01 RAM 3000/7400MB (lfb 100x4MB) SWAP 0/0MB (cached 0MB) CPU [10%@1510,20%@1510] EMC_FREQ 20%@1600 GR3D_FREQ 50%@624 VIC_FREQ 10%@729 cpu@50C gpu@51.5C
11-23-2026 12:00:02 RAM 3200/7400MB (lfb 90x4MB) SWAP 0/0MB (cached 0MB) CPU [30%@1510,40%@1510] EMC_FREQ 30%@1600 GR3D_FREQ 70%@624 VIC_FREQ 20%@729 cpu@54C gpu@55.5C
"""
    res_ok = parsers.parse_tegrastats(healthy)
    assert res_ok["ok"] is True
    m = res_ok["metrics"]
    assert m["samples"] == 2
    assert m["peak_ram_mb"] == 3200
    assert m["mean_ram_mb"] == 3100.0
    assert m["peak_swap_mb"] == 0
    assert m["mean_gr3d_pct"] == 60.0
    assert m["max_gr3d_pct"] == 70
    assert m["mean_emc_pct"] == 25.0
    assert m["mean_vic_pct"] == 15.0
    assert m["max_temp_c"] == 55.5

    hot_swap = "RAM 7000/7400MB SWAP 256/3700MB CPU [90%@1510] EMC_FREQ 80% GR3D_FREQ 99% gpu@86.5C\n"
    res_bad = parsers.parse_tegrastats(hot_swap)
    assert res_bad["ok"] is False
    rules = {f["rule"] for f in res_bad["findings"]}
    assert rules == {"tegrastats-swap", "tegrastats-thermal"}


def test_soak_linear_slope_and_analyze_samples():
    assert soak.linear_slope([], []) == 0.0
    assert soak.linear_slope([1.0], [2.0]) == 0.0
    assert soak.linear_slope([1.0, 1.0], [2.0, 5.0]) == 0.0
    assert soak.linear_slope([0.0, 1.0, 2.0], [10.0, 12.0, 14.0]) == pytest.approx(2.0)
    with pytest.raises(ValueError):
        soak.linear_slope([1.0], [1.0, 2.0])

    clean_samples = [
        {"elapsed_s": 0.0, "rss_mb": 50.0, "fd_count": 10, "fps": 20.0},  # warmup drop
        {"elapsed_s": 60.0, "rss_mb": 100.0, "fd_count": 12, "fps": 30.0},
        {"elapsed_s": 120.0, "rss_mb": 100.2, "fd_count": 12, "fps": 30.0},
        {"elapsed_s": 180.0, "rss_mb": 100.1, "fd_count": 12, "fps": 29.5},
        {"elapsed_s": 240.0, "rss_mb": 100.0, "fd_count": 12, "fps": 29.5},
    ]
    ok_res = soak.analyze_soak_samples(clean_samples)
    assert ok_res["ok"] is True
    assert ok_res["post_warmup_count"] == 4
    assert ok_res["fd_growth"] == 0
    assert ok_res["max_fd"] == 12
    assert ok_res["fps_drop_pct"] < 5.0

    leaky_samples = [
        {"elapsed_s": 0.0, "rss_mb": 100.0, "fd_count": 10, "fps": 30.0},
        {"elapsed_s": 60.0, "rss_mb": 100.0, "fd_count": 10, "fps": 30.0},
        {"elapsed_s": 120.0, "rss_mb": 105.0, "fd_count": 12, "fps": 30.0},
        {"elapsed_s": 180.0, "rss_mb": 110.0, "fd_count": 15, "fps": 20.0},
        {"elapsed_s": 240.0, "rss_mb": 115.0, "fd_count": 18, "fps": 20.0},
    ]
    bad_res = soak.analyze_soak_samples(leaky_samples)
    assert bad_res["ok"] is False
    assert bad_res["rss_slope_mb_per_min"] == pytest.approx(5.0)
    assert bad_res["fd_growth"] == 8
    assert bad_res["fps_drop_pct"] == pytest.approx(33.33, abs=0.1)
    assert len(bad_res["reasons"]) == 3


def test_run_local_soak_clean_and_stall():
    clean_script = (
        "import time\n"
        "for _ in range(25):\n"
        "    print('frame fps=30.0', flush=True)\n"
        "    time.sleep(0.05)\n"
    )
    clean = soak.run_local_soak(
        [sys.executable, "-c", clean_script],
        duration_s=0.6,
        interval_s=0.1,
        stall_timeout_s=2.0,
        max_rss_slope=50.0,
        max_fd_growth=5,
    )
    assert clean["ok"] is True
    assert clean["stalled"] is False
    assert clean["premature_exit"] is False
    assert clean["sample_count"] >= 2

    stall_script = "import time\nprint('fps=30.0', flush=True)\ntime.sleep(5.0)\n"
    stalled = soak.run_local_soak(
        [sys.executable, "-c", stall_script],
        duration_s=3.0,
        interval_s=0.1,
        stall_timeout_s=0.35,
    )
    assert stalled["ok"] is False
    assert stalled["stalled"] is True
    assert any("stalled" in r for r in stalled["reasons"])

    crash_res = soak.run_local_soak(
        [sys.executable, "-c", "import sys, time; time.sleep(0.05); sys.exit(3)"],
        duration_s=2.0,
        interval_s=0.1,
        stall_timeout_s=1.0,
    )
    assert crash_res["ok"] is False
    assert crash_res["premature_exit"] is True


def test_cli_entrypoints_check_audit_parse(tmp_path, monkeypatch, capsys):
    # Both `python3 -m tools.native --help` and `python3 tools/native --help` exit 0
    for target in (["-m", "tools.native", "--help"], ["tools/native", "--help"]):
        proc = subprocess.run(
            [sys.executable, *target],
            cwd=PACK,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert "audit" in proc.stdout

    # check with mocked remote.probe_remote
    fake_remote = types.ModuleType("tools.native.remote")
    fake_remote.probe_remote = lambda name, **kw: {
        "ok": True,
        "name": name,
        "cuda": "13.2",
    }
    monkeypatch.setitem(sys.modules, "tools.native.remote", fake_remote)

    assert native_cli.main(["check", "--remote", "gpu-dev", "--json"]) == 0
    check_payload = json.loads(capsys.readouterr().out)
    assert check_payload["remote"]["cuda"] == "13.2"
    assert "gcc" in check_payload["local"]

    # audit exit codes: 0 clean, 2 error, 0 warn non-strict, 2 warn --strict, 1 missing
    warn_file = _write(tmp_path / "warn.cu", "void f() { cudaMemcpy(a, b, 4, 0); }\n")
    assert native_cli.main(["audit", str(warn_file), "--json"]) == 0
    _ = capsys.readouterr()
    assert native_cli.main(["audit", str(warn_file), "--strict", "--json"]) == 2
    _ = capsys.readouterr()

    err_file = _write(tmp_path / "err.cu", "void f() { cudaDeviceSynchronize(); }\n")
    assert native_cli.main(["audit", str(err_file), "--json"]) == 2
    _ = capsys.readouterr()
    assert native_cli.main(["audit", str(tmp_path / "missing.cu")]) == 1
    _ = capsys.readouterr()

    # parse from file
    ptxas_file = _write(
        tmp_path / "ptxas.log",
        "ptxas info : Compiling entry function 'k' for 'sm_87'\n"
        "ptxas info : Used 40 registers, 0 bytes smem, 0 bytes lmem\n",
    )
    assert (
        native_cli.main(
            ["parse", "ptxas", str(ptxas_file), "--max-regs", "32", "--json"]
        )
        == 2
    )
    parsed_ptxas = json.loads(capsys.readouterr().out)
    assert parsed_ptxas["ok"] is False


def test_cli_abi_soak_analyze_and_run_receipts(tmp_path, monkeypatch, capsys):
    # Mocked abi command
    lib_file = _write(tmp_path / "libdemo.so", "")

    def fake_run(cmd, capture_output=False, text=False, check=False, **kwargs):
        if cmd[0] == "nm":
            return subprocess.CompletedProcess(
                cmd, 0, stdout="0000000000001000 T my_exported_sym\n", stderr=""
            )
        if cmd[0] == "ldd":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(subprocess, "run", fake_run)

    assert (
        native_cli.main(
            ["abi", str(lib_file), "--require-symbol", "my_exported_sym", "--json"]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["ok"] is True

    assert (
        native_cli.main(
            ["abi", str(lib_file), "--require-symbol", "missing_sym", "--json"]
        )
        == 2
    )
    assert json.loads(capsys.readouterr().out)["ok"] is False

    # soak --analyze with SWARM_ARTIFACTS_DIR
    artifacts = tmp_path / "artifacts"
    monkeypatch.setenv("SWARM_ARTIFACTS_DIR", str(artifacts))
    jsonl = _write(
        tmp_path / "soak.jsonl",
        "\n".join(
            [
                json.dumps(
                    {"elapsed_s": 0.0, "rss_mb": 10.0, "fd_count": 5, "fps": 30.0}
                ),
                json.dumps(
                    {"elapsed_s": 60.0, "rss_mb": 10.0, "fd_count": 5, "fps": 30.0}
                ),
                json.dumps(
                    {"elapsed_s": 120.0, "rss_mb": 10.1, "fd_count": 5, "fps": 30.0}
                ),
            ]
        )
        + "\n",
    )
    assert native_cli.main(["soak", "--analyze", str(jsonl), "--json"]) == 0
    soak_out = json.loads(capsys.readouterr().out)
    assert soak_out["ok"] is True
    assert (artifacts / "receipts" / "native-soak.json").is_file()


def test_workbench_native_receipts_land_in_the_gates_bucket(
    tmp_path, monkeypatch, capsys
):
    """`SWARM_WB` alone resolves receipts under `<PACK>/tmp/wb/<wb>/gates/`."""
    pack = tmp_path / "pack"
    monkeypatch.setattr(native_cli, "PACK", pack)
    monkeypatch.delenv("SWARM_ARTIFACTS_DIR", raising=False)
    monkeypatch.setenv("SWARM_WB", "wb-native")
    jsonl = _write(
        tmp_path / "soak.jsonl",
        "\n".join(
            [
                json.dumps(
                    {"elapsed_s": 0.0, "rss_mb": 10.0, "fd_count": 5, "fps": 30.0}
                ),
                json.dumps(
                    {"elapsed_s": 60.0, "rss_mb": 10.0, "fd_count": 5, "fps": 30.0}
                ),
            ]
        )
        + "\n",
    )

    assert native_cli.main(["soak", "--analyze", str(jsonl), "--json"]) == 0
    capsys.readouterr()
    receipt = (
        pack
        / "tmp"
        / "wb"
        / "wb-native"
        / "gates"
        / "receipts"
        / "native-soak.json"
    )
    assert receipt.is_file()
    assert not (pack / "tmp" / "wb" / "wb-native" / "artifacts").exists()


def test_cli_run_sanitizer_and_optional_real_asan(tmp_path, monkeypatch, capsys):
    artifacts = tmp_path / "artifacts"
    monkeypatch.setenv("SWARM_ARTIFACTS_DIR", str(artifacts))

    ok_code = native_cli.main(
        [
            "run",
            "sanitizer",
            "--receipt",
            "asan-clean",
            "--json",
            "--",
            sys.executable,
            "-c",
            "print('clean run')",
        ]
    )
    assert ok_code == 0
    ok_payload = json.loads(capsys.readouterr().out)
    assert ok_payload["ok"] is True
    assert (artifacts / "receipts" / "asan-clean.json").is_file()

    bad_code = native_cli.main(
        [
            "run",
            "sanitizer",
            "--json",
            "--",
            sys.executable,
            "-c",
            "import sys; print('ERROR: AddressSanitizer: heap-use-after-free', file=sys.stderr); sys.exit(1)",
        ]
    )
    assert bad_code == 2
    bad_payload = json.loads(capsys.readouterr().out)
    assert bad_payload["ok"] is False
    assert (artifacts / "receipts" / "native-sanitizer.json").is_file()

    # Optional real g++ -fsanitize=address,undefined compile & run if supported on host
    gxx = shutil.which("g++")
    if not gxx:
        pytest.skip("g++ not installed on host")
    cpp = _write(
        tmp_path / "ub_asan.cpp",
        "#include <cstdlib>\n"
        "int main() {\n"
        "    int* p = new int[2];\n"
        "    p[0] = 1;\n"
        "    delete[] p;\n"
        "    return p[0];\n"
        "}\n",
    )
    exe = tmp_path / "ub_asan"
    comp = subprocess.run(
        [gxx, "-O0", "-g", "-fsanitize=address,undefined", str(cpp), "-o", str(exe)],
        capture_output=True,
        text=True,
        check=False,
    )
    if comp.returncode != 0:
        pytest.skip(f"ASan/UBSan compile unavailable: {comp.stderr.strip()}")

    env = dict(os.environ)
    env["ASAN_OPTIONS"] = "detect_leaks=0"
    monkeypatch.setenv("ASAN_OPTIONS", "detect_leaks=0")
    real_code = native_cli.main(["run", "sanitizer", "--json", "--", str(exe)])
    real_payload = json.loads(capsys.readouterr().out)
    if (
        "AddressSanitizer"
        not in " ".join(real_payload["metrics"]["sanitizers_triggered"])
        and real_code == 0
    ):
        pytest.skip("ASan runtime did not trigger under host environment")
    assert real_code == 2
    assert real_payload["ok"] is False
    assert "AddressSanitizer" in real_payload["metrics"]["sanitizers_triggered"]


def test_native_cli_bridges_to_real_tools_remote_module(tmp_path, monkeypatch, capsys):
    pack = tmp_path / "pack"
    proj = tmp_path / "proj"
    (proj / "app").mkdir(parents=True)
    _write(
        pack / "config" / "pack.json",
        json.dumps(
            {
                "default_project": "demo",
                "remotes": {
                    "gpu-dev": {
                        "host": "gpu.example.local",
                        "user": "dev",
                        "container": "app-dev",
                        "remote_root": "/ws",
                    }
                },
                "projects": {
                    "demo": {
                        "project_root": str(proj),
                        "source_roots": ["app"],
                        "remote": "gpu-dev",
                    }
                },
            }
        ),
    )

    monkeypatch.setattr(native_cli, "PACK", pack)
    monkeypatch.delitem(sys.modules, "tools.native.remote", raising=False)

    seen: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        seen.append(list(cmd))
        text = " ".join(cmd)
        if "OS=" in text and "TOOL:" in text:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="OS=Linux aarch64\nTOOL:nvcc=/usr/local/cuda/bin/nvcc\nTOOL:compute-sanitizer=/usr/local/cuda/bin/compute-sanitizer\n",
                stderr="",
            )
        return subprocess.CompletedProcess(
            cmd,
            1,
            stdout="========= Invalid __global__ write of size 4\n========= ERROR SUMMARY: 1 error\n",
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert native_cli.main(["check", "--remote", "gpu-dev", "--json"]) == 0
    check_data = json.loads(capsys.readouterr().out)
    assert check_data["remote"]["reachable"] is True
    assert check_data["remote"]["tools"]["nvcc"] == "/usr/local/cuda/bin/nvcc"

    code = native_cli.main(
        [
            "run",
            "sanitizer",
            "--remote",
            "gpu-dev",
            "--json",
            "--",
            "compute-sanitizer",
            "./app",
        ]
    )
    assert code == 2
    run_data = json.loads(capsys.readouterr().out)
    assert run_data["ok"] is False
    assert "compute-sanitizer" in run_data["metrics"]["sanitizers_triggered"]
    assert seen[-1][0] == "ssh"
    assert "docker exec" in seen[-1][-1]


def test_native_check_strict_enforces_local_tools_and_remote_reachability(
    monkeypatch, capsys
):
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    assert native_cli.main(["check", "--strict", "--json"]) == 0
    ok_payload = json.loads(capsys.readouterr().out)
    assert ok_payload["ok"] is True
    assert ok_payload["missing_count"] == 0

    monkeypatch.setattr(
        shutil, "which", lambda name: None if name == "valgrind" else f"/usr/bin/{name}"
    )
    assert native_cli.main(["check", "--strict", "--json"]) == 1
    miss_payload = json.loads(capsys.readouterr().out)
    assert miss_payload["ok"] is False
    assert miss_payload["missing_count"] == 1

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    fake_remote = types.ModuleType("tools.native.remote")
    fake_remote.probe_remote = lambda name, **kw: {"reachable": False, "name": name}
    monkeypatch.setitem(sys.modules, "tools.native.remote", fake_remote)
    assert native_cli.main(["check", "--remote", "gpu-dev", "--strict", "--json"]) == 1
    bad_rem = json.loads(capsys.readouterr().out)
    assert bad_rem["ok"] is False
