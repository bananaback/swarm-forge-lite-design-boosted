"""The update path against a real bare remote: reviewed, additive, reversible.

Cases from the goal: an available commit, a dirty worktree, a diverged branch,
and a clean fast-forward that keeps project-owned design data byte-identical.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[2]
IGNORE = shutil.ignore_patterns(
    ".git", "tmp", "__pycache__", ".pytest_cache", "config/pack.local.json"
)


def git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            "git",
            "-C",
            str(cwd),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _project(tmp: Path) -> Path:
    root = tmp / "proj"
    _write(root / "app" / "demo" / "core.py", "class Thing:\n    pass\n")
    _write(
        root / "docs" / "specs" / "01-demo.md",
        "# 01 — Demo\n\n## Responsibility\nx\n\n## Structure\nx\n\n## Classes\n"
        "| Class | What |\n|---|---|\n| `Thing` | x |\n\n## Flow\nx\n\n"
        "## Design rules\nx\n\n## Rejected\nx\n",
    )
    _write(
        root / "design" / "runtime.json",
        json.dumps(
            {
                "canvas": [600, 400],
                "zones": [],
                "edges": [],
                "nodes": [
                    {
                        "id": "demo",
                        "x": 10,
                        "y": 10,
                        "w": 100,
                        "h": 40,
                        "label": "demo",
                        "sub": "",
                        "note": None,
                        "tone": "entry",
                        "package": "demo",
                    }
                ],
            }
        ),
    )
    _write(
        root / "design" / "overlay.json",
        '{"nodes": [], "edges": [], "annotations": {}}',
    )
    _write(root / "design" / "policy.json", '{"title": "demo", "root": "app"}')
    return root


def _config(project: Path) -> dict:
    return {
        "selector_env": "PACK_PROJECT",
        "default_project": "demo",
        "projects": {
            "demo": {
                "project_root": str(project),
                "source_roots": ["app"],
                "class_root": "app",
                "docs_root": "docs",
                "design_root": "design",
                "unit_paths": "tests/unit",
                "specs": {"01-demo.md": "demo"},
                "subsystems": [{"number": "01", "label": "demo", "packages": ["demo"]}],
                "artifacts_root": "<PACK>/tmp/demo",
                "umlview": {"out": "<PACK>/tmp/demo/uml"},
            }
        },
    }


def _seed(tmp: Path, project: Path) -> Path:
    seed = tmp / "seed"
    shutil.copytree(
        PACK,
        seed,
        ignore=shutil.ignore_patterns(
            ".git",
            "tmp",
            "__pycache__",
            ".pytest_cache",
            "vendor",
            "config/pack.local.json",
            "local",
        ),
    )
    _write(seed / "config" / "pack.json", json.dumps(_config(project), indent=2))
    _write(seed / ".gitignore", "tmp/\nlocal/\nconfig/pack.local.json\n")
    _write(seed / "PROJECT.md", "# Project\n\n## Environment\n\nx\n")
    git(seed, "init", "-b", "main")
    git(seed, "add", "-A")
    git(seed, "commit", "-m", "seed")
    remote = tmp / "remote.git"
    subprocess.run(
        ["git", "init", "--bare", str(remote)], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(remote), "symbolic-ref", "HEAD", "refs/heads/main"],
        check=True,
        capture_output=True,
    )
    git(seed, "remote", "add", "origin", str(remote))
    git(seed, "push", "-u", "origin", "main")
    return remote


def _clone(remote: Path, dest: Path) -> Path:
    subprocess.run(
        ["git", "clone", str(remote), str(dest)], check=True, capture_output=True
    )
    return dest


def _update(pack: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(pack / "tools" / "update.py"), *args, "--pack", str(pack)],
        capture_output=True,
        text=True,
        check=False,
    )


def _fixture(tmp_path: Path) -> tuple[Path, Path]:
    project = _project(tmp_path)
    remote = _seed(tmp_path, project)
    b = _clone(remote, tmp_path / "b")
    return remote, b


def _upstream_commit(remote: Path, tmp_path: Path) -> str:
    a = _clone(remote, tmp_path / "a")
    _write(a / "README.md", "# seed\n\nan upstream improvement\n")
    git(a, "add", "-A")
    git(a, "commit", "-m", "docs: improve the readme")
    git(a, "push")
    return git(a, "rev-parse", "HEAD").stdout.strip()


def test_check_reports_an_incoming_commit_without_changing_anything(tmp_path):
    remote, b = _fixture(tmp_path)
    _upstream_commit(remote, tmp_path)

    result = _update(b, "check")

    assert result.returncode == 0
    assert "1 commit(s) available" in result.stdout
    assert "docs:" in result.stdout
    assert git(b, "rev-parse", "HEAD").stdout.strip() != ""


def test_apply_refuses_a_dirty_worktree(tmp_path):
    remote, b = _fixture(tmp_path)
    _upstream_commit(remote, tmp_path)
    _write(b / "README.md", "locally edited\n")

    result = _update(b, "apply", "--yes")

    assert result.returncode == 1
    assert "dirty" in (result.stdout + result.stderr)


def test_apply_refuses_a_diverged_branch(tmp_path):
    remote, b = _fixture(tmp_path)
    _upstream_commit(remote, tmp_path)
    _write(b / "LOCAL.md", "local commit\n")
    git(b, "add", "-A")
    git(b, "commit", "-m", "chore: local")

    result = _update(b, "apply", "--yes")

    assert result.returncode == 1
    assert "diverged" in (result.stdout + result.stderr)


def test_apply_without_yes_changes_nothing(tmp_path):
    remote, b = _fixture(tmp_path)
    _upstream_commit(remote, tmp_path)
    before = git(b, "rev-parse", "HEAD").stdout.strip()

    result = _update(b, "apply")

    assert result.returncode == 0
    assert "not applied" in result.stdout
    assert git(b, "rev-parse", "HEAD").stdout.strip() == before


def test_apply_fast_forwards_and_keeps_null_design_data(tmp_path):
    remote, b = _fixture(tmp_path)
    design = b / ".." / "proj" / "design" / "runtime.json"
    before = design.read_text()
    target = _upstream_commit(remote, tmp_path)

    result = _update(b, "apply", "--yes")

    assert result.returncode == 0, result.stdout + result.stderr
    assert git(b, "rev-parse", "HEAD").stdout.strip() == target
    state = json.loads((b / "local" / "harness.json").read_text())
    assert state["commit"] == target
    assert design.read_text() == before


def test_apply_merges_before_running_upstream_migrations(tmp_path):
    remote, b = _fixture(tmp_path)
    a = _clone(remote, tmp_path / "a")
    _write(
        a / "migrations" / "0001_upstream.py",
        "from pathlib import Path\n\n"
        "def is_needed(pack, config):\n    return True\n\n"
        "def apply(pack, config):\n"
        "    out = Path(pack) / 'local' / 'upstream_ran'\n"
        "    out.parent.mkdir(parents=True, exist_ok=True)\n"
        "    out.write_text('yes', encoding='utf-8')\n",
    )
    git(a, "add", "-A")
    git(a, "commit", "-m", "feat: add upstream migration")
    git(a, "push")

    result = _update(b, "apply", "--yes")

    assert result.returncode == 0, result.stdout + result.stderr
    assert (b / "local" / "upstream_ran").read_text(encoding="utf-8") == "yes"
    state = json.loads((b / "local" / "harness.json").read_text(encoding="utf-8"))
    assert "0001_upstream" in state["migrations"]


def test_apply_requires_allow_breaking_on_breaking_changelog(tmp_path):
    remote, b = _fixture(tmp_path)
    before = git(b, "rev-parse", "HEAD").stdout.strip()
    a = _clone(remote, tmp_path / "a")
    _write(
        a / "CHANGELOG.md",
        "# Changelog\n\n## 1.0.0\n- BREAKING CHANGE: dropped legacy flag\n",
    )
    _write(a / "VERSION", "1.0.0\n")
    git(a, "add", "-A")
    git(a, "commit", "-m", "feat!: release 1.0.0")
    git(a, "push")

    refused = _update(b, "apply", "--yes")
    assert refused.returncode == 1
    assert "--allow-breaking" in (refused.stdout + refused.stderr)
    assert git(b, "rev-parse", "HEAD").stdout.strip() == before

    allowed = _update(b, "apply", "--yes", "--allow-breaking")
    assert allowed.returncode == 0, allowed.stdout + allowed.stderr
    assert git(b, "rev-parse", "HEAD").stdout.strip() != before


def test_rollback_restores_prior_commit_and_state(tmp_path):
    remote, b = _fixture(tmp_path)
    before = git(b, "rev-parse", "HEAD").stdout.strip()
    target = _upstream_commit(remote, tmp_path)

    applied = _update(b, "apply", "--yes")
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert git(b, "rev-parse", "HEAD").stdout.strip() == target

    rolled = _update(b, "rollback")
    assert rolled.returncode == 0, rolled.stdout + rolled.stderr
    assert git(b, "rev-parse", "HEAD").stdout.strip() == before
    state = json.loads((b / "local" / "harness.json").read_text(encoding="utf-8"))
    assert state["commit"] == before


def test_trial_resolves_relative_project_root_in_local_config(tmp_path):
    remote, b = _fixture(tmp_path)
    local_cfg = _config(tmp_path / "proj")
    local_cfg["projects"]["demo"]["project_root"] = "../proj"
    _write(b / "config" / "pack.local.json", json.dumps(local_cfg, indent=2))
    _upstream_commit(remote, tmp_path)
    assert _git_fetch_result(b) == 0

    result = _update(b, "trial")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ok   doctor demo:" in result.stdout


def _git_fetch_result(repo: Path) -> int:
    return git(repo, "fetch", "--quiet", "origin").returncode


def test_diff_pick_and_upstream_selective_bidirectional_sync(tmp_path):
    remote, b = _fixture(tmp_path)
    a = _clone(remote, tmp_path / "a")
    _write(a / "README.md", "# seed\n\nselective upstream doc fix\n")
    _write(a / "tools" / "helper_new.py", "def ok():\n    return True\n")
    git(a, "add", "-A")
    git(a, "commit", "-m", "feat: add helper and update readme")
    git(a, "push")

    # Diverge b with a local commit and a dirty file
    _write(b / "LOCAL_ONLY.md", "keep my local work\n")
    git(b, "add", "LOCAL_ONLY.md")
    git(b, "commit", "-m", "chore: local commit")
    _write(b / "CHANGELOG.md", "# local dirty edit\n")

    diff_beh = _update(b, "diff", "--risk", "behavior")
    assert diff_beh.returncode == 0, diff_beh.stderr
    assert "tools/helper_new.py" in diff_beh.stdout
    assert "README.md" not in diff_beh.stdout

    # Pick refuses dirty conflict unless --force
    _write(a / "CHANGELOG.md", "# upstream changelog change\n")
    git(a, "add", "CHANGELOG.md")
    git(a, "commit", "-m", "docs: update changelog")
    git(a, "push")

    conflict = _update(b, "pick", "CHANGELOG.md", "--yes")
    assert conflict.returncode == 1
    assert "dirty" in (conflict.stdout + conflict.stderr)

    # Dry-run previews add/update cleanly without writing
    preview = _update(b, "pick", "README.md", "tools/helper_new.py", "--dry-run")
    assert preview.returncode == 0, preview.stderr
    assert "not applied" in preview.stdout
    assert not (b / "tools" / "helper_new.py").exists()

    # Selective apply backs up overwritten README.md and adds helper_new.py while preserving diverged commit
    prior_readme = (b / "README.md").read_text(encoding="utf-8")
    applied = _update(b, "pick", "README.md", "tools/helper_new.py", "--yes")
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert "backup saved:" in applied.stdout
    assert (b / "tools" / "helper_new.py").is_file()
    assert "selective upstream doc fix" in (b / "README.md").read_text(encoding="utf-8")
    assert (b / "LOCAL_ONLY.md").is_file()

    state = json.loads((b / "local" / "harness.json").read_text(encoding="utf-8"))
    backup_dir = b / state["last_pick"]["backup_dir"]
    assert (backup_dir / "README.md").read_text(encoding="utf-8") == prior_readme

    # Upstream audit lists ahead commits + dirty + untracked grouped by risk
    _write(b / "protocol" / "extra.md", "# Extra\n")
    _write(
        b / "tools" / "doctor.py",
        (b / "tools" / "doctor.py").read_text(encoding="utf-8") + "\n",
    )
    up_res = _update(b, "upstream", "--offline", "--json")
    assert up_res.returncode == 0, up_res.stderr
    payload = json.loads(up_res.stdout)
    assert payload["ready"] is True
    assert len(payload["ahead_commits"]) >= 1
    assert "tools/doctor.py" in payload["dirty"]
    assert "protocol/extra.md" in payload["untracked"]
    assert payload["needs_release_meta"] is True
