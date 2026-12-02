#!/usr/bin/env python3
"""Bring an installed harness forward without breaking the project.

    python3 tools/update.py check             # read-only report, refuses on dirty
    python3 tools/update.py trial             # new harness against this project, disposable
    python3 tools/update.py apply --yes       # fast-forward, migrations, gates, record
    python3 tools/update.py rollback          # restore prior commit and harness state

There is no automatic pull. `check` is always safe; `trial` touches only a
worktree under `local/trial`; `apply` needs `--yes` and never runs without it.
"""

from __future__ import annotations

import argparse
import datetime
import importlib.util
import json
import os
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


def _git(pack: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(pack), *args], capture_output=True, text=True, check=False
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


def dirty_files(pack: Path) -> list[str]:
    result = _git(pack, "status", "--porcelain")
    return [
        line[3:]
        for line in result.stdout.splitlines()
        if line and not line.startswith("??")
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


def check(pack: Path, offline: bool = False, tag: str | None = None) -> dict:
    result: dict = {
        "error": "",
        "commits": [],
        "files": [],
        "dirty": [],
        "diverged": False,
        "breaking": False,
        "breaking_reasons": [],
    }
    if not (pack / ".git").exists():
        result["error"] = "not a git checkout"
        return result
    result["dirty"] = dirty_files(pack)
    if not offline:
        fetched = _git(pack, "fetch", "--quiet", "--tags", "origin")
        if fetched.returncode != 0:
            fetched = _git(pack, "fetch", "--quiet", "origin")
        if fetched.returncode != 0:
            result["error"] = f"git fetch failed: {fetched.stderr.strip()}"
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
    if result["diverged"]:
        lines.append(
            "diverged: local commits are not on origin; resolve before applying"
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
    for risk in ("docs", "tests", "behavior", "migration", "legacy"):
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


def _projects(config: dict) -> list[str]:
    projects = config.get("projects") or {}
    return sorted(projects) or []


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
    config_path = packconfig.config_path(pack)
    rows: list[tuple[str, int, str]] = []
    try:
        for project in _projects(config):
            code, output = _run_tool(
                worktree / "tools" / "doctor.py",
                ["--project", project],
                config_path,
                project,
            )
            rows.append(
                (f"doctor {project}", code, output.splitlines()[-1] if output else "")
            )
            for gate in ("classes", "runtime", "docs"):
                code, output = _run_tool(
                    worktree / "tools" / "design" / "arch.py",
                    [gate, "validate"],
                    config_path,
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

    write_state(
        pack,
        {
            "commit": current["target"],
            "previous_commit": prior_commit,
            "previous_migrations": prior_migrations,
            "version": current.get("target_version", ""),
            "previous_version": current.get("current_version", ""),
            "updated_at": datetime.datetime.now(datetime.timezone.utc)
            .date()
            .isoformat(),
            "migrations": list(read_state(pack).get("migrations") or []),
        },
    )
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
            "updated_at": datetime.datetime.now(datetime.timezone.utc)
            .date()
            .isoformat(),
            "migrations": list(state.get("previous_migrations") or []),
        },
    )
    print(f"rolled back to {prior}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("check", "trial", "apply", "rollback"))
    parser.add_argument("--pack", default=str(PACK))
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--allow-breaking", action="store_true")
    parser.add_argument("--tag", default="", help="semver tag to target, or 'latest'")
    parser.add_argument(
        "--latest-tag", action="store_true", help="target highest vX.Y.Z tag"
    )
    args = parser.parse_args(argv)
    pack = Path(args.pack).resolve()
    tag = "latest" if args.latest_tag else (args.tag or None)

    if args.command == "check":
        print(report(check(pack, offline=args.offline, tag=tag)))
        return 0
    if args.command == "trial":
        try:
            rows = trial(pack, tag=tag)
        except RuntimeError as error:
            print(f"trial: {error}", file=sys.stderr)
            return 1
        for name, code, message in rows:
            print(f"{'ok  ' if code == 0 else 'FAIL'} {name}: {message}")
        return 1 if any(code for _, code, _ in rows) else 0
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
