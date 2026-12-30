#!/usr/bin/env python3
"""Check that this install is healthy and that a project is ready to work.

    python3 tools/doctor.py                 # the selected project
    python3 tools/doctor.py --project <p>
    python3 tools/doctor.py --json

Every line is `ok`, `warn` or `fail` plus the remedy. Exit 1 when anything
failed; warnings never fail. This is the first command of a dispatch and the
last check of an install.
"""

from __future__ import annotations

import argparse
import fnmatch
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
if str(PACK / "tools" / "shared") not in sys.path:
    sys.path.insert(0, str(PACK / "tools" / "shared"))

if str(PACK / "tools") not in sys.path:
    sys.path.insert(0, str(PACK / "tools"))

import packconfig
import packschema
import slots
import vault

# A project tree on a FUSE/SSHFS mount is the one layout the v3 worktree model
# cannot use: `git worktree add` writes thousands of small files, and every gate
# reads them back. Warn by default; fail once `worktree_mode` says the operator
# actually intends to run worktrees there.
NETWORK_FS_PREFIXES = ("fuse", "nfs", "cifs", "smbfs", "9p")

PROC_MOUNTS = Path("/proc/mounts")

#: Tool caches belong under ``<PACK>/tmp/.cache/`` and nowhere else.
CACHE_SUBDIRS = ("pytest", "uv", "ruff", "ccache")
#: Legacy cache homes a previous layout left in the workspace root.
LEGACY_CACHE_RELPATHS = (
    ".pytest_cache",
    ".ruff_cache",
    ".coverage",
    ".metrics",
    "tmp/uvcache",
    "tmp/ccache",
)


def _row(status: str, text: str) -> tuple[str, str]:
    return status, text


def _expand_tc_value(value: str, pack: Path, project: Path | None) -> str:
    text = value.replace("<PACK>", str(pack))
    if project is not None:
        text = text.replace("<PROJECT>", str(project))
    return text


def _resolve_tool(cmd: str, search_path: str) -> str | None:
    candidate = Path(cmd).expanduser()
    if os.sep in cmd or (os.altsep and os.altsep in cmd):
        return str(candidate) if candidate.is_file() else None
    return shutil.which(cmd, path=search_path)


def _python_has_module(python_exe: str | None, module: str) -> bool:
    if not python_exe or Path(python_exe).resolve() == Path(sys.executable).resolve():
        return importlib.util.find_spec(module) is not None
    result = subprocess.run(
        [
            python_exe,
            "-c",
            f"import importlib.util, sys; sys.exit(0 if importlib.util.find_spec({module!r}) else 1)",
        ],
        capture_output=True,
        check=False,
    )
    return result.returncode == 0


def _capabilities(entry: dict, toolchain: dict | None = None) -> list[tuple[str, str]]:
    rows = []
    wanted = entry.get("capabilities")
    if wanted is None:
        wanted = {"gherkin": True, "duplication": True, "crap": True}
    python_exe = (toolchain or {}).get("python")
    for capability, enabled in wanted.items():
        if not enabled:
            rows.append(_row("ok", f"capability {capability}: disabled"))
            continue
        if capability == "gherkin":
            rows.append(
                _row("ok", "capability gherkin: built-in Python parser available")
            )
        elif capability == "duplication":
            rows.append(
                _row("ok", "capability duplication: built-in Python analyzer available")
            )
        elif capability == "crap":
            found = _python_has_module(python_exe, "coverage")
            rows.append(
                _row(
                    "ok" if found else "warn",
                    f"capability crap: coverage {'available' if found else 'missing'}",
                )
            )
        else:
            rows.append(_row("warn", f"capability {capability}: unknown capability"))
    return rows


def _toolchains(
    pack: Path, config: dict, entry: dict, project: Path | None
) -> tuple[list[tuple[str, str]], dict]:
    rows: list[tuple[str, str]] = []
    toolchains = config.get("toolchains") or {}
    selected = entry.get("toolchain", "")
    active_tc: dict = {}

    if selected and selected not in toolchains:
        rows.append(
            _row("fail", f"toolchain {selected!r}: not defined in config.toolchains")
        )
        return rows, active_tc

    if not toolchains:
        rows.append(_row("ok", f"toolchain: default ({sys.executable})"))
        return rows, active_tc

    for tc_name, tc in toolchains.items():
        if not isinstance(tc, dict):
            continue
        extra_raw = tc.get("extra_path") or []
        extra_list = [extra_raw] if isinstance(extra_raw, str) else list(extra_raw)
        expanded_extra = [_expand_tc_value(str(p), pack, project) for p in extra_list]
        for path_str in expanded_extra:
            exists = Path(path_str).expanduser().is_dir()
            rows.append(
                _row(
                    "ok" if exists else "warn",
                    f"toolchain {tc_name} extra_path: {path_str}",
                )
            )
        search_path = os.pathsep.join(
            [*expanded_extra, os.environ.get("PATH", "")]
        ).strip(os.pathsep)
        resolved_tc = dict(tc)
        for key in (
            "python",
            "ruff",
            "cxx",
            "cmake",
            "clang_tidy",
            "clang_format",
            "cppcheck",
            "nvcc",
        ):
            raw = tc.get(key)
            if not raw:
                continue
            val = _expand_tc_value(str(raw), pack, project)
            found = _resolve_tool(val, search_path)
            if found:
                resolved_tc[key] = found
                rows.append(_row("ok", f"toolchain {tc_name} {key}: {found}"))
            else:
                rows.append(
                    _row("fail", f"toolchain {tc_name} {key}: {val!r} not found")
                )
        uv_cache = tc.get("uv_cache")
        if uv_cache:
            cache_path = Path(
                _expand_tc_value(str(uv_cache), pack, project)
            ).expanduser()
            probe = cache_path if cache_path.exists() else cache_path.parent
            writable = probe.exists() and os.access(probe, os.W_OK)
            rows.append(
                _row(
                    "ok" if writable else "warn",
                    f"toolchain {tc_name} uv_cache: {cache_path}",
                )
            )
        if tc_name == selected:
            active_tc = resolved_tc
    return rows, active_tc


def _mount_table(mounts: Path) -> list[tuple[str, str]]:
    """``(mountpoint, fstype)`` pairs from ``/proc/mounts``; ``[]`` when unreadable.

    Octal escapes in the kernel's mount table (a space in a path becomes
    ``\\040``) are decoded so a mountpoint still compares to a real path.
    """
    try:
        text = mounts.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    table: list[tuple[str, str]] = []
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 3:
            continue
        mountpoint = (
            fields[1].encode("utf-8")
            .decode("unicode_escape")
            .encode("latin-1", errors="replace")
            .decode("utf-8", errors="replace")
        )
        table.append((mountpoint, fields[2]))
    return table


def _stat_fs_type(path: Path) -> str:
    """Fallback for hosts without ``/proc/mounts`` (BSD/macOS ``stat -f %T``)."""
    for args in (["stat", "-f", "-c", "%T", str(path)], ["stat", "-f", "%T", str(path)]):
        try:
            result = subprocess.run(
                args, capture_output=True, text=True, check=False
            )
        except OSError:
            continue
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    return ""


def _fstype(path: Path) -> str:
    """The filesystem type holding *path*, by longest matching mountpoint."""
    resolved = path.resolve()
    best_mount, best_type = "", ""
    for mountpoint, fstype in _mount_table(PROC_MOUNTS):
        try:
            resolved.relative_to(mountpoint)
        except ValueError:
            continue
        if len(mountpoint) >= len(best_mount):
            best_mount, best_type = mountpoint, fstype
    return best_type or _stat_fs_type(resolved)


def _filesystem_rows(project: Path | None, entry: dict) -> list[tuple[str, str]]:
    """Block (or warn about) a project tree living on a network/FUSE mount."""
    if project is None:
        return []
    fstype = _fstype(project)
    if not fstype:
        return [_row("warn", f"filesystem: type unknown for {project}")]
    label = f"filesystem: {fstype} at {project}"
    if not fstype.lower().startswith(NETWORK_FS_PREFIXES):
        return [_row("ok", label)]
    if entry.get("worktree_mode"):
        return [
            _row(
                "fail",
                f"{label} — worktree_mode needs a local disk; "
                "set worktree_mode false or point project_root at local NVMe",
            )
        ]
    return [
        _row(
            "warn",
            f"{label} — network filesystem: gates are slow and worktree_mode "
            "must stay off",
        )
    ]


def _expand_entry_value(value: str, pack: Path, entry: dict, project: Path | None) -> str:
    """Expand the config tokens a project entry may carry."""
    text = _expand_tc_value(value, pack, project)
    if project is not None:
        artifacts = packconfig.artifacts_dir(pack, entry, project)
        text = text.replace("<ARTIFACTS>", str(artifacts))
    return text


SIDECAR_FORBIDDEN_PATHS = (
    "design/",
    "docs/specs/",
    "tests/features/",
    "AGENTS.md",
    "PROJECT.md",
    ".swarmforge.json",
    ".swarmforge/",
)


def _sidecar_forbidden_paths(entry: dict) -> list[str]:
    configured = entry.get("sidecar_forbidden_paths")
    if isinstance(configured, (list, tuple)):
        return [str(item) for item in configured if str(item).strip()]
    return list(SIDECAR_FORBIDDEN_PATHS)


def _resolve_sidecar_root(pack: Path, entry: dict, project: Path) -> Path | None:
    raw = str(entry.get("sidecar_root") or "").strip()
    if not raw:
        return None
    expanded = _expand_entry_value(raw, pack, entry, project)
    path = Path(expanded).expanduser()
    if not path.is_absolute():
        path = pack / path
    return path.resolve()


def _is_sidecar_leak(path: str, patterns: list[str]) -> bool:
    cleaned = path.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned:
        return False
    if cleaned.lower().endswith(".feature"):
        return True
    for pattern in patterns:
        candidate = str(pattern).replace("\\", "/").strip()
        if not candidate:
            continue
        if any(ch in candidate for ch in "*?["):
            if fnmatch.fnmatchcase(cleaned, candidate):
                return True
            if fnmatch.fnmatchcase(cleaned.rsplit("/", 1)[-1], candidate):
                return True
            continue
        base = candidate.rstrip("/")
        if not base:
            return True
        target = cleaned.rstrip("/")
        if target == base or target.startswith(base + "/"):
            return True
    return False


def _repo_files(project: Path) -> list[str]:
    project = project.resolve()
    files: set[str] = set()
    git_root: Path | None = None
    try:
        root_proc = subprocess.run(
            ["git", "-C", str(project), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=False,
        )
        if root_proc.returncode == 0 and root_proc.stdout.strip():
            git_root = Path(root_proc.stdout.strip()).resolve()
    except (OSError, subprocess.SubprocessError):
        git_root = None
    if git_root is not None:
        try:
            tracked = subprocess.run(
                ["git", "-C", str(project), "ls-files", "-z"],
                capture_output=True,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            tracked = None
        if tracked is not None and tracked.returncode == 0:
            for raw in tracked.stdout.split(b"\0"):
                if raw:
                    files.add(os.fsdecode(raw).replace("\\", "/"))
        try:
            status = subprocess.run(
                ["git", "-C", str(project), "status", "--porcelain", "-z", "-uall"],
                capture_output=True,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            status = None
        if status is not None and status.returncode == 0:
            fields = os.fsdecode(status.stdout).split("\0")
            index = 0
            while index < len(fields):
                entry = fields[index]
                index += 1
                if len(entry) < 4:
                    continue
                code, raw_path = entry[:2], entry[3:]
                if "R" in code or "C" in code:
                    index += 1
                if not raw_path:
                    continue
                absolute = git_root / raw_path
                try:
                    rel = absolute.relative_to(project).as_posix()
                except ValueError:
                    continue
                if rel and rel != ".":
                    files.add(rel)
    else:
        for dirpath, dirnames, filenames in os.walk(project):
            dirnames[:] = [d for d in dirnames if d != ".git"]
            for filename in filenames:
                path = Path(dirpath) / filename
                try:
                    rel = path.relative_to(project).as_posix()
                except ValueError:
                    continue
                files.add(rel)
    return sorted(
        rel
        for rel in files
        if (project / rel).exists() or (project / rel).is_symlink()
    )


def _sidecar_leaks(pack: Path, project: Path, entry: dict) -> list[str]:
    patterns = _sidecar_forbidden_paths(entry)
    leaks = [rel for rel in _repo_files(project) if _is_sidecar_leak(rel, patterns)]
    sidecar_root = _resolve_sidecar_root(pack, entry, project)
    if sidecar_root is None or not leaks:
        return leaks
    state = vault.read_sync_state(sidecar_root)
    if not state:
        return leaks
    baseline = {
        vault._normalize_rel_path(item)
        for item in state.get("repo_baseline_forbidden", [])
        if isinstance(item, str) and item.strip()
    }
    if not baseline:
        return leaks
    tracked_dirty = vault._git_tracked_and_dirty(project)
    if tracked_dirty is None:
        return leaks
    tracked, dirty = tracked_dirty
    return [
        leak
        for leak in leaks
        if not (
            vault._normalize_rel_path(leak) in baseline
            and vault._normalize_rel_path(leak) in tracked
            and vault._normalize_rel_path(leak) not in dirty
        )
    ]


def _shared_venv_rows(
    pack: Path, entry: dict, project: Path | None
) -> list[tuple[str, str]]:
    """Verify ``shared_venv`` when configured: every worktree links to it."""
    raw = str(entry.get("shared_venv") or "").strip()
    if not raw:
        return [_row("ok", "shared_venv: not configured (per-project .venv is used)")]
    path = Path(_expand_entry_value(raw, pack, entry, project)).expanduser()
    if not path.is_dir():
        return [
            _row(
                "fail",
                f"shared_venv: {path} is missing — create it or fix shared_venv",
            )
        ]
    return [_row("ok", f"shared_venv: {path}")]


def _admission_rows(pack: Path, config: dict) -> list[tuple[str, str]]:
    """The admission slot directory must be writable, or every gate blocks."""
    limits = slots.limits_from_config(config)
    slot_dir = pack / "tmp" / ".slots"
    probe = slot_dir
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    writable = probe.is_dir() and os.access(probe, os.W_OK)
    detail = (
        f"admission slots: {slot_dir} "
        f"(fast {limits['max_fast_gates']}, heavy {limits['max_heavy_gates']})"
    )
    if writable:
        return [_row("ok", detail)]
    return [_row("fail", f"{detail} — not writable under {probe}")]


def _parallel_rows(toolchain: dict) -> list[tuple[str, str]]:
    """``pytest-xdist`` is an accelerator, never a requirement."""
    python_exe = toolchain.get("python")
    found = _python_has_module(python_exe, "xdist")
    return [
        _row(
            "ok" if found else "warn",
            "pytest-xdist: "
            + ("available" if found else "missing (advisory: gates run serially)"),
        )
    ]


def _git(pack: Path) -> list[tuple[str, str]]:
    if not (pack / ".git").exists():
        return [_row("warn", "git: this pack is not a checkout; update checks skipped")]
    status = subprocess.run(
        ["git", "-C", str(pack), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    rows = []
    if status.returncode != 0:
        rows.append(_row("warn", "git: status unreadable"))
    else:
        dirty = [
            line for line in status.stdout.splitlines() if not line.startswith("??")
        ]
        if dirty:
            rows.append(
                _row(
                    "warn", f"git: {len(dirty)} modified harness file(s); upstream them"
                )
            )
    counts = subprocess.run(
        ["git", "-C", str(pack), "rev-list", "--left-right", "--count", "@{u}...HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if counts.returncode == 0:
        behind, ahead = counts.stdout.split()
        if int(behind):
            rows.append(
                _row(
                    "warn",
                    f"git: {behind} commit(s) behind origin; "
                    "review the upstream diff before continuing",
                )
            )
        if int(ahead):
            rows.append(_row("ok", f"git: {ahead} local commit(s) not pushed"))
    return rows


def _cache_rows(pack: Path) -> list[tuple[str, str]]:
    """Every tool cache belongs under ``<PACK>/tmp/.cache/``, not in a checkout.

    ``pytest``/``ruff`` are per-workbench (``pytest/<wb-id>``,
    ``ruff/<wb-id>``); ``uv``/``ccache`` are shared by every worktree. A cache
    directory that does not exist yet is fine — the first gate run creates it —
    but ``.pytest_cache``/``.ruff_cache``/``tmp/uvcache`` in the workspace root
    mean some tool is still resolving the old layout.
    """
    root = (pack / "tmp" / ".cache").resolve()
    probe = root
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    writable = probe.is_dir() and os.access(probe, os.W_OK)
    rows = [
        _row(
            "ok" if writable else "warn",
            f"cache root: {root} (pytest, uv, ruff, ccache live here)",
        )
    ]
    for name in CACHE_SUBDIRS:
        path = root / name
        state = "" if path.is_dir() else " (created on first gate run)"
        rows.append(_row("ok", f"cache {name}: {path}{state}"))
    legacy = [
        str(pack / rel)
        for rel in LEGACY_CACHE_RELPATHS
        if (pack / rel).exists()
    ]
    if legacy:
        rows.append(
            _row(
                "warn",
                f"legacy caches outside tmp/.cache/: {', '.join(legacy)} — "
                "remove them; every gate now writes under "
                f"{root} (run `sf wb env <wb-id>` for the resolved paths)",
            )
        )
    else:
        rows.append(
            _row("ok", f"no legacy caches or dot caches in the workspace root: {pack}")
        )
    return rows


def _project_rows(pack: Path, entry: dict, name: str) -> list[tuple[str, str]]:
    rows = []
    project = (pack / entry["project_root"]).resolve()
    if not project.is_dir():
        return [_row("fail", f"project tree missing: {project} — fix project_root")]
    rows.append(_row("ok", f"project tree: {project}"))

    raw_sidecar = str(entry.get("sidecar_root") or "").strip()
    if raw_sidecar:
        sidecar_path = _resolve_sidecar_root(pack, entry, project)
        exists = sidecar_path is not None and sidecar_path.is_dir()
        rows.append(
            _row("ok" if exists else "fail", f"mode: sidecar ({sidecar_path})")
        )
        leaks = _sidecar_leaks(pack, project, entry)
        if leaks:
            rows.append(
                _row(
                    "fail",
                    f"zero-leak: leaked files in repo: {', '.join(leaks[:5])}",
                )
            )
        else:
            rows.append(_row("ok", "zero-leak: clean"))

    for root in entry.get("source_roots", []):
        path = (project / root).resolve()
        rows.append(_row("ok" if path.exists() else "fail", f"source root: {path}"))
    class_root = entry.get("class_root")
    if class_root:
        path = (project / class_root).resolve()
        rows.append(_row("ok" if path.is_dir() else "fail", f"class root: {path}"))
    docs = (project / entry.get("docs_root", "docs")).resolve()
    rows.append(_row("ok" if docs.is_dir() else "fail", f"docs root: {docs}"))

    design_root = entry.get("design_root")
    if design_root:
        design = (project / design_root).resolve()
        rows.append(
            _row("ok" if design.is_dir() else "fail", f"design folder: {design}")
        )
        for design_file in ("runtime.json", "overlay.json"):
            path = design / design_file
            rows.append(
                _row("ok" if path.is_file() else "fail", f"design file: {path}")
            )
        policy = design / "policy.json"
        rows.append(
            _row("ok" if policy.is_file() else "warn", f"design policy: {policy}")
        )
    else:
        legacy = pack / "architecture" / name
        rows.append(
            _row("warn", f"design: legacy pack path ({legacy.parent}); set design_root")
        )

    specs = entry.get("specs") or {}
    if not specs:
        rows.append(_row("fail", "specs: none declared — docs validate cannot pass"))
    for filename in specs:
        path = docs / "specs" / filename
        rows.append(_row("ok" if path.is_file() else "fail", f"spec: {path}"))

    for label, key in (("unit path", "unit_paths"), ("features", "features")):
        value = entry.get(key)
        if value:
            path = (project / value).resolve()
            rows.append(_row("ok" if path.exists() else "warn", f"{label}: {path}"))
    if not entry.get("acceptance_command"):
        rows.append(_row("warn", "acceptance: no command configured"))
    return rows


def run(pack: Path, config: dict, name: str) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    try:
        rows.append(_row("ok", f"config: {packconfig.config_path(pack)}"))
    except packconfig.ConfigError as error:
        return [_row("fail", str(error))]

    errors, warnings = packschema.validate(config, packschema.load(pack))
    rows.extend(_row("fail", f"schema: {problem}") for problem in errors)
    rows.extend(_row("warn", f"schema: {problem}") for problem in warnings)
    if not errors:
        rows.append(_row("ok", "schema: valid"))

    project_md = pack / "PROJECT.md"
    if not project_md.is_file():
        rows.append(_row("warn", "PROJECT.md: missing — copy PROJECT.md.example"))
    elif "## Environment" not in project_md.read_text(encoding="utf-8"):
        rows.append(_row("warn", "PROJECT.md: no ## Environment section"))
    else:
        rows.append(_row("ok", f"PROJECT.md: {project_md}"))

    entry = config["projects"][name]
    project = (
        (pack / entry["project_root"]).resolve()
        if isinstance(entry, dict) and entry.get("project_root")
        else None
    )
    tc_rows, active_tc = _toolchains(pack, config, entry, project)
    rows.extend(tc_rows)
    rows.extend(_capabilities(entry, toolchain=active_tc))
    remotes = config.get("remotes") or {}
    if remotes:
        selected_remote = str(entry.get("remote") or "").strip()
        for rname, rcfg in remotes.items():
            if isinstance(rcfg, dict):
                container = rcfg.get("container")
                guard = " [protected]" if rcfg.get("protected") else ""
                marker = " (default)" if rname == selected_remote else ""
                target = f"{rcfg.get('host', '?')}{':' + str(container) if container else ''}"
                rows.append(_row("ok", f"remote {rname}{marker}: {target}{guard}"))
    rows.extend(_project_rows(pack, entry, name))
    rows.extend(_filesystem_rows(project, entry))
    rows.extend(_shared_venv_rows(pack, entry, project))
    rows.extend(_admission_rows(pack, config))
    rows.extend(_cache_rows(pack))
    rows.extend(_parallel_rows(active_tc))
    rows.extend(_git(pack))
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--project", default="", help="project name; default: PACK_PROJECT"
    )
    parser.add_argument("--json", action="store_true", help="machine-readable rows")
    args = parser.parse_args(argv)

    try:
        config = packconfig.load(PACK)
        if args.project:
            os.environ["PACK_PROJECT"] = args.project
        name, _ = packconfig.select(config, pack=PACK)
    except packconfig.ConfigError as error:
        print(f"doctor: {error}", file=sys.stderr)
        return 1

    rows = run(PACK, config, name)
    if args.json:
        print(json.dumps([{"status": s, "text": t} for s, t in rows], indent=2))
    else:
        for status, text in rows:
            print(f"{status:4} {text}")
        failures = sum(1 for status, _ in rows if status == "fail")
        warnings = sum(1 for status, _ in rows if status == "warn")
        print(f"\n{len(rows)} checks, {failures} failed, {warnings} warnings")
    return 1 if any(status == "fail" for status, _ in rows) else 0


if __name__ == "__main__":
    raise SystemExit(main())
