#!/usr/bin/env python3
"""Inspect and execute commands on configured remote hosts and containers.

    python3 tools/remote.py list [--json]
    python3 tools/remote.py probe [name] [--project P] [--host-only] [--timeout S] [--json]
    python3 tools/remote.py exec [name] [--project P] [--host-only] [--cwd DIR] [--timeout S] [--allow-protected] [--receipt NAME] [--dry-run] [--json] -- <cmd...>

All remote target settings live in ``remotes`` inside the pack config; projects
may name a default ``remote``. Execution on remotes marked ``protected: true``
is refused unless ``--allow-protected`` is supplied (probes remain allowed).
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import posixpath
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
if str(PACK / "tools" / "shared") not in sys.path:
    sys.path.insert(0, str(PACK / "tools" / "shared"))

import packconfig

PROBE_TOOLS = (
    "gcc",
    "g++",
    "clang++",
    "clang-tidy",
    "clang-format",
    "cppcheck",
    "cmake",
    "ninja",
    "gdb",
    "valgrind",
    "nvcc",
    "compute-sanitizer",
    "gst-inspect-1.0",
    "gst-launch-1.0",
    "nsys",
    "ncu",
    "trtexec",
    "tegrastats",
)

_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_EXTRA_CUDA_PATH = "/usr/local/cuda/bin:/usr/src/tensorrt/bin"


class RemoteError(RuntimeError):
    """Raised when remote configuration, safety policy, or invocation fails."""


def _load_config(pack: Path) -> dict:
    try:
        return packconfig.load(pack)
    except packconfig.ConfigError as error:
        raise RemoteError(str(error)) from error


def _configured_remotes(config: dict) -> dict[str, dict]:
    remotes = config.get("remotes") or {}
    if not isinstance(remotes, dict):
        raise RemoteError("invalid 'remotes' config: expected an object")
    return remotes


def _resolve_project_remote(
    config: dict, pack: Path, project: str, remotes: dict[str, dict]
) -> str:
    projects = config.get("projects") or {}
    if project:
        if project not in projects:
            known = ", ".join(sorted(projects)) or "<none configured>"
            raise RemoteError(f"unknown project {project!r}; known: {known}")
        entry = projects[project] if isinstance(projects[project], dict) else {}
        remote_name = str(entry.get("remote") or "").strip()
        if remote_name:
            return remote_name
    else:
        try:
            selected, _ = packconfig.select(config, pack=pack)
        except packconfig.ConfigError:
            selected = ""
        if selected and isinstance(projects.get(selected), dict):
            remote_name = str(projects[selected].get("remote") or "").strip()
            if remote_name:
                return remote_name

    if len(remotes) == 1:
        return next(iter(remotes))
    known = ", ".join(sorted(remotes))
    raise RemoteError(
        "no remote specified and active project has no 'remote'; "
        f"choose one of: {known}"
    )


def load_remote(pack: Path, name: str = "", *, project: str = "") -> tuple[str, dict]:
    """Load and validate one remote entry from the pack configuration."""
    config = _load_config(pack)
    remotes = _configured_remotes(config)
    if not remotes:
        raise RemoteError("no remotes configured in pack config")

    resolved_name = name.strip()
    if not resolved_name:
        resolved_name = _resolve_project_remote(config, pack, project.strip(), remotes)

    if resolved_name not in remotes:
        known = ", ".join(sorted(remotes))
        raise RemoteError(f"unknown remote {resolved_name!r}; known: {known}")

    remote = remotes[resolved_name]
    if not isinstance(remote, dict):
        raise RemoteError(f"remote {resolved_name!r} must be an object")

    host = remote.get("host")
    if not isinstance(host, str) or not host.strip():
        raise RemoteError(f"remote {resolved_name!r} has missing or empty 'host'")

    return resolved_name, dict(remote)


def _resolve_workdir(remote_root: str, cwd: str) -> str:
    root = remote_root.strip()
    sub = cwd.strip()
    if sub:
        if sub.startswith("/"):
            return posixpath.normpath(sub)
        if root:
            return posixpath.normpath(posixpath.join(root, sub))
        return posixpath.normpath(sub)
    return posixpath.normpath(root) if root else ""


def _merge_env(
    base_env: dict | None, extra_env: dict[str, str] | None
) -> dict[str, str]:
    merged: dict[str, str] = {}
    for source in (base_env or {}, extra_env or {}):
        if not isinstance(source, dict):
            raise RemoteError("remote environment must be an object")
        for raw_key, raw_value in source.items():
            key = str(raw_key)
            if not _ENV_KEY_RE.fullmatch(key):
                raise RemoteError(f"invalid environment variable name {key!r}")
            merged[key] = str(raw_value)
    return merged


def _format_base_command(remote_cmd: str | list[str]) -> str:
    if isinstance(remote_cmd, (list, tuple)):
        if not remote_cmd:
            raise RemoteError("remote command must not be empty")
        return shlex.join(str(part) for part in remote_cmd)
    text = str(remote_cmd).strip()
    if not text:
        raise RemoteError("remote command must not be empty")
    return text


def build_ssh_command(
    remote: dict,
    remote_cmd: str | list[str],
    *,
    host_only: bool = False,
    cwd: str = "",
    extra_env: dict[str, str] | None = None,
    control_dir: Path | None = None,
    batch_mode: bool = True,
) -> list[str]:
    """Build an ``ssh`` argv list targeting a remote host or its container."""
    host = remote.get("host")
    if not isinstance(host, str) or not host.strip():
        raise RemoteError("remote has missing or empty 'host'")
    user = str(remote.get("user") or "").strip()
    destination = f"{user}@{host.strip()}" if user else host.strip()

    ssh_cmd = ["ssh", "-o", "StrictHostKeyChecking=accept-new"]
    if batch_mode:
        ssh_cmd.extend(["-o", "BatchMode=yes"])

    ctrl_dir = control_dir if control_dir is not None else (PACK / "tmp" / "ssh")
    control_persist = str(remote.get("control_persist") or "60s").strip() or "60s"
    ssh_cmd.extend(
        [
            "-o",
            "ControlMaster=auto",
            "-o",
            f"ControlPersist={control_persist}",
            "-o",
            f"ControlPath={Path(ctrl_dir) / 'cm-%C'}",
        ]
    )

    port = remote.get("port")
    if port is not None and str(port).strip():
        ssh_cmd.extend(["-p", str(port)])

    identity_file = str(remote.get("identity_file") or "").strip()
    if identity_file:
        ssh_cmd.extend(["-i", str(Path(identity_file).expanduser())])

    container = "" if host_only else str(remote.get("container") or "").strip()
    root_key = (
        str(remote.get("container_root") or remote.get("remote_root") or "")
        if container
        else str(remote.get("remote_root") or "")
    )
    workdir = _resolve_workdir(root_key, cwd)
    merged_env = _merge_env(remote.get("env"), extra_env)
    base_cmd = _format_base_command(remote_cmd)

    if container:
        docker_cmd = ["docker", "exec", "-i"]
        if workdir:
            docker_cmd.extend(["-w", workdir])
        for key, value in merged_env.items():
            docker_cmd.extend(["-e", f"{key}={value}"])
        docker_cmd.extend([container, "sh", "-lc", base_cmd])
        target_cmd = shlex.join(docker_cmd)
    else:
        segments: list[str] = []
        if workdir:
            segments.append(f"cd {shlex.quote(workdir)}")
        if merged_env:
            exports = " ".join(
                f"{key}={shlex.quote(value)}" for key, value in merged_env.items()
            )
            segments.append(f"export {exports}")
        segments.append(base_cmd)
        target_cmd = " && ".join(segments)

    ssh_cmd.extend([destination, target_cmd])
    return ssh_cmd


def _probe_script() -> str:
    tools_list = " ".join(PROBE_TOOLS)
    return (
        f'PATH="$PATH:{_EXTRA_CUDA_PATH}"; '
        'printf "OS=%s\\n" "$(uname -sm 2>/dev/null || echo unknown)"; '
        "command -v nvidia-smi >/dev/null 2>&1 || true; "
        f"for t in {tools_list}; do "
        'p=$(command -v "$t" 2>/dev/null || true); '
        'printf "TOOL:%s=%s\\n" "$t" "${p:-missing}"; '
        "done"
    )


def _parse_probe_output(stdout: str) -> tuple[str, dict[str, str]]:
    os_info = ""
    tools: dict[str, str] = {tool: "" for tool in PROBE_TOOLS}
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if line.startswith("OS="):
            os_info = line[3:].strip()
        elif line.startswith("TOOL:") and "=" in line[5:]:
            tool_name, tool_path = line[5:].split("=", 1)
            if tool_name in tools:
                cleaned = tool_path.strip()
                tools[tool_name] = "" if cleaned in ("", "missing") else cleaned
    return os_info, tools


def _short_control_dir(pack: Path) -> Path:
    preferred = pack / "tmp" / "ssh"
    # OpenSSH %C adds 40 hex chars + 17-char temp suffix inside 107-byte sun_path.
    if len(str(preferred / "cm-")) + 58 <= 104:
        return preferred
    digest = hashlib.sha256(str(pack.resolve()).encode("utf-8")).hexdigest()[:8]
    return Path(tempfile.gettempdir()) / f"sf-ssh-{digest}"


def probe_remote(
    pack: Path,
    name: str = "",
    *,
    project: str = "",
    host_only: bool = False,
    timeout: int = 15,
    runner=None,
) -> dict:
    """Probe OS and toolchain availability on a remote (allowed when protected)."""
    active_runner = runner or subprocess.run
    rname, remote = load_remote(pack, name, project=project)
    container = "" if host_only else str(remote.get("container") or "")
    control_dir = _short_control_dir(pack)
    control_dir.mkdir(parents=True, exist_ok=True)
    ssh_cmd = build_ssh_command(
        remote,
        ["sh", "-c", _probe_script()],
        host_only=host_only,
        control_dir=control_dir,
    )

    try:
        proc = active_runner(
            ssh_cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        exit_code = int(proc.returncode)
        stdout = proc.stdout or ""
        stderr = (proc.stderr or "").strip()
    except subprocess.TimeoutExpired as error:
        exit_code = 124
        stdout = ""
        stderr = str(error.stderr or f"timeout after {timeout}s").strip()
    except OSError as error:
        exit_code = 1
        stdout = ""
        stderr = str(error)

    os_info, tools = _parse_probe_output(stdout)
    available = [tool for tool in PROBE_TOOLS if tools[tool]]
    missing = [tool for tool in PROBE_TOOLS if not tools[tool]]
    return {
        "name": rname,
        "host": str(remote["host"]),
        "container": container,
        "host_only": bool(host_only),
        "reachable": exit_code == 0,
        "os": os_info,
        "tools": tools,
        "missing": missing,
        "available": available,
        "stderr": stderr,
        "exit_code": exit_code,
    }


def _resolve_wb_artifacts(pack: Path) -> Path | None:
    explicit = os.environ.get("SWARM_ARTIFACTS_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    wb_id = os.environ.get("SWARM_WB", "").strip()
    if not wb_id:
        return None
    if "/" in wb_id or "\\" in wb_id or wb_id in {".", ".."}:
        raise RemoteError(f"invalid SWARM_WB workbench id {wb_id!r}")
    return (pack / "tmp" / "wb" / wb_id / "artifacts").resolve()


def _write_receipt(
    artifacts: Path,
    receipt_name: str,
    *,
    remote_name: str,
    host: str,
    container: str,
    host_only: bool,
    command: list[str] | str,
    exit_code: int,
    duration_seconds: float,
) -> Path:
    if "/" in receipt_name or "\\" in receipt_name or receipt_name in {".", ".."}:
        raise RemoteError(f"invalid receipt name {receipt_name!r}")
    receipt_path = artifacts / "receipts" / f"{receipt_name}.json"
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "remote": remote_name,
        "host": host,
        "container": container,
        "host_only": bool(host_only),
        "command": list(command)
        if isinstance(command, (list, tuple))
        else str(command),
        "exit_code": exit_code,
        "duration_seconds": round(duration_seconds, 4),
        "timestamp": datetime.datetime.now(datetime.UTC).isoformat(),
    }
    receipt_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return receipt_path


def exec_remote(
    pack: Path,
    cmd: list[str] | str,
    *,
    name: str = "",
    project: str = "",
    host_only: bool = False,
    cwd: str = "",
    extra_env: dict[str, str] | None = None,
    allow_protected: bool = False,
    timeout: int | None = None,
    receipt_name: str = "",
    dry_run: bool = False,
    capture: bool = False,
    runner=None,
) -> dict:
    """Execute a command on a remote host or container, honoring protection policy."""
    active_runner = runner or subprocess.run
    rname, remote = load_remote(pack, name, project=project)
    if remote.get("protected") and not allow_protected:
        raise RemoteError(
            f"remote {rname!r} is protected; pass --allow-protected to execute commands"
        )

    control_dir = _short_control_dir(pack)
    ssh_cmd = build_ssh_command(
        remote,
        cmd,
        host_only=host_only,
        cwd=cwd,
        extra_env=extra_env,
        control_dir=control_dir,
    )
    container = "" if host_only else str(remote.get("container") or "")

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "exit_code": 0,
            "ssh_command": ssh_cmd,
            "name": rname,
            "host": str(remote["host"]),
            "container": container,
            "host_only": bool(host_only),
        }

    effective_timeout = (
        timeout if timeout is not None else remote.get("timeout_seconds")
    )
    control_dir.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    try:
        proc = active_runner(
            ssh_cmd,
            capture_output=capture,
            text=True,
            timeout=effective_timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise RemoteError(
            f"remote command timed out after {effective_timeout}s on {rname}"
        ) from error
    except OSError as error:
        raise RemoteError(f"failed to invoke ssh for {rname}: {error}") from error
    elapsed = time.monotonic() - started
    exit_code = int(proc.returncode)

    result: dict = {
        "ok": exit_code == 0,
        "dry_run": False,
        "exit_code": exit_code,
        "ssh_command": ssh_cmd,
        "name": rname,
        "host": str(remote["host"]),
        "container": container,
        "host_only": bool(host_only),
        "duration_seconds": round(elapsed, 4),
    }
    if capture:
        result["stdout"] = getattr(proc, "stdout", None) or ""
        result["stderr"] = getattr(proc, "stderr", None) or ""

    if receipt_name:
        artifacts = _resolve_wb_artifacts(pack)
        if artifacts is not None:
            receipt_path = _write_receipt(
                artifacts,
                receipt_name,
                remote_name=rname,
                host=str(remote["host"]),
                container=container,
                host_only=host_only,
                command=cmd,
                exit_code=exit_code,
                duration_seconds=elapsed,
            )
            result["receipt_path"] = str(receipt_path)

    return result


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="remote.py",
        description="Inspect and execute commands on configured remotes.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    list_p = sub.add_parser("list", help="list configured remotes")
    list_p.add_argument("--json", action="store_true", help="output JSON")

    probe_p = sub.add_parser("probe", help="probe remote OS and toolchain")
    probe_p.add_argument("name", nargs="?", default="", help="remote name")
    probe_p.add_argument("--project", default="", help="project override")
    probe_p.add_argument(
        "--host-only", action="store_true", help="target host instead of container"
    )
    probe_p.add_argument(
        "--timeout", type=int, default=15, help="probe timeout in seconds (default: 15)"
    )
    probe_p.add_argument("--json", action="store_true", help="output JSON")

    exec_p = sub.add_parser(
        "exec",
        help="execute a remote command (pass command after `--`)",
    )
    exec_p.add_argument("name", nargs="?", default="", help="remote name")
    exec_p.add_argument("--project", default="", help="project override")
    exec_p.add_argument(
        "--host-only", action="store_true", help="target host instead of container"
    )
    exec_p.add_argument("--cwd", default="", help="remote working directory")
    exec_p.add_argument("--timeout", type=int, default=None, help="timeout in seconds")
    exec_p.add_argument(
        "--allow-protected",
        action="store_true",
        help="allow execution on protected remotes",
    )
    exec_p.add_argument(
        "--receipt",
        default="",
        help="receipt name under workbench artifacts/receipts/<name>.json",
    )
    exec_p.add_argument(
        "--dry-run", action="store_true", help="print SSH command without executing"
    )
    exec_p.add_argument("--json", action="store_true", help="output JSON")
    return parser


def _print_probe(report: dict) -> None:
    target = report["host"]
    if report["container"]:
        target = f"{target} (container={report['container']})"
    state = "reachable" if report["reachable"] else "unreachable"
    os_text = report["os"] or "unknown"
    print(f"remote={report['name']} target={target} status={state} os={os_text}")
    print(
        f"available ({len(report['available'])}): {', '.join(report['available']) or 'none'}"
    )
    print(
        f"missing ({len(report['missing'])}): {', '.join(report['missing']) or 'none'}"
    )
    if report["stderr"] and not report["reachable"]:
        print(f"remote: {report['stderr']}", file=sys.stderr)


def _run_list(args: argparse.Namespace) -> int:
    remotes = _configured_remotes(_load_config(PACK))
    if args.json:
        print(json.dumps(remotes, indent=2))
        return 0
    if not remotes:
        print("no remotes configured")
        return 0
    for rname in sorted(remotes):
        entry = remotes[rname] if isinstance(remotes[rname], dict) else {}
        host = entry.get("host", "?")
        user = entry.get("user", "")
        dest = f"{user}@{host}" if user else str(host)
        if entry.get("port"):
            dest = f"{dest}:{entry['port']}"
        flags = []
        if entry.get("container"):
            flags.append(f"container={entry['container']}")
        if entry.get("remote_root"):
            flags.append(f"root={entry['remote_root']}")
        if entry.get("protected"):
            flags.append("protected")
        suffix = f" ({', '.join(flags)})" if flags else ""
        print(f"{rname}: {dest}{suffix}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for remote inspection and command execution."""
    raw = list(sys.argv[1:] if argv is None else argv)
    if "--" in raw:
        sep = raw.index("--")
        cli_args, passthrough = raw[:sep], raw[sep + 1 :]
    else:
        cli_args, passthrough = raw, []

    parser = _build_parser()
    args = parser.parse_args(cli_args)

    try:
        if args.subcommand == "list":
            if passthrough:
                raise RemoteError("'list' does not accept `-- <cmd...>`")
            return _run_list(args)

        if args.subcommand == "probe":
            if passthrough:
                raise RemoteError("'probe' does not accept `-- <cmd...>`")
            report = probe_remote(
                PACK,
                args.name,
                project=args.project,
                host_only=args.host_only,
                timeout=args.timeout,
            )
            if args.json:
                print(json.dumps(report, indent=2))
            else:
                _print_probe(report)
            return 0 if report["reachable"] else 1

        if args.subcommand == "exec":
            if not passthrough:
                raise RemoteError("exec requires `-- <cmd...>`")
            result = exec_remote(
                PACK,
                passthrough,
                name=args.name,
                project=args.project,
                host_only=args.host_only,
                cwd=args.cwd,
                allow_protected=args.allow_protected,
                timeout=args.timeout,
                receipt_name=args.receipt,
                dry_run=args.dry_run,
                capture=args.json,
            )
            if args.json:
                print(json.dumps(result, indent=2))
            elif args.dry_run:
                print(shlex.join(result["ssh_command"]))
            return int(result["exit_code"])

        raise RemoteError(f"unknown subcommand {args.subcommand!r}")
    except RemoteError as error:
        print(f"remote: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
