#!/usr/bin/env python3
"""Bring an installed harness forward safely and audit upstreamable changes.

    python3 tools/update.py check             # read-only report of upstream + local state
    python3 tools/update.py diff              # inspect unified upstream diff (--risk, --path)
    python3 tools/update.py trial             # test upstream against live project config
    python3 tools/update.py pick <paths...>   # selectively pull files (backs up before write)
    python3 tools/update.py apply --yes       # clean fast-forward, migrations, gates
    python3 tools/update.py upstream          # audit local ahead/dirty changes to push back
    python3 tools/update.py rollback          # restore prior commit and harness state

There is no automatic overwrite. `check`, `diff`, and `upstream` are read-only;
`trial` runs in a disposable worktree with resolved absolute project roots;
`pick` backs up overwritten files under `local/backups/` and refuses dirty
conflicts unless `--force`; `apply` requires clean fast-forward + `--yes`.
"""

from __future__ import annotations

import argparse
import datetime
import importlib.util
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
if str(PACK / "tools" / "shared") not in sys.path:
    sys.path.insert(0, str(PACK / "tools" / "shared"))

import packconfig

LEGACY_PATHS = ("config/pack.json", "architecture/")
STATE = Path("local") / "harness.json"
MIGRATIONS = "migrations"
_SEMVER_TAG_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
_RISK_ORDER = ("docs", "tests", "behavior", "migration", "legacy")


def _git(pack: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(pack), *args], capture_output=True, text=True, check=False
    )


def _git_bytes(pack: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(pack), *args], capture_output=True, check=False
    )


def _branch(pack: Path) -> str:
    return _git(pack, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()


def _parse_semver(text: str) -> tuple[int, int, int] | None:
    match = _SEMVER_TAG_RE.fullmatch(text.strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _semver_tags(pack: Path) -> list[str]:
    raw = _git(pack, "tag", "-l", "v[0-9]*.[0-9]*.[0-9]*").stdout.splitlines()
    parsed: list[tuple[tuple[int, int, int], str]] = []
    for tag in raw:
        ver = _parse_semver(tag)
        if ver is not None:
            parsed.append((ver, tag.strip()))
    parsed.sort(key=lambda item: item[0], reverse=True)
    return [tag for _, tag in parsed]


def _read_version_at(pack: Path, ref: str | None = None) -> str:
    if ref is None:
        vfile = pack / "VERSION"
        return vfile.read_text(encoding="utf-8").strip() if vfile.is_file() else ""
    shown = _git(pack, "show", f"{ref}:VERSION")
    return shown.stdout.strip() if shown.returncode == 0 else ""


def read_state(pack: Path) -> dict:
    path = pack / STATE
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_state(pack: Path, state: dict) -> None:
    path = pack / STATE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def risk_of(path: str) -> str:
    if path.startswith(LEGACY_PATHS):
        return "legacy"
    if path.startswith(MIGRATIONS + "/"):
        return "migration"
    if path.startswith(("tests/", ".github/")):
        return "tests"
    if path.startswith(("protocol/", "tools/", "constitution/", "config/")):
        return "behavior"
    return "docs"


def _unquote_git_path(raw: str) -> str:
    cleaned = raw.strip()
    if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
        cleaned = cleaned[1:-1]
    if " -> " in cleaned:
        cleaned = cleaned.split(" -> ", 1)[1].strip()
    return cleaned


def dirty_files(pack: Path) -> list[str]:
    result = _git(pack, "status", "--porcelain")
    return [
        _unquote_git_path(line[3:])
        for line in result.stdout.splitlines()
        if line and not line.startswith("??")
    ]


def untracked_files(pack: Path) -> list[str]:
    result = _git(pack, "status", "--porcelain", "--untracked-files=all")
    return [
        _unquote_git_path(line[3:])
        for line in result.stdout.splitlines()
        if line.startswith("?? ")
    ]


def _breaking_reasons(
    pack: Path, base: str, target: str, current_ver: str, target_ver: str
) -> list[str]:
    reasons: list[str] = []
    cur_tuple = _parse_semver(current_ver)
    tgt_tuple = _parse_semver(target_ver)
    if cur_tuple and tgt_tuple and tgt_tuple[0] > cur_tuple[0]:
        reasons.append(f"major version bump {current_ver} -> {target_ver}")
    diff = _git(pack, "diff", f"{base}..{target}", "--", "CHANGELOG.md").stdout
    for line in diff.splitlines():
        if (
            line.startswith("+")
            and not line.startswith("+++")
            and "BREAKING CHANGE" in line
        ):
            reasons.append(f"CHANGELOG.md: {line[1:].strip()}")
    log_msg = _git(pack, "log", "--format=%B", f"{base}..{target}").stdout
    for line in log_msg.splitlines():
        if "BREAKING CHANGE" in line or "BREAKING-CHANGE" in line:
            entry = f"commit: {line.strip()}"
            if entry not in reasons:
                reasons.append(entry)
    return reasons


def _resolve_target(pack: Path, tag: str | None) -> tuple[str, str]:
    """Return (target_ref, error)."""
    if tag == "latest":
        tags = _semver_tags(pack)
        if not tags:
            return "", "no semver tags found"
        return tags[0], ""
    if tag:
        if _git(pack, "rev-parse", "--verify", "--quiet", tag).returncode != 0:
            return "", f"unknown tag {tag}"
        return tag, ""
    branch = _branch(pack)
    target = f"origin/{branch}"
    if _git(pack, "rev-parse", "--verify", "--quiet", target).returncode != 0:
        return "", f"no upstream branch {target}"
    return target, ""


def _fetch_origin(pack: Path) -> str:
    fetched = _git(pack, "fetch", "--quiet", "--tags", "origin")
    if fetched.returncode != 0:
        fetched = _git(pack, "fetch", "--quiet", "origin")
    if fetched.returncode != 0:
        return f"git fetch failed: {fetched.stderr.strip()}"
    return ""


def check(pack: Path, offline: bool = False, tag: str | None = None) -> dict:
    result: dict = {
        "error": "",
        "commits": [],
        "ahead_commits": [],
        "files": [],
        "dirty": [],
        "untracked": [],
        "diverged": False,
        "breaking": False,
        "breaking_reasons": [],
    }
    if not (pack / ".git").exists():
        result["error"] = "not a git checkout"
        return result
    result["dirty"] = dirty_files(pack)
    result["untracked"] = untracked_files(pack)
    if not offline:
        fetch_err = _fetch_origin(pack)
        if fetch_err:
            result["error"] = fetch_err
            return result
    target_ref, err = _resolve_target(pack, tag)
    if err:
        result["error"] = err
        return result
    state = read_state(pack)
    base = (
        state.get("commit")
        or _git(pack, "merge-base", "HEAD", target_ref).stdout.strip()
    )
    target_sha = _git(pack, "rev-parse", target_ref).stdout.strip()
    tags = _semver_tags(pack)
    current_ver = _read_version_at(pack)
    target_ver = _read_version_at(pack, target_ref)
    result["base"] = base
    result["target"] = target_sha
    result["target_ref"] = target_ref
    result["current_version"] = current_ver
    result["target_version"] = target_ver
    result["tags"] = tags
    result["latest_tag"] = tags[0] if tags else ""
    result["diverged"] = (
        _git(pack, "merge-base", "--is-ancestor", "HEAD", target_sha).returncode != 0
    )
    result["commits"] = [
        line
        for line in _git(
            pack, "log", "--oneline", f"{base}..{target_sha}"
        ).stdout.splitlines()
        if line
    ]
    result["ahead_commits"] = [
        line
        for line in _git(
            pack, "log", "--oneline", f"{target_sha}..HEAD"
        ).stdout.splitlines()
        if line
    ]
    raw = _git(pack, "diff", "--name-status", f"{base}..{target_sha}").stdout
    for line in raw.splitlines():
        status, _, path = line.partition("\t")
        if path:
            result["files"].append(
                {"status": status[:1], "path": path, "risk": risk_of(path)}
            )
    reasons = _breaking_reasons(pack, base, target_sha, current_ver, target_ver)
    result["breaking"] = bool(reasons)
    result["breaking_reasons"] = reasons
    return result


def report(result: dict) -> str:
    lines = []
    if result["error"]:
        return f"error: {result['error']}\n"
    if result["dirty"]:
        lines.append("dirty: these harness files are modified; upstream them first:")
        lines.extend(f"  {path}" for path in result["dirty"])
    if result.get("untracked"):
        lines.append("untracked: non-ignored files in harness:")
        lines.extend(f"  {path}" for path in result["untracked"])
    if result["diverged"]:
        ahead = result.get("ahead_commits") or []
        note = f" ({len(ahead)} ahead)" if ahead else ""
        lines.append(
            f"diverged: local commits are not on origin{note}; resolve or use `pick` / `upstream`"
        )
    if not result["commits"]:
        lines.append("up to date.")
        return "\n".join(lines) + "\n"
    cur_ver = result.get("current_version", "")
    tgt_ver = result.get("target_version", "")
    if cur_ver and tgt_ver and cur_ver != tgt_ver:
        lines.append(f"version: {cur_ver} -> {tgt_ver}")
    lines.append(f"{len(result['commits'])} commit(s) available:")
    lines.extend(f"  {commit}" for commit in result["commits"])
    by_risk: dict[str, list[str]] = {}
    for file in result["files"]:
        by_risk.setdefault(file["risk"], []).append(f"{file['status']} {file['path']}")
    lines.append("")
    for risk in _RISK_ORDER:
        if risk in by_risk:
            lines.append(f"{risk}:")
            lines.extend(f"  {entry}" for entry in by_risk[risk])
    if result.get("breaking"):
        lines.append("")
        lines.append(
            "BREAKING CHANGE detected; pass --allow-breaking with apply --yes:"
        )
        lines.extend(f"  {reason}" for reason in result.get("breaking_reasons", []))
    return "\n".join(lines) + "\n"


def _normalize_rel_path(raw: str) -> str:
    text = raw.strip().replace("\\", "/")
    if not text or text.startswith("/"):
        raise ValueError(f"path must be pack-relative, got {raw!r}")
    norm = posixpath.normpath(text)
    if norm in {".", ".."} or norm.startswith("../"):
        raise ValueError(f"path must not escape pack root, got {raw!r}")
    return norm


def diff_upstream(
    pack: Path,
    *,
    paths: list[str] | None = None,
    risk: str = "",
    tag: str | None = None,
    offline: bool = False,
) -> tuple[int, str]:
    """Return (exit_code, unified_diff_text) between HEAD and upstream target."""
    current = check(pack, offline=offline, tag=tag)
    if current["error"]:
        return 1, f"diff: {current['error']}\n"
    target = current["target"]
    norm_paths = [_normalize_rel_path(p) for p in (paths or [])]
    selected: list[str] | None = None
    if risk:
        risk_paths = [
            f["path"] for f in _diff_entries(pack, "HEAD", target) if f["risk"] == risk
        ]
        if norm_paths:
            selected = [
                p
                for p in risk_paths
                if any(
                    p == req or p.startswith(req.rstrip("/") + "/")
                    for req in norm_paths
                )
            ]
        else:
            selected = risk_paths
        if not selected:
            return 0, "diff: no matching upstream changes\n"
    elif norm_paths:
        selected = norm_paths

    cmd = ["diff", f"HEAD..{target}"]
    if selected is not None:
        cmd.append("--")
        cmd.extend(selected)
    proc = _git(pack, *cmd)
    if proc.returncode != 0:
        return 1, f"diff: {proc.stderr.strip()}\n"
    if not proc.stdout.strip():
        return 0, "diff: no differences against target\n"
    return 0, proc.stdout


def _diff_entries(pack: Path, left: str, right: str) -> list[dict]:
    entries: list[dict] = []
    raw = _git(pack, "diff", "--name-status", f"{left}..{right}").stdout
    for line in raw.splitlines():
        status, _, path = line.partition("\t")
        if path:
            entries.append({"status": status[:1], "path": path, "risk": risk_of(path)})
    return entries


def pick_files(
    pack: Path,
    paths: list[str],
    *,
    tag: str | None = None,
    offline: bool = False,
    dry_run: bool = False,
    yes: bool = False,
    force: bool = False,
) -> dict:
    """Selectively pull specific files from upstream with automatic local backups."""
    if not paths:
        raise ValueError("pick requires at least one pack-relative path")
    norm_paths: list[str] = []
    for raw in paths:
        clean = _normalize_rel_path(raw)
        if clean not in norm_paths:
            norm_paths.append(clean)

    current = check(pack, offline=offline, tag=tag)
    if current["error"]:
        raise RuntimeError(current["error"])
    target = current["target"]
    target_ref = current["target_ref"]
    dirty_set = set(dirty_files(pack))

    staged: list[tuple[str, str, bytes]] = []
    for rel_path in norm_paths:
        exists_proc = _git(pack, "cat-file", "-e", f"{target}:{rel_path}")
        if exists_proc.returncode != 0:
            raise RuntimeError(f"{rel_path!r} does not exist in {target_ref}")
        blob_proc = _git_bytes(pack, "show", f"{target}:{rel_path}")
        if blob_proc.returncode != 0:
            raise RuntimeError(f"cannot read {rel_path!r} from {target_ref}")
        upstream_bytes = blob_proc.stdout
        dest = pack / rel_path
        if rel_path in dirty_set and not force:
            status = "conflict-dirty"
        elif not dest.exists():
            status = "add"
        elif dest.is_file() and dest.read_bytes() == upstream_bytes:
            status = "unchanged"
        else:
            status = "update"
        staged.append((rel_path, status, upstream_bytes))

    conflicts = [p for p, st, _ in staged if st == "conflict-dirty"]
    if conflicts:
        return {
            "ok": False,
            "applied": False,
            "target": target,
            "target_ref": target_ref,
            "backup_dir": "",
            "files": [{"path": p, "status": st} for p, st, _ in staged],
            "error": (
                "dirty local file(s) would be overwritten (review diff or pass --force): "
                + ", ".join(conflicts)
            ),
        }

    if dry_run or not yes:
        return {
            "ok": True,
            "applied": False,
            "target": target,
            "target_ref": target_ref,
            "backup_dir": "",
            "files": [{"path": p, "status": st} for p, st, _ in staged],
            "error": "",
        }

    stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%SZ")
    backup_root = pack / "local" / "backups" / stamp
    backed_up = False
    written_files: list[str] = []

    for rel_path, status, upstream_bytes in staged:
        if status == "unchanged":
            continue
        dest = pack / rel_path
        if dest.is_file():
            bpath = backup_root / rel_path
            bpath.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dest, bpath)
            backed_up = True
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(upstream_bytes)
        written_files.append(rel_path)

    backup_rel = str(backup_root.relative_to(pack)) if backed_up else ""
    if written_files:
        state = read_state(pack)
        state["last_pick"] = {
            "target": target,
            "target_ref": target_ref,
            "files": written_files,
            "backup_dir": backup_rel,
            "updated_at": datetime.datetime.now(datetime.UTC).isoformat(),
        }
        write_state(pack, state)

    return {
        "ok": True,
        "applied": True,
        "target": target,
        "target_ref": target_ref,
        "backup_dir": backup_rel,
        "files": [{"path": p, "status": st} for p, st, _ in staged],
        "error": "",
    }


def upstream_report(pack: Path, *, base: str = "", offline: bool = False) -> dict:
    """Inspect local ahead commits, modified tracked files, and untracked files to push back."""
    if not (pack / ".git").exists():
        return {"error": "not a git checkout"}
    if not offline and not base:
        fetch_err = _fetch_origin(pack)
        if fetch_err:
            return {"error": fetch_err}

    base_ref = base.strip()
    if not base_ref:
        candidate = f"origin/{_branch(pack)}"
        if _git(pack, "rev-parse", "--verify", "--quiet", candidate).returncode == 0:
            base_ref = candidate
    elif _git(pack, "rev-parse", "--verify", "--quiet", base_ref).returncode != 0:
        return {"error": f"unknown base ref {base_ref}"}

    ahead_commits: list[str] = []
    ahead_files: list[dict] = []
    if base_ref:
        ahead_commits = [
            line
            for line in _git(
                pack, "log", "--oneline", f"{base_ref}..HEAD"
            ).stdout.splitlines()
            if line
        ]
        ahead_files = _diff_entries(pack, base_ref, "HEAD")

    dirty = dirty_files(pack)
    untracked = untracked_files(pack)

    by_risk: dict[str, list[dict]] = {}
    seen_paths: set[str] = set()
    for item in ahead_files:
        p = item["path"]
        seen_paths.add(p)
        by_risk.setdefault(item["risk"], []).append(
            {"path": p, "source": f"ahead:{item['status']}"}
        )
    for source_label, items in (("dirty", dirty), ("untracked", untracked)):
        for p in items:
            if p not in seen_paths:
                seen_paths.add(p)
                by_risk.setdefault(risk_of(p), []).append(
                    {"path": p, "source": source_label}
                )

    has_behavior_or_mig = bool(by_risk.get("behavior") or by_risk.get("migration"))
    needs_release_meta = has_behavior_or_mig and (
        "VERSION" not in seen_paths or "CHANGELOG.md" not in seen_paths
    )
    ready = bool(ahead_commits or dirty or untracked)
    return {
        "error": "",
        "branch": _branch(pack),
        "base_ref": base_ref,
        "ready": ready,
        "ahead_commits": ahead_commits,
        "ahead_files": ahead_files,
        "dirty": dirty,
        "untracked": untracked,
        "by_risk": by_risk,
        "needs_release_meta": needs_release_meta,
    }


def format_upstream_report(info: dict) -> str:
    if info.get("error"):
        return f"error: {info['error']}\n"
    if not info.get("ready"):
        return f"upstream: branch {info.get('branch', '?')} has no local changes to push.\n"
    lines = [
        f"upstream readiness: branch={info['branch']} base={info['base_ref'] or '<local>'}"
    ]
    if info["ahead_commits"]:
        lines.append(f"  ahead commits: {len(info['ahead_commits'])}")
        lines.extend(f"    {c}" for c in info["ahead_commits"])
    by_risk = info.get("by_risk") or {}
    for risk in _RISK_ORDER:
        entries = by_risk.get(risk) or []
        if entries:
            lines.append(f"  {risk} ({len(entries)}):")
            lines.extend(f"    [{e['source']}] {e['path']}" for e in entries)
    if info.get("needs_release_meta"):
        lines.append(
            "  note: behavior/migration paths changed without touching both VERSION and CHANGELOG.md"
        )
    lines += [
        "  next:",
        "    1. run `python3 tools/sf.py selftest --coverage`",
        "    2. review diff (`git diff`) and selectively stage harness files",
        "    3. commit and push on operator approval",
    ]
    return "\n".join(lines) + "\n"


def _projects(config: dict) -> list[str]:
    projects = config.get("projects") or {}
    return sorted(projects) or []


def _build_trial_config(pack: Path, config: dict) -> dict:
    """Resolve relative project_root entries against live pack for detached trial worktree."""
    resolved = dict(config)
    projects = {}
    for name, raw_entry in (config.get("projects") or {}).items():
        if not isinstance(raw_entry, dict):
            projects[name] = raw_entry
            continue
        entry = dict(raw_entry)
        raw_root = str(entry.get("project_root") or "")
        if raw_root:
            root_path = Path(raw_root)
            if not root_path.is_absolute():
                root_path = (pack / root_path).resolve()
            entry["project_root"] = str(root_path)
        projects[name] = entry
    resolved["projects"] = projects
    return resolved


def _run_tool(
    tool: Path, args: list[str], config_path: Path, project: str
) -> tuple[int, str]:
    environment = dict(os.environ)
    environment["SWARM_CONFIG"] = str(config_path)
    environment["PACK_PROJECT"] = project
    result = subprocess.run(
        [sys.executable, str(tool), *args],
        capture_output=True,
        text=True,
        env=environment,
        check=False,
    )
    return result.returncode, (result.stdout + result.stderr).strip()


def trial(pack: Path, tag: str | None = None) -> list[tuple[str, int, str]]:
    """Run the upstream harness against this project, then remove the worktree."""
    check_result = check(pack, offline=True, tag=tag)
    if check_result.get("error"):
        raise RuntimeError(check_result["error"])
    target = check_result.get("target")
    if not target:
        raise RuntimeError("no upstream target to trial")
    worktree = pack / "local" / "trial"
    if worktree.exists():
        subprocess.run(
            ["git", "-C", str(pack), "worktree", "remove", "--force", str(worktree)],
            check=False,
        )
        shutil.rmtree(worktree, ignore_errors=True)
    add = _git(pack, "worktree", "add", "--detach", str(worktree), target)
    if add.returncode != 0:
        raise RuntimeError(add.stderr.strip())
    config = packconfig.load(pack)
    trial_cfg_path = worktree / ".trial-config.json"
    trial_cfg_path.write_text(
        json.dumps(_build_trial_config(pack, config), indent=2) + "\n",
        encoding="utf-8",
    )
    rows: list[tuple[str, int, str]] = []
    try:
        for project in _projects(config):
            code, output = _run_tool(
                worktree / "tools" / "doctor.py",
                ["--project", project],
                trial_cfg_path,
                project,
            )
            rows.append(
                (f"doctor {project}", code, output.splitlines()[-1] if output else "")
            )
            for gate in ("classes", "runtime", "docs"):
                code, output = _run_tool(
                    worktree / "tools" / "design" / "arch.py",
                    [gate, "validate"],
                    trial_cfg_path,
                    project,
                )
                rows.append(
                    (
                        f"{gate} {project}",
                        code,
                        output.splitlines()[-1] if output else "",
                    )
                )
    finally:
        if trial_cfg_path.exists():
            trial_cfg_path.unlink(missing_ok=True)
        subprocess.run(
            ["git", "-C", str(pack), "worktree", "remove", "--force", str(worktree)],
            check=False,
        )
        shutil.rmtree(worktree, ignore_errors=True)
    return rows


def _migrations(pack: Path) -> list[Path]:
    folder = pack / MIGRATIONS
    return sorted(folder.glob("[0-9]*.py")) if folder.is_dir() else []


def run_migrations(pack: Path, config: dict) -> list[str]:
    applied = []
    state = read_state(pack)
    done = list(state.get("migrations") or [])
    for path in _migrations(pack):
        name = path.stem
        if name in done:
            continue
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        if getattr(module, "is_needed", lambda pack, config: True)(pack, config):
            module.apply(pack, config)
        done.append(name)
        applied.append(name)
    state["migrations"] = done
    write_state(pack, state)
    return applied


def apply(
    pack: Path,
    config: dict,
    yes: bool,
    *,
    allow_breaking: bool = False,
    tag: str | None = None,
) -> int:
    if not yes:
        print(report(check(pack, offline=True, tag=tag)))
        print("not applied: pass --yes")
        return 0
    current = check(pack, tag=tag)
    if current["error"]:
        print(current["error"], file=sys.stderr)
        return 1
    if current["dirty"]:
        print(report(current), file=sys.stderr)
        print("refused: dirty harness files", file=sys.stderr)
        return 1
    if current["diverged"]:
        print(report(current), file=sys.stderr)
        print("refused: diverged from origin", file=sys.stderr)
        return 1
    if current.get("breaking") and not allow_breaking:
        print(report(current), file=sys.stderr)
        print(
            "refused: breaking changes detected; pass --allow-breaking", file=sys.stderr
        )
        return 1

    prior_commit = _git(pack, "rev-parse", "HEAD").stdout.strip()
    prior_state = read_state(pack)
    prior_migrations = list(prior_state.get("migrations") or [])

    merged = _git(pack, "merge", "--ff-only", current["target"])
    print(merged.stdout.strip() or merged.stderr.strip())
    if merged.returncode != 0:
        return 1

    try:
        config = packconfig.load(pack)
        config_path = packconfig.config_path(pack)
    except packconfig.ConfigError:
        config_path = None

    applied = run_migrations(pack, config)
    if applied:
        print("migrations: " + ", ".join(applied))

    prior_pick = read_state(pack).get("last_pick")
    new_state: dict = {
        "commit": current["target"],
        "previous_commit": prior_commit,
        "previous_migrations": prior_migrations,
        "version": current.get("target_version", ""),
        "previous_version": current.get("current_version", ""),
        "updated_at": datetime.datetime.now(datetime.UTC).date().isoformat(),
        "migrations": list(read_state(pack).get("migrations") or []),
    }
    if prior_pick:
        new_state["last_pick"] = prior_pick
    write_state(pack, new_state)
    if config_path is None:
        return 0
    failed = 0
    for project in _projects(config):
        code, output = _run_tool(
            pack / "tools" / "doctor.py", ["--project", project], config_path, project
        )
        print(f"doctor {project}: exit {code}")
        failed += code != 0
        for gate in ("classes", "runtime", "docs"):
            code, output = _run_tool(
                pack / "tools" / "design" / "arch.py",
                [gate, "validate"],
                config_path,
                project,
            )
            print(
                f"{gate} {project}: exit {code} {output.splitlines()[-1] if output else ''}"
            )
            failed += code != 0
    return 1 if failed else 0


def rollback(pack: Path) -> int:
    if not (pack / ".git").exists():
        print("rollback: not a git checkout", file=sys.stderr)
        return 1
    dirty = dirty_files(pack)
    if dirty:
        print("rollback: refused on dirty harness files", file=sys.stderr)
        return 1
    state = read_state(pack)
    prior = state.get("previous_commit", "")
    if not prior:
        print(
            "rollback: no previous commit recorded in local/harness.json",
            file=sys.stderr,
        )
        return 1
    if _git(pack, "rev-parse", "--verify", "--quiet", prior).returncode != 0:
        print(f"rollback: previous commit {prior} not found", file=sys.stderr)
        return 1
    reset = _git(pack, "reset", "--hard", prior)
    if reset.returncode != 0:
        print(f"rollback: {reset.stderr.strip()}", file=sys.stderr)
        return 1
    write_state(
        pack,
        {
            "commit": prior,
            "previous_commit": "",
            "previous_migrations": [],
            "version": state.get("previous_version", ""),
            "previous_version": "",
            "rolled_back_from": state.get("commit", ""),
            "updated_at": datetime.datetime.now(datetime.UTC).date().isoformat(),
            "migrations": list(state.get("previous_migrations") or []),
        },
    )
    print(f"rolled back to {prior}")
    return 0


def _handle_pick(pack: Path, args: argparse.Namespace, tag: str | None) -> int:
    try:
        res = pick_files(
            pack,
            args.paths,
            tag=tag,
            offline=args.offline,
            dry_run=args.dry_run,
            yes=args.yes,
            force=args.force,
        )
    except (RuntimeError, ValueError) as error:
        print(f"pick: {error}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(res, indent=2))
        return 0 if res["ok"] else 1
    for item in res["files"]:
        print(f"  {item['status']:14s} {item['path']}")
    if not res["ok"]:
        print(f"pick: {res['error']}", file=sys.stderr)
        return 1
    if not res["applied"]:
        print("not applied: pass --yes")
    elif res["backup_dir"]:
        print(f"backup saved: {res['backup_dir']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=("check", "diff", "trial", "pick", "apply", "upstream", "rollback"),
    )
    parser.add_argument("paths", nargs="*", help="paths for `pick` or `diff`")
    parser.add_argument("--pack", default=str(PACK))
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--allow-breaking", action="store_true")
    parser.add_argument("--tag", default="", help="semver tag to target, or 'latest'")
    parser.add_argument(
        "--latest-tag", action="store_true", help="target highest vX.Y.Z tag"
    )
    parser.add_argument(
        "--path",
        action="append",
        dest="filter_paths",
        default=[],
        help="path filter for `diff`",
    )
    parser.add_argument(
        "--risk",
        choices=_RISK_ORDER,
        default="",
        help="risk filter for `diff`",
    )
    parser.add_argument("--base", default="", help="base ref for `upstream`")
    parser.add_argument("--json", action="store_true", help="emit JSON output")
    args = parser.parse_args(argv)
    pack = Path(args.pack).resolve()
    tag = "latest" if args.latest_tag else (args.tag or None)

    if args.command == "check":
        res = check(pack, offline=args.offline, tag=tag)
        if args.json:
            print(json.dumps(res, indent=2))
            return 1 if res.get("error") else 0
        print(report(res))
        return 0
    if args.command == "diff":
        diff_paths = list(args.filter_paths or []) + list(args.paths or [])
        try:
            code, text = diff_upstream(
                pack,
                paths=diff_paths or None,
                risk=args.risk,
                tag=tag,
                offline=args.offline,
            )
        except ValueError as error:
            print(f"diff: {error}", file=sys.stderr)
            return 1
        out = sys.stderr if code != 0 else sys.stdout
        print(text, end="", file=out)
        return code
    if args.command == "trial":
        try:
            rows = trial(pack, tag=tag)
        except RuntimeError as error:
            print(f"trial: {error}", file=sys.stderr)
            return 1
        for name, code, message in rows:
            print(f"{'ok  ' if code == 0 else 'FAIL'} {name}: {message}")
        return 1 if any(code for _, code, _ in rows) else 0
    if args.command == "pick":
        return _handle_pick(pack, args, tag)
    if args.command == "upstream":
        info = upstream_report(pack, base=args.base, offline=args.offline)
        if args.json:
            print(json.dumps(info, indent=2))
            return 1 if info.get("error") else 0
        print(format_upstream_report(info), end="")
        return 1 if info.get("error") else 0
    if args.command == "rollback":
        return rollback(pack)
    try:
        return apply(
            pack,
            packconfig.load(pack),
            args.yes,
            allow_breaking=args.allow_breaking,
            tag=tag,
        )
    except packconfig.ConfigError as error:
        print(f"update: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
