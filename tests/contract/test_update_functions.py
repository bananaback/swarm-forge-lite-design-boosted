"""`update.py` in-process: check, report, migrations, apply, trial guards."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

PACK = Path(__file__).resolve().parents[2]


def _update():
    spec = importlib.util.spec_from_file_location(
        "update", PACK / "tools" / "update.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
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


def _repo(tmp_path: Path) -> tuple[Path, Path]:
    seed = tmp_path / "seed"
    (seed / "docs").mkdir(parents=True)
    (seed / "VERSION").write_text("0.1.0\n", encoding="utf-8")
    (seed / "config").mkdir()
    (seed / "config" / "pack.json").write_text(
        json.dumps({"projects": {}}), encoding="utf-8"
    )
    _git(seed, "init", "-b", "main")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "seed")
    remote = tmp_path / "remote.git"
    subprocess.run(
        ["git", "init", "--bare", str(remote)], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(remote), "symbolic-ref", "HEAD", "refs/heads/main"],
        check=True,
        capture_output=True,
    )
    _git(seed, "remote", "add", "origin", str(remote))
    _git(seed, "push", "-u", "origin", "main")
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", str(remote), str(clone)], check=True, capture_output=True
    )
    return remote, clone


def _advance(remote: Path, tmp_path: Path) -> None:
    other = tmp_path / "other"
    subprocess.run(
        ["git", "clone", str(remote), str(other)], check=True, capture_output=True
    )
    (other / "docs").mkdir(parents=True, exist_ok=True)
    (other / "docs" / "note.md").write_text("improvement\n", encoding="utf-8")
    _git(other, "add", "-A")
    _git(other, "commit", "-m", "docs: improvement")
    _git(other, "push")


def test_check_reports_an_error_outside_a_checkout(tmp_path):
    update = _update()

    result = update.check(tmp_path)

    assert result["error"] == "not a git checkout"


def test_check_lists_commits_and_classifies_files(tmp_path):
    update = _update()
    remote, clone = _repo(tmp_path)
    _advance(remote, tmp_path)

    result = update.check(clone)
    text = update.report(result)

    assert result["commits"]
    assert any(file["path"].endswith("docs/note.md") for file in result["files"])
    assert "docs:" in text


def test_report_refuses_a_dirty_tree(tmp_path):
    update = _update()
    result = {
        "error": "",
        "commits": [],
        "files": [],
        "dirty": ["README.md"],
        "diverged": False,
    }

    text = update.report(result)

    assert "upstream them first" in text


def test_run_migrations_applies_a_new_migration_once(tmp_path):
    update = _update()
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    marker = tmp_path / "marker"
    (migrations / "0001_test.py").write_text(
        "from pathlib import Path\n\n"
        "def is_needed(pack, config):\n    return True\n\n"
        "def apply(pack, config):\n"
        "    (Path(pack) / 'marker').write_text('ran')\n",
        encoding="utf-8",
    )

    first = update.run_migrations(tmp_path, {})
    second = update.run_migrations(tmp_path, {})

    assert first == ["0001_test"]
    assert second == []
    assert marker.is_file()


def test_apply_without_yes_changes_nothing(tmp_path, capsys):
    update = _update()
    remote, clone = _repo(tmp_path)
    _advance(remote, tmp_path)
    before = _git(clone, "rev-parse", "HEAD").stdout.strip()

    assert update.apply(clone, {"projects": {}}, yes=False) == 0
    assert "not applied" in capsys.readouterr().out
    assert _git(clone, "rev-parse", "HEAD").stdout.strip() == before


def test_apply_fast_forwards_and_records_state(tmp_path):
    update = _update()
    remote, clone = _repo(tmp_path)
    _advance(remote, tmp_path)
    target = _git(remote, "rev-parse", "main").stdout.strip()

    assert update.apply(clone, {"projects": {}}, yes=True) == 0
    assert _git(clone, "rev-parse", "HEAD").stdout.strip() == target
    assert update.read_state(clone)["commit"] == target


def test_trial_without_an_upstream_is_refused(tmp_path):
    update = _update()
    (tmp_path / ".git").mkdir()

    try:
        update.trial(tmp_path)
    except RuntimeError as error:
        assert "upstream" in str(error) or "not a git" in str(error)
    else:
        raise AssertionError("trial accepted a repository with no upstream")


def test_trial_runs_and_cleans_up(tmp_path):
    update = _update()
    remote, clone = _repo(tmp_path)
    _advance(remote, tmp_path)

    rows = update.trial(clone)

    assert rows == []  # the fixture config declares no projects
    assert not (clone / "local" / "trial").exists()


def test_main_check_trial_and_apply(tmp_path, monkeypatch, capsys):
    update = _update()
    remote, clone = _repo(tmp_path)
    _advance(remote, tmp_path)
    monkeypatch.setattr(update, "PACK", clone)

    assert update.main(["check"]) == 0
    assert "commit(s) available" in capsys.readouterr().out
    assert update.main(["trial"]) == 0
    assert update.main(["apply"]) == 0
    assert "not applied" in capsys.readouterr().out
    assert update.main(["apply", "--yes"]) == 0
    assert update.read_state(clone)["commit"]


def test_semver_tag_tracking_and_risk_buckets(tmp_path):
    update = _update()
    remote, clone = _repo(tmp_path)
    other = tmp_path / "other"
    subprocess.run(
        ["git", "clone", str(remote), str(other)], check=True, capture_output=True
    )
    (other / "VERSION").write_text("0.3.0\n", encoding="utf-8")
    (other / "config" / "pack.schema.json").write_text("{}\n", encoding="utf-8")
    _git(other, "add", "-A")
    _git(other, "commit", "-m", "release v0.3.0")
    _git(other, "tag", "v0.3.0")
    _git(other, "push", "--tags")
    _git(other, "push")

    result = update.check(clone, tag="latest")

    assert result["error"] == ""
    assert result["latest_tag"] == "v0.3.0"
    assert result["target_version"] == "0.3.0"
    assert update.risk_of("config/pack.schema.json") == "behavior"
    assert update.risk_of("hosts/claude.md") == "docs"


def test_breaking_change_refusal_allow_breaking_and_rollback(
    tmp_path, monkeypatch, capsys
):
    update = _update()
    remote, clone = _repo(tmp_path)

    # Advance remote with a BREAKING CHANGE commit and major version bump
    other = tmp_path / "other"
    subprocess.run(
        ["git", "clone", str(remote), str(other)], check=True, capture_output=True
    )
    (other / "VERSION").write_text("1.0.0\n", encoding="utf-8")
    (other / "docs").mkdir(parents=True, exist_ok=True)
    (other / "docs" / "breaking.md").write_text("breaking\n", encoding="utf-8")
    _git(other, "add", "-A")
    _git(
        other,
        "commit",
        "-m",
        "feat!: drop legacy mode\n\nBREAKING CHANGE: removed old flag",
    )
    _git(other, "tag", "v1.0.0")
    _git(other, "push", "--tags")
    _git(other, "push")

    monkeypatch.setattr(update, "PACK", clone)
    assert update.main(["check", "--latest-tag"]) == 0
    check_out = capsys.readouterr().out
    assert "BREAKING CHANGE detected" in check_out

    # apply --yes refuses breaking changes without --allow-breaking
    assert update.main(["apply", "--yes"]) == 1
    assert "breaking changes detected" in capsys.readouterr().err

    # apply --yes on dirty tree is refused
    (clone / "VERSION").write_text("9.9.9\n", encoding="utf-8")
    assert update.main(["apply", "--yes", "--allow-breaking"]) == 1
    assert "dirty harness files" in capsys.readouterr().err
    assert update.main(["rollback"]) == 1
    assert "dirty harness files" in capsys.readouterr().err
    _git(clone, "checkout", "--", "VERSION")

    # apply --yes --allow-breaking succeeds, then rollback restores prior commit
    before_sha = _git(clone, "rev-parse", "HEAD").stdout.strip()
    assert update.main(["apply", "--yes", "--allow-breaking"]) == 0
    capsys.readouterr()
    assert _git(clone, "rev-parse", "HEAD").stdout.strip() != before_sha

    assert update.main(["rollback"]) == 0
    assert f"rolled back to {before_sha}" in capsys.readouterr().out
    assert _git(clone, "rev-parse", "HEAD").stdout.strip() == before_sha
    assert update.read_state(clone)["rolled_back_from"]


def test_update_error_paths_for_rollback_diverged_trial_and_config(
    tmp_path, monkeypatch, capsys
):
    update = _update()

    # Rollback on non-git dir
    non_git = tmp_path / "non_git"
    non_git.mkdir()
    assert update.rollback(non_git) == 1
    assert "not a git checkout" in capsys.readouterr().err

    # Trial failure via CLI
    monkeypatch.setattr(update, "PACK", non_git)
    assert update.main(["trial"]) == 1
    assert "trial:" in capsys.readouterr().err
    assert update.main(["apply", "--yes"]) == 1
    assert "update:" in capsys.readouterr().err

    # Rollback with no previous commit recorded, then invalid previous_commit
    remote, clone = _repo(tmp_path)
    assert update.rollback(clone) == 1
    assert "no previous commit recorded" in capsys.readouterr().err
    update.write_state(clone, {"previous_commit": "nonexistent-ref"})
    assert update.rollback(clone) == 1
    assert "not found" in capsys.readouterr().err

    # Diverged checkout refuses apply --yes
    _advance(remote, tmp_path)
    (clone / "local_only.txt").write_text("local\n", encoding="utf-8")
    _git(clone, "add", "local_only.txt")
    _git(clone, "commit", "-m", "local diverge")
    assert update.apply(clone, {"projects": {}}, yes=True) == 1
    assert "diverged from origin" in capsys.readouterr().err

    # Trial with a configured project exercises _run_tool against doctor.py and arch.py
    trial_proj = tmp_path / "proj"
    trial_proj.mkdir()
    (clone / "tools" / "design").mkdir(parents=True, exist_ok=True)
    (clone / "tools" / "doctor.py").write_text("print('doctor ok')\n", encoding="utf-8")
    (clone / "tools" / "design" / "arch.py").write_text(
        "print('arch ok')\n", encoding="utf-8"
    )
    _git(clone, "add", "tools")
    _git(clone, "commit", "-m", "add stub tools")

    other2 = tmp_path / "other2"
    subprocess.run(
        ["git", "clone", str(remote), str(other2)], check=True, capture_output=True
    )
    (other2 / "tools" / "design").mkdir(parents=True, exist_ok=True)
    (other2 / "tools" / "doctor.py").write_text(
        "print('doctor ok')\n", encoding="utf-8"
    )
    (other2 / "tools" / "design" / "arch.py").write_text(
        "print('arch ok')\n", encoding="utf-8"
    )
    _git(other2, "add", "-A")
    _git(other2, "commit", "-m", "tools on remote")
    _git(other2, "push")
    _git(clone, "fetch")

    (clone / "config" / "pack.json").write_text(
        json.dumps(
            {
                "default_project": "demo",
                "projects": {"demo": {"project_root": str(trial_proj)}},
            }
        ),
        encoding="utf-8",
    )
    rows = update.trial(clone)
    assert len(rows) == 4
    assert all(code == 0 for _, code, _ in rows)
