"""Unified CLI for SwarmForge native C/C++/CUDA/GStreamer verification."""

from __future__ import annotations

import argparse
import datetime
import importlib
import inspect
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[2]

if __package__:
    from . import LOCAL_NATIVE_TOOLS, NativeError, arch_cpp, audit, parsers, soak
else:
    if str(PACK) not in sys.path:
        sys.path.insert(0, str(PACK))
    from tools.native import (
        LOCAL_NATIVE_TOOLS,
        NativeError,
        arch_cpp,
        audit,
        parsers,
        soak,
    )

RUN_PARSERS = ("ptxas", "sanitizer", "gst-leaks", "nsys", "ncu", "tegrastats")
ALL_PARSERS = ("ptxas", "sanitizer", "gst-leaks", "abi", "nsys", "ncu", "tegrastats")


def _load_remote_module():
    pkg = __package__ or "tools.native"
    mocked = sys.modules.get(f"{pkg}.remote")
    if mocked is not None:
        return mocked
    if str(PACK) not in sys.path:
        sys.path.insert(0, str(PACK))
    for mod_name in ("tools.remote", "remote", f"{pkg}.remote"):
        try:
            return importlib.import_module(mod_name)
        except ImportError:
            continue
    return None


def _artifacts_dir(*, allow_default: bool = False) -> Path | None:
    explicit = os.environ.get("SWARM_ARTIFACTS_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    wb_id = os.environ.get("SWARM_WB", "").strip()
    if wb_id:
        if "/" in wb_id or "\\" in wb_id or wb_id in {".", ".."}:
            raise NativeError(f"invalid SWARM_WB workbench id {wb_id!r}")
        return (PACK / "tmp" / "wb" / wb_id / "artifacts").resolve()
    if allow_default:
        return (PACK / "tmp" / "native").resolve()
    return None


def _resolve_receipt_path(receipt_arg: str, default_name: str) -> Path | None:
    if receipt_arg:
        if "/" in receipt_arg or "\\" in receipt_arg or receipt_arg.endswith(".json"):
            return Path(receipt_arg).expanduser().resolve()
        art = _artifacts_dir(allow_default=True)
        assert art is not None
        return art / "receipts" / f"{receipt_arg}.json"
    art = _artifacts_dir(allow_default=False)
    if art is None:
        return None
    return art / "receipts" / f"{default_name}.json"


def _write_json_receipt(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    stamped = {
        **payload,
        "timestamp": datetime.datetime.now(datetime.UTC).isoformat(),
    }
    path.write_text(json.dumps(stamped, indent=2) + "\n", encoding="utf-8")


def _call_with_accepted_kwargs(fn, *positional, **candidate_kwargs):
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*positional)
    params = sig.parameters
    accepts_var_kw = any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    filtered = {
        k: v for k, v in candidate_kwargs.items() if accepts_var_kw or k in params
    }
    return fn(*positional, **filtered)


def _probe_remote(remote_name: str) -> dict:
    remote_mod = _load_remote_module()
    if remote_mod is None or not hasattr(remote_mod, "probe_remote"):
        return {
            "ok": False,
            "name": remote_name,
            "error": "remote module (tools/remote.py) is not available",
        }
    try:
        fn = remote_mod.probe_remote
        params = list(inspect.signature(fn).parameters)
        if params and params[0] == "pack":
            return fn(PACK, remote_name)
        return _call_with_accepted_kwargs(fn, remote_name, pack=PACK)
    except Exception as exc:  # noqa: BLE001 - surface remote probe failure cleanly
        return {"ok": False, "name": remote_name, "error": str(exc)}


def _exec_remote(
    remote_name: str,
    cmd: list[str],
    *,
    host_only: bool = False,
    cwd: str | None = None,
    allow_protected: bool = False,
) -> tuple[int, str]:
    remote_mod = _load_remote_module()
    if remote_mod is None:
        raise NativeError(
            f"cannot run on remote {remote_name!r}: tools/remote.py is not available"
        )
    fn = getattr(remote_mod, "exec_remote", None) or getattr(
        remote_mod, "run_remote", None
    )
    if fn is None:
        raise NativeError(
            f"cannot run on remote {remote_name!r}: remote module lacks exec_remote/run_remote"
        )
    params = list(inspect.signature(fn).parameters)
    if params and params[0] == "pack":
        res = fn(
            PACK,
            cmd,
            name=remote_name,
            host_only=host_only,
            cwd=cwd or "",
            allow_protected=allow_protected,
            capture=True,
        )
    else:
        res = _call_with_accepted_kwargs(
            fn,
            remote_name,
            cmd,
            pack=PACK,
            host_only=host_only,
            cwd=cwd,
            allow_protected=allow_protected,
            capture=True,
        )
    if isinstance(res, subprocess.CompletedProcess):
        out = (res.stdout or "") + (res.stderr or "")
        return res.returncode, out
    if isinstance(res, tuple) and len(res) >= 2:
        return int(res[0]), str(res[1])
    if isinstance(res, dict):
        code = int(res.get("exit_code", res.get("returncode", 0)))
        out = str(res.get("output") or (res.get("stdout", "") + res.get("stderr", "")))
        return code, out
    raise NativeError(f"unexpected return value from remote exec: {type(res).__name__}")


def _emit(payload: dict, *, as_json: bool, lines: list[str]) -> None:
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        for line in lines:
            print(line)


def _cmd_check(args: argparse.Namespace) -> int:
    local_tools = {name: shutil.which(name) for name in LOCAL_NATIVE_TOOLS}
    available = [k for k, v in local_tools.items() if v]
    missing = [k for k, v in local_tools.items() if not v]
    remote_ok = True
    payload: dict = {
        "ok": True,
        "local": local_tools,
        "available_count": len(available),
        "missing_count": len(missing),
    }
    lines = [
        f"native check: {len(available)}/{len(LOCAL_NATIVE_TOOLS)} local tools found",
        *[
            f"  {'ok  ' if path else 'miss'} {name}: {path or 'not found'}"
            for name, path in local_tools.items()
        ],
    ]
    if args.remote:
        remote_info = _probe_remote(args.remote)
        payload["remote"] = remote_info
        remote_ok = bool(remote_info.get("reachable", remote_info.get("ok", False)))
        lines.append(f"remote {args.remote}: {json.dumps(remote_info)}")
    failed = bool(
        getattr(args, "strict", False) and (missing or (args.remote and not remote_ok))
    )
    payload["ok"] = not failed
    _emit(payload, as_json=args.json, lines=lines)
    return 1 if failed else 0


def _cmd_audit(args: argparse.Namespace) -> int:
    targets = [Path(p) for p in args.paths]
    missing = [str(p) for p in targets if not p.exists()]
    if missing:
        msg = f"audit: path(s) not found: {', '.join(missing)}"
        if args.json:
            print(json.dumps({"ok": False, "error": msg}))
        else:
            print(msg, file=sys.stderr)
        return 1

    result = audit.audit_paths(targets, embedded=args.embedded, arch=args.arch)
    failed = result["errors"] > 0 or (args.strict and result["warnings"] > 0)
    payload = {"ok": not failed, **result}
    lines = [
        (
            f"audit: {result['files_scanned']} file(s), "
            f"{result['errors']} error(s), {result['warnings']} warning(s)"
        )
    ]
    for f in result["findings"]:
        lines.append(
            f"  {f['file']}:{f['line']} [{f['severity']}] {f['rule']}: {f['message']}"
        )
    _emit(payload, as_json=args.json, lines=lines)
    return 2 if failed else 0


def _dispatch_parser(
    tool: str,
    text: str,
    *,
    max_regs: int | None = None,
    require_symbol: list[str] | None = None,
) -> dict:
    if tool == "ptxas":
        return parsers.parse_ptxas(text, max_regs=max_regs)
    if tool == "abi":
        return parsers.parse_abi(text, required_symbols=require_symbol)
    return parsers.PARSERS[tool](text)


def _format_parser_lines(parsed: dict) -> list[str]:
    status = "OK" if parsed["ok"] else "FAIL"
    lines = [f"{parsed['tool']} [{status}]: {parsed['summary']}"]
    for f in parsed.get("findings", []):
        msg = f.get("message") or str(f)
        sev = f.get("severity", "info")
        lines.append(f"  [{sev}] {msg}")
    return lines


def _cmd_parse(args: argparse.Namespace) -> int:
    if args.file and args.file != "-":
        fpath = Path(args.file)
        if not fpath.is_file():
            print(f"parse: file not found: {fpath}", file=sys.stderr)
            return 1
        text = fpath.read_text(encoding="utf-8", errors="replace")
    else:
        text = sys.stdin.read()

    parsed = _dispatch_parser(
        args.tool,
        text,
        max_regs=args.max_regs,
        require_symbol=args.require_symbol,
    )
    _emit(parsed, as_json=args.json, lines=_format_parser_lines(parsed))
    return 0 if parsed["ok"] else 2


def _cmd_abi(args: argparse.Namespace) -> int:
    lib_path = args.lib_path
    nm_cmd = ["nm", "-D", "--defined-only", lib_path]
    ldd_cmd = ["ldd", "-r", lib_path]

    if args.remote:
        try:
            nm_code, nm_out = _exec_remote(
                args.remote, nm_cmd, host_only=args.host_only
            )
            ldd_code, ldd_out = _exec_remote(
                args.remote, ldd_cmd, host_only=args.host_only
            )
        except NativeError as exc:
            print(f"abi: {exc}", file=sys.stderr)
            return 1
        if nm_code != 0 and not nm_out.strip():
            print(f"abi: remote nm failed ({nm_code}): {nm_out}", file=sys.stderr)
            return 1
        _ = ldd_code
    else:
        if not Path(lib_path).exists():
            print(f"abi: library not found: {lib_path}", file=sys.stderr)
            return 1
        if not shutil.which("nm") or not shutil.which("ldd"):
            print("abi: required host tools `nm` and `ldd` not found", file=sys.stderr)
            return 1
        nm_proc = subprocess.run(nm_cmd, capture_output=True, text=True, check=False)
        if nm_proc.returncode != 0 and not nm_proc.stdout.strip():
            print(
                f"abi: nm failed ({nm_proc.returncode}): {nm_proc.stderr.strip()}",
                file=sys.stderr,
            )
            return 1
        ldd_proc = subprocess.run(ldd_cmd, capture_output=True, text=True, check=False)
        nm_out = nm_proc.stdout
        ldd_out = ldd_proc.stdout + "\n" + ldd_proc.stderr

    parsed = parsers.parse_abi(nm_out, ldd_out, required_symbols=args.require_symbol)
    _emit(parsed, as_json=args.json, lines=_format_parser_lines(parsed))
    return 0 if parsed["ok"] else 2


def _load_jsonl_samples(path: Path) -> list[dict]:
    samples: list[dict] = []
    for line_no, raw_line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        line = raw_line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError as exc:
            raise NativeError(f"{path}:{line_no}: invalid JSONL: {exc}") from exc
        if not isinstance(item, dict):
            raise NativeError(f"{path}:{line_no}: expected JSON object")
        samples.append(item)
    return samples


def _run_remote_soak(
    remote_name: str,
    cmd: list[str],
    args: argparse.Namespace,
) -> dict:
    remote_mod = _load_remote_module()
    if remote_mod is not None and hasattr(remote_mod, "soak_remote"):
        return _call_with_accepted_kwargs(
            remote_mod.soak_remote,
            remote_name,
            cmd,
            pack=PACK,
            host_only=args.host_only,
            duration_s=args.duration,
            interval_s=args.interval,
            stall_timeout_s=args.stall_timeout,
            max_rss_slope=args.max_rss_slope,
            max_fd_growth=args.max_fd_growth,
            max_fps_drop=args.max_fps_drop,
            warmup_frac=args.warmup_frac,
        )
    quoted_cmd = " ".join(shlex.quote(c) for c in cmd)
    py_probe = (
        "import json, os, subprocess, time; "
        f"p = subprocess.Popen({cmd!r}, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT); "
        f"t0 = time.monotonic(); "
        f"samples = []; "
        f"exec('while time.monotonic()-t0 < {float(args.duration)} and p.poll() is None:\\n"
        f'  st = open(f"/proc/{{p.pid}}/status").read()\\n'
        f'  rss = next((int(l.split()[1])/1024 for l in st.splitlines() if l.startswith("VmRSS:")), 0.0)\\n'
        f'  fds = len(os.listdir(f"/proc/{{p.pid}}/fd"))\\n'
        f'  samples.append({{"elapsed_s": round(time.monotonic()-t0, 3), "rss_mb": rss, "fd_count": fds}})\\n'
        f"  time.sleep({float(args.interval)})'); "
        "p.terminate(); p.wait(); print(json.dumps(samples))"
    )
    code, out = _exec_remote(
        remote_name,
        ["python3", "-c", py_probe],
        host_only=args.host_only,
    )
    if code != 0:
        raise NativeError(f"remote soak command {quoted_cmd} failed ({code}): {out}")
    samples = json.loads(out.strip().splitlines()[-1])
    return soak.analyze_soak_samples(
        samples,
        warmup_frac=args.warmup_frac,
        max_rss_slope_mb_per_min=args.max_rss_slope,
        max_fd_growth=args.max_fd_growth,
        max_fps_drop_pct=args.max_fps_drop,
    )


def _cmd_soak(args: argparse.Namespace, cmd_args: list[str]) -> int:
    if args.analyze:
        jsonl_path = Path(args.analyze)
        if not jsonl_path.is_file():
            print(f"soak: JSONL file not found: {jsonl_path}", file=sys.stderr)
            return 1
        try:
            samples = _load_jsonl_samples(jsonl_path)
        except NativeError as exc:
            print(f"soak: {exc}", file=sys.stderr)
            return 1
        result = soak.analyze_soak_samples(
            samples,
            warmup_frac=args.warmup_frac,
            max_rss_slope_mb_per_min=args.max_rss_slope,
            max_fd_growth=args.max_fd_growth,
            max_fps_drop_pct=args.max_fps_drop,
        )
    elif args.remote:
        if not cmd_args:
            print("soak: provide `-- <cmd...>` or `--analyze <jsonl>`", file=sys.stderr)
            return 1
        try:
            result = _run_remote_soak(args.remote, cmd_args, args)
        except (NativeError, ValueError) as exc:
            print(f"soak: {exc}", file=sys.stderr)
            return 1
    else:
        if not cmd_args:
            print("soak: provide `-- <cmd...>` or `--analyze <jsonl>`", file=sys.stderr)
            return 1
        result = soak.run_local_soak(
            cmd_args,
            duration_s=args.duration,
            interval_s=args.interval,
            stall_timeout_s=args.stall_timeout,
            max_rss_slope=args.max_rss_slope,
            max_fd_growth=args.max_fd_growth,
            max_fps_drop=args.max_fps_drop,
            warmup_frac=args.warmup_frac,
        )

    receipt_path = _resolve_receipt_path("", "native-soak")
    if receipt_path is not None:
        _write_json_receipt(receipt_path, result)
        result["receipt_path"] = str(receipt_path)

    status = "OK" if result["ok"] else "FAIL"
    lines = [
        (
            f"soak [{status}]: samples={result['sample_count']} "
            f"rss_slope={result['rss_slope_mb_per_min']}MB/min "
            f"fd_growth={result['fd_growth']} fps_drop={result['fps_drop_pct']}%"
        )
    ]
    for reason in result.get("reasons", []):
        lines.append(f"  reason: {reason}")
    _emit(result, as_json=args.json, lines=lines)
    return 0 if result["ok"] else 2


def _cmd_run(args: argparse.Namespace, cmd_args: list[str]) -> int:
    if not cmd_args:
        print("run: missing command after `--`", file=sys.stderr)
        return 1

    if args.remote:
        try:
            cmd_exit, output = _exec_remote(
                args.remote,
                cmd_args,
                host_only=args.host_only,
                cwd=args.cwd or None,
                allow_protected=args.allow_protected,
            )
        except NativeError as exc:
            print(f"run: {exc}", file=sys.stderr)
            return 1
    else:
        try:
            proc = subprocess.run(
                cmd_args,
                cwd=args.cwd or None,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                check=False,
            )
            cmd_exit = proc.returncode
            output = proc.stdout or ""
        except OSError as exc:
            print(f"run: failed to start {cmd_args[0]!r}: {exc}", file=sys.stderr)
            return 1

    parsed = _dispatch_parser(args.tool, output, max_regs=args.max_regs)
    overall_ok = cmd_exit == 0 and parsed["ok"]
    payload: dict = {
        **parsed,
        "ok": overall_ok,
        "parser_ok": parsed["ok"],
        "cmd": cmd_args,
        "cmd_exit": cmd_exit,
    }
    if args.cwd:
        payload["cwd"] = args.cwd
    if args.remote:
        payload["remote"] = args.remote

    receipt_path = _resolve_receipt_path(args.receipt, f"native-{args.tool}")
    if receipt_path is not None:
        _write_json_receipt(receipt_path, payload)
        payload["receipt_path"] = str(receipt_path)

    lines = [
        (
            f"run {args.tool} [{'OK' if overall_ok else 'FAIL'}]: "
            f"cmd_exit={cmd_exit}, {parsed['summary']}"
        )
    ]
    for f in parsed.get("findings", []):
        msg = f.get("message") or str(f)
        sev = f.get("severity", "info")
        lines.append(f"  [{sev}] {msg}")
    _emit(payload, as_json=args.json, lines=lines)
    return 0 if overall_ok else 2


def _cmd_arch(argv: list[str]) -> int:
    """Delegate to the C/C++ Uncle Bob gate, which owns its own options.

    ``native arch`` has a richer option set than the rest of this CLI (repeatable
    ``--cpp-root``, ``--policy``, ``--lcov``, ``--threshold``, ``--strict``), and
    ``tools/native/arch_cpp.py`` already parses and documents it. Forwarding the
    whole tail keeps one definition of the contract instead of a second parser
    that can drift, and lets ``native arch --help`` print that module's help.
    """
    return arch_cpp.main(argv)


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for ``tools.native``."""
    parser = argparse.ArgumentParser(
        prog="native",
        description="SwarmForge pure-stdlib native C/C++/CUDA/GStreamer verification tools.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_check = sub.add_parser(
        "check", help="Probe local and optional remote native tools."
    )
    p_check.add_argument(
        "--remote", default="", help="Optional remote name from config."
    )
    p_check.add_argument(
        "--strict",
        action="store_true",
        help="Exit 1 if any local tool is missing or remote probe fails.",
    )
    p_check.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_audit = sub.add_parser("audit", help="Static-analyze C++/CUDA/GStreamer sources.")
    p_audit.add_argument("paths", nargs="+", help="Files or directories to audit.")
    p_audit.add_argument(
        "--embedded", action="store_true", help="Enable Jetson/embedded rules."
    )
    p_audit.add_argument("--arch", default="", help="Target GPU arch (e.g. sm_87).")
    p_audit.add_argument(
        "--strict", action="store_true", help="Treat warnings as failures."
    )
    p_audit.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_parse = sub.add_parser(
        "parse", help="Parse compiler, sanitizer, or profiler output."
    )
    p_parse.add_argument("tool", choices=ALL_PARSERS, help="Parser to run.")
    p_parse.add_argument("file", nargs="?", default="", help="Input file (or stdin).")
    p_parse.add_argument(
        "--max-regs", type=int, default=None, help="Max register threshold for ptxas."
    )
    p_parse.add_argument(
        "--require-symbol",
        action="append",
        default=[],
        help="Required exported symbol (abi).",
    )
    p_parse.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_abi = sub.add_parser(
        "abi", help="Check shared library exported symbols and dependencies."
    )
    p_abi.add_argument("lib_path", help="Path to shared library (.so).")
    p_abi.add_argument("--remote", default="", help="Optional remote name from config.")
    p_abi.add_argument(
        "--host-only", action="store_true", help="Run on remote host, not container."
    )
    p_abi.add_argument(
        "--require-symbol",
        action="append",
        default=[],
        help="Required exported symbol.",
    )
    p_abi.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_soak = sub.add_parser(
        "soak", help="Run a soak test or analyze soak JSONL samples."
    )
    p_soak.add_argument(
        "--duration", type=float, default=15.0, help="Run duration in seconds."
    )
    p_soak.add_argument(
        "--interval", type=float, default=1.0, help="Sample interval in seconds."
    )
    p_soak.add_argument(
        "--stall-timeout",
        type=float,
        default=8.0,
        help="Output stall timeout in seconds.",
    )
    p_soak.add_argument(
        "--max-rss-slope", type=float, default=1.0, help="Max RSS slope in MB/min."
    )
    p_soak.add_argument(
        "--max-fd-growth", type=int, default=0, help="Max FD count growth."
    )
    p_soak.add_argument(
        "--max-fps-drop", type=float, default=10.0, help="Max FPS drop percentage."
    )
    p_soak.add_argument(
        "--warmup-frac",
        type=float,
        default=0.2,
        help="Initial sample fraction to discard.",
    )
    p_soak.add_argument(
        "--analyze", default="", help="Analyze existing JSONL samples file."
    )
    p_soak.add_argument(
        "--remote", default="", help="Optional remote name from config."
    )
    p_soak.add_argument(
        "--host-only", action="store_true", help="Run on remote host, not container."
    )
    p_soak.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_run = sub.add_parser("run", help="Run a command and parse its output.")
    p_run.add_argument(
        "tool", choices=RUN_PARSERS, help="Parser to apply to command output."
    )
    p_run.add_argument("--remote", default="", help="Optional remote name from config.")
    p_run.add_argument(
        "--host-only", action="store_true", help="Run on remote host, not container."
    )
    p_run.add_argument("--cwd", default="", help="Working directory for the command.")
    p_run.add_argument(
        "--allow-protected",
        action="store_true",
        help="Allow execution on protected remote.",
    )
    p_run.add_argument("--receipt", default="", help="Receipt name or JSON path.")
    p_run.add_argument(
        "--max-regs", type=int, default=None, help="Max register threshold for ptxas."
    )
    p_run.add_argument("--json", action="store_true", help="Emit JSON output.")

    # `arch` owns its option set (`--cpp-root`, `--policy`, `--lcov`, ...) and
    # its own `--help` text, both defined in tools/native/arch_cpp.py. The
    # declaration below is discovery only: `main` routes an `arch` invocation
    # before argparse runs, because argparse drops the value of an option it
    # does not know (`--cpp-root <dir>` would arrive as a bare flag).
    sub.add_parser(
        "arch",
        help="Uncle Bob C/C++ gate: #include ADP, Dependency Rule, CRAP.",
        add_help=False,
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    """Entry point for ``python3 -m tools.native`` and ``python3 tools/native``."""
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw[:1] == ["arch"]:
        return _cmd_arch(raw[1:])
    if "--" in raw:
        sep = raw.index("--")
        cli_args, passthrough = raw[:sep], raw[sep + 1 :]
    else:
        cli_args, passthrough = raw, []

    parser = build_parser()
    args = parser.parse_args(cli_args)

    if args.subcommand == "check":
        return _cmd_check(args)
    if args.subcommand == "audit":
        return _cmd_audit(args)
    if args.subcommand == "parse":
        return _cmd_parse(args)
    if args.subcommand == "abi":
        return _cmd_abi(args)
    if args.subcommand == "soak":
        return _cmd_soak(args, passthrough)
    if args.subcommand == "run":
        return _cmd_run(args, passthrough)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
