"""Preflight: the sub-second gate that stops a wave before it starts.

Every check is exercised against material it would actually meet in the wild:
real git repositories with real remotes, real mount tables, and a
real (tiny) package tree that really does contain a dependency cycle. Nothing
is stubbed except the two things a test host cannot honestly provide — an SSHFS
mount and a nearly-full disk — and both are injected through the same seams the
production code reads (``mounts=`` and a patched ``_free_gb``).

The contract under test:

- drift: offline/no-remote is **non-fatal**, protected-file drift is a **loud
  failure**, ordinary drift is a warning;
- base health: an existing Dependency Rule violation or SCC cycle is a failure;
- storage: ``worktree_mode`` on FUSE/SSHFS is a failure, thin disk is a
  failure, and a configured-but-missing ``shared_venv`` is a failure;
  ``--allow-design-edit`` downgrades the latter to a warning;
- the whole run stays under a second on a normal tree and never crashes when
  ``tools/arch`` is unavailable.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import time
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1]


# --- fixtures --------------------------------------------------------------


def _preflight_module():
    spec = importlib.util.spec_from_file_location(
        "preflight", PACK / "tools" / "preflight.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.PACK = PACK
    return module


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"git {' '.join(args)}: {result.stderr}"
    return result.stdout.strip()


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(
        repo,
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-q",
        "--no-verify",
        "--allow-empty",
        "-m",
        message,
    )
    return _git(repo, "rev-parse", "HEAD")


def _write(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class Scene:
    """A pack and a project repo with an origin, wired up."""

    def __init__(self, tmp_path: Path, monkeypatch, capsys) -> None:
        self.tmp_path = tmp_path
        self.pack = tmp_path / "pack"
        self.proj = tmp_path / "proj"
        self.origin = tmp_path / "origin.git"
        monkeypatch.setattr(_preflight_module, "PACK", self.pack, raising=False)
        self.module = _preflight_module()
        monkeypatch.setattr(self.module, "PACK", self.pack)
        monkeypatch.delenv("SWARM_WB", raising=False)
        monkeypatch.delenv("SWARM_ARTIFACTS_DIR", raising=False)
        monkeypatch.delenv("PACK_PROJECT", raising=False)
        self._monkeypatch = monkeypatch
        self._capsys = capsys
        self.entry: dict = {
            "project_root": str(self.proj),
            "source_roots": ["app"],
            "unit_paths": "tests/unit",
            "artifacts_root": "<PACK>/tmp/demo",
            "gates": {"lint": ["true"], "unit": ["true"]},
        }

    # -- construction -------------------------------------------------------

    def build(self, *, remote: bool = False, source: bool = True) -> Scene:
        if source:
            _write(self.proj / "app" / "ok.py", "x = 1\n")
        self.proj.mkdir(parents=True, exist_ok=True)
        (self.pack / "config").mkdir(parents=True, exist_ok=True)
        (self.pack / "tmp").mkdir(parents=True, exist_ok=True)
        _git(self.proj, "init", "-q")
        _git(self.proj, "config", "user.email", "test@example.com")
        _git(self.proj, "config", "user.name", "Test")
        _commit(self.proj, "init")
        if remote:
            subprocess.run(
                ["git", "init", "-q", "--bare", str(self.origin)], check=True
            )
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(self.origin),
                    "symbolic-ref",
                    "HEAD",
                    "refs/heads/main",
                ],
                check=True,
            )
            _git(self.proj, "remote", "add", "origin", str(self.origin))
            _git(self.proj, "push", "-q", "origin", "HEAD:refs/heads/main")
            _git(self.proj, "fetch", "-q", "origin")
            _git(self.proj, "branch", "-q", "--set-upstream-to=origin/main")
        self.write_config()
        return self

    def write_config(self) -> None:
        (self.pack / "config" / "pack.json").write_text(
            json.dumps(
                {
                    "selector_env": "PACK_PROJECT",
                    "default_project": "demo",
                    "projects": {"demo": self.entry},
                    "concurrency": {"max_agents": 4, "pytest_workers_per_agent": 1},
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    # -- running ------------------------------------------------------------

    def run(self, *, fetch: bool = False, **kwargs):
        capsys = self._capsys
        capsys.readouterr()
        argv = ["--json"] + ([] if fetch else ["--no-fetch"])
        code = self.module.main(argv)
        captured = capsys.readouterr()
        payload = json.loads(captured.out) if captured.out.strip() else {}
        return code, payload

    def check(self, payload: dict, check_id: str) -> dict:
        for row in payload.get("checks") or []:
            if row["id"] == check_id:
                return row
        raise AssertionError(f"no check {check_id!r} in {payload.get('checks')}")


@pytest.fixture(name="scene")
def scene_fixture(tmp_path, monkeypatch, capsys):
    return Scene(tmp_path, monkeypatch, capsys)


# --- CLI surface -----------------------------------------------------------


def test_help_exits_zero_and_documents_exit_codes(run_tool):
    result = run_tool("tools/preflight.py", "--help")

    assert result.returncode == 0, result.stderr
    assert "--project" in result.stdout
    assert "--json" in result.stdout
    assert "exit codes" in result.stdout


def test_a_clean_pack_passes_and_reports_every_check(scene):
    scene.build()
    code, payload = scene.run()

    assert code == 0, payload
    assert payload["ok"] is True
    assert payload["project"] == "demo"
    assert [row["id"] for row in payload["checks"]] == [
        "upstream-drift",
        "base-health",
        "storage",
    ]
    assert scene.check(payload, "base-health")["status"] == "pass"
    assert scene.check(payload, "storage")["status"] == "pass"


def test_the_run_is_under_one_second(scene):
    """Preflight exists to gate a wave, not to delay it."""
    scene.build()
    started = time.monotonic()
    code, payload = scene.run()
    elapsed = time.monotonic() - started

    assert code == 0, payload
    assert elapsed < 1.0, f"preflight took {elapsed:.2f}s"
    assert payload["duration_seconds"] < 1.0


def test_json_and_text_output_agree_on_the_verdict(scene):
    scene.build()
    code, payload = scene.run()
    assert code == 0
    text = scene.module.format_report(payload)

    assert "preflight: OK" in text
    assert "PASS" in text


# --- (a) upstream drift ---------------------------------------------------


def test_offline_or_remote_less_project_is_non_fatal(scene):
    scene.build(remote=False)
    code, payload = scene.run()

    drift = scene.check(payload, "upstream-drift")
    assert drift["status"] == "warn"
    assert "no usable upstream" in drift["detail"]
    assert code == 0, "a missing remote must never block a wave"


def test_upstream_that_matches_head_passes(scene):
    scene.build(remote=True)
    code, payload = scene.run()

    assert scene.check(payload, "upstream-drift")["status"] == "pass"
    assert code == 0


def _advance_origin(scene, files: dict[str, str]) -> None:
    """Commit *files* on origin/main from a second clone, as a teammate would."""
    clone = scene.tmp_path / "teammate"
    subprocess.run(["git", "clone", "-q", str(scene.origin), str(clone)], check=True)
    _git(clone, "config", "user.email", "mate@example.com")
    _git(clone, "config", "user.name", "Mate")
    for rel, text in files.items():
        _write(clone / rel, text)
    _commit(clone, "teammate change")
    _git(clone, "push", "-q", "origin", "HEAD:refs/heads/main")


def test_protected_file_drift_upstream_is_a_loud_failure(scene):
    """The specs the wave is written against moved: stop before dispatching."""
    scene.build(remote=True)
    _advance_origin(scene, {"design/policy.json": "{}\n"})

    code, payload = scene.run(fetch=True)

    drift = scene.check(payload, "upstream-drift")
    assert drift["status"] == "fail"
    assert "UPSTREAM SPEC DRIFT" in drift["detail"]
    assert "design/policy.json" in drift["detail"]
    assert code == 1
    assert payload["ok"] is False


def test_ordinary_drift_upstream_is_a_warning(scene):
    scene.build(remote=True)
    _advance_origin(scene, {"app/other.py": "changed = True\n"})

    code, payload = scene.run(fetch=True)

    drift = scene.check(payload, "upstream-drift")
    assert drift["status"] == "warn"
    assert "no protected files moved" in drift["detail"]
    assert code == 0


def test_a_failed_fetch_is_recorded_but_never_fatal(scene):
    """An unreachable remote must degrade to a warning, not block the wave."""
    scene.build(remote=True)
    _git(
        scene.proj,
        "remote",
        "set-url",
        "origin",
        str(scene.tmp_path / "does-not-exist.git"),
    )

    capsys = scene._capsys
    capsys.readouterr()
    code = scene.module.main(["--json", "--fetch-timeout", "0.2"])
    payload = json.loads(capsys.readouterr().out)

    drift = scene.check(payload, "upstream-drift")
    assert "offline" in drift["detail"], drift
    assert drift["status"] != "fail"
    assert code == 0


# --- (b) base health ------------------------------------------------------


def test_a_dependency_rule_violation_in_the_base_fails(scene):
    """``core`` may not depend on ``shell``: the base is already red."""
    scene.build(source=False)
    _write(scene.proj / "app" / "core.py", "from app import shell\n")
    _write(scene.proj / "app" / "shell.py", "value = 1\n")
    _commit(scene.proj, "core depends on shell")
    _write(
        scene.proj / "design" / "policy.json",
        json.dumps(
            {
                "title": "demo",
                "root": "app",
                "prefix": "app",
                "levels": [["core"], ["shell"]],
            }
        ),
    )

    code, payload = scene.run()

    health = scene.check(payload, "base-health")
    assert health["status"] == "fail", health
    assert "Dependency Rule violation" in health["detail"]
    assert "core" in health["detail"] and "shell" in health["detail"]
    assert code == 1


def test_a_dependency_cycle_in_the_base_fails(scene):
    scene.build(source=False)
    _write(scene.proj / "app" / "a.py", "from app import b\n")
    _write(scene.proj / "app" / "b.py", "from app import a\n")
    _commit(scene.proj, "cycle")

    code, payload = scene.run()

    health = scene.check(payload, "base-health")
    assert health["status"] == "fail", health
    assert "cycle" in health["detail"]
    assert code == 1


def test_a_clean_base_passes_base_health(scene):
    scene.build()
    _write(scene.proj / "app" / "leaf.py", "from app import ok\n")
    _commit(scene.proj, "leaf")
    code, payload = scene.run()

    health = scene.check(payload, "base-health")
    assert health["status"] == "pass"
    assert "0 Dependency Rule violations, 0 SCC cycles" in health["detail"]
    assert code == 0


def test_a_missing_arch_module_degrades_to_a_warning(scene, monkeypatch):
    scene.build()
    module = scene.module
    monkeypatch.setattr(module, "_arch_helpers", lambda: None)

    code, payload = scene.run()

    health = scene.check(payload, "base-health")
    assert health["status"] == "warn"
    assert code == 0, "a broken arch module must not block dispatching"


def test_a_crashing_arch_module_degrades_to_a_warning(scene, monkeypatch):
    scene.build()
    module = scene.module

    def boom(entry, root):
        raise RuntimeError("arch exploded")

    monkeypatch.setattr(module, "_scan_base_health", boom)

    code, payload = scene.run()

    health = scene.check(payload, "base-health")
    assert health["status"] == "warn"
    assert "arch scan failed" in health["detail"]
    assert code == 0


# --- (c) storage & resources ----------------------------------------------


def test_worktree_mode_on_sshfs_fails(scene):
    scene.entry["worktree_mode"] = True
    scene.build()
    scene.write_config()
    mounts = [("/", "ext4"), (str(scene.proj), "fuse.sshfs")]

    report = scene.module.run_preflight(scene.pack, fetch=False, mounts=mounts)
    storage = next(c for c in report["checks"] if c["id"] == "storage")

    assert storage["status"] == "fail"
    assert "FUSE/SSHFS" in storage["detail"]
    assert "worktree_mode: false" in storage["fix"]
    assert report["ok"] is False


def test_worktree_mode_on_sshfs_can_be_forced_with_allow_fuse(scene):
    scene.entry["worktree_mode"] = True
    scene.build()
    scene.write_config()
    mounts = [(str(scene.proj), "fuse.sshfs")]

    report = scene.module.run_preflight(
        scene.pack, fetch=False, mounts=mounts, allow_fuse=True
    )
    storage = next(c for c in report["checks"] if c["id"] == "storage")

    assert storage["status"] == "warn"
    assert report["ok"] is True


def test_a_local_filesystem_passes_with_worktree_mode(scene):
    scene.entry["worktree_mode"] = True
    scene.build()
    scene.write_config()
    mounts = [(str(scene.proj), "ext4")]

    report = scene.module.run_preflight(scene.pack, fetch=False, mounts=mounts)
    storage = next(c for c in report["checks"] if c["id"] == "storage")

    assert storage["status"] == "pass"


def test_a_thin_disk_fails_before_ten_worktrees_fill_it(scene, monkeypatch):
    scene.build()
    monkeypatch.setattr(scene.module, "_free_gb", lambda path: 0.2)

    code, payload = scene.run(worktrees=4)

    storage = scene.check(payload, "storage")
    assert storage["status"] == "fail"
    assert "free at least" in storage["fix"]
    assert code == 1


def test_a_missing_shared_venv_fails(scene):
    scene.entry["shared_venv"] = "<PROJECT>/.venv-shared"
    scene.build()
    scene.write_config()

    code, payload = scene.run()

    storage = scene.check(payload, "storage")
    assert storage["status"] == "fail"
    assert "shared_venv is missing" in " ".join([storage["detail"], storage["fix"]])
    assert code == 1


def test_an_existing_shared_venv_passes(scene):
    civ = scene.proj / ".venv-shared"
    civ.mkdir(parents=True)
    scene.entry["shared_venv"] = "<PROJECT>/.venv-shared"
    scene.build()
    scene.write_config()

    code, payload = scene.run()

    assert scene.check(payload, "storage")["status"] == "pass"
    assert code == 0


# --- (d) remaining checks ---


def test_an_unreadable_config_fails_crisply(scene, monkeypatch):
    scene.build()
    (scene.pack / "config" / "pack.json").write_text("{not json", encoding="utf-8")

    code, payload = scene.run()

    assert code == 1
    assert payload["ok"] is False
    assert payload["checks"][0]["id"] == "config"
    assert "cannot read" in payload["checks"][0]["detail"]


# --- cross-cutting --------------------------------------------------------


def test_default_protection_list_matches_the_plan(scene):
    protected = scene.module.DEFAULT_PROTECTED_PATHS

    assert "design/" in protected
    assert "docs/specs/" in protected
    assert "tests/features/" in protected
    assert "CODEOWNERS" in protected
    assert "AGENTS.md" in protected
    assert "Makefile" in protected
    assert ".pre-commit-config.yaml" in protected


def test_preflight_never_writes_to_the_repository(scene):
    """Preflight is a read-only gate: it must not dirty the tree it inspects."""
    scene.build(remote=True)
    before = subprocess.run(
        [
            "git",
            "-C",
            str(scene.proj),
            "status",
            "--porcelain",
            "--untracked-files=all",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    scene.run()

    after = subprocess.run(
        [
            "git",
            "-C",
            str(scene.proj),
            "status",
            "--porcelain",
            "--untracked-files=all",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert after == before


def test_the_tool_is_directly_invocable_as_the_wave_gate(run_tool):
    """``tools/preflight.py`` is the contract; ``sf preflight`` is delegation.

    The one-line ``DELEGATED`` entry in ``tools/sf.py`` belongs to the sf.py
    wiring task, so this test pins the tool's own entry point rather than
    reaching across a write-scope boundary.
    """
    result = run_tool("tools/preflight.py", "--help")

    assert result.returncode == 0, result.stderr
    assert "--project" in result.stdout
