"""The repo-native quality contract export: neutral files, local enforcement.

`export-contract` is the seam between this harness and a project that never
installs it. These tests pin the whole promise: every expected file appears,
nothing carries a single branding token, no CI configuration is invented, the
Makefile fence stays idempotent, `--dry-run` writes nothing at all, and the
emitted standalone gate really runs — `--help` and all five checks — as a
subprocess with no harness on its path.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACK / "tools" / "shared"))
sys.path.insert(0, str(PACK / "tools"))

EXPECTED = [
    "AGENTS.md",
    "CLAUDE.md",
    "Makefile",
    ".pre-commit-config.yaml",
    ".githooks/pre-push",
    "CODEOWNERS",
]
STANDALONE = "scripts/quality_gate.py"
LEAK_TOKENS = ("swarm-forge", "swarmforge", "SWARM_WB", "PACK_PROJECT", "sf.py")


def _module(name: str):
    spec = importlib.util.spec_from_file_location(name, PACK / "tools" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    # Dataclasses resolve their annotations through `sys.modules`, so the module
    # has to be registered before it executes.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _write(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _project(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A pack, a project tree, and the config that binds them."""
    pack = tmp_path / "pack"
    project = tmp_path / "proj"
    _write(project / "app" / "core" / "__init__.py")
    _write(project / "app" / "__init__.py")
    _write(project / "app" / "core" / "mathx.py", "def add(a, b):\n    return a + b\n")
    _write(
        project / "tests" / "unit" / "test_mathx.py", "def test_add():\n    assert 1\n"
    )
    _write(project / "tests" / "features" / "demo.feature", "Feature: demo\n")
    _write(project / "tests" / "acceptance" / "run_acceptance.py", "print('ok')\n")
    _write(project / "design" / "policy.json", json.dumps({"levels": [["core"]]}))
    _write(project / "design" / "baseline.json", "{}\n")
    config = {
        "selector_env": "PACK_PROJECT",
        "default_project": "demo",
        "thresholds": {"crap": 9.5, "dry": 0.78, "min_lines": 4, "min_nodes": 20},
        "projects": {
            "demo": {
                "project_root": str(project),
                "source_roots": ["app"],
                "unit_paths": "tests/unit",
                "features": "tests/features",
                "design_root": "design",
                "policy_file": "design/policy.json",
                "baseline_file": "design/baseline.json",
            }
        },
    }
    _write(pack / "config" / "pack.json", json.dumps(config))
    return pack, project, pack / "config" / "pack.json"


@pytest.fixture(name="export")
def export_fixture(tmp_path, monkeypatch):
    """A ready-to-call exporter bound to a throwaway pack and project."""
    pack, project, config_path = _project(tmp_path)
    module = _module("export_contract")
    monkeypatch.setattr(module, "PACK", pack)
    monkeypatch.setenv("SWARM_CONFIG", str(config_path))
    monkeypatch.delenv("PACK_PROJECT", raising=False)
    monkeypatch.chdir(tmp_path)
    return module, project


def _export(export, *args: str) -> int:
    module, _ = export
    return module.main(list(args))


def _all_texts(root: Path) -> dict[str, str]:
    """Every generated file, keyed by its path relative to *root*."""
    texts: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            texts[path.relative_to(root).as_posix()] = path.read_text(
                encoding="utf-8", errors="replace"
            )
    return texts


# --- the manifest ----------------------------------------------------------


def test_export_writes_every_contracted_file(export, tmp_path, capsys):
    target = tmp_path / "out"

    assert _export(export, "--target", str(target), "--include-standalone-gate") == 0

    for name in [*EXPECTED, STANDALONE]:
        assert (target / name).is_file(), f"missing {name}"
    assert not (target / ".gitlab-ci.yml").exists()
    assert not (target / ".github").exists()
    assert "created" in capsys.readouterr().out


def test_export_without_the_flag_omits_the_standalone_gate(export, tmp_path):
    target = tmp_path / "out"

    assert _export(export, "--target", str(target)) == 0

    assert (target / "AGENTS.md").is_file()
    assert not (target / STANDALONE).exists()


def test_export_defaults_the_target_to_the_project_root(export):
    _, project = export
    project.mkdir(parents=True, exist_ok=True)

    assert _export(export) == 0

    assert (project / "AGENTS.md").is_file()
    assert (project / "CODEOWNERS").is_file()


def test_export_creates_missing_parent_directories(export, tmp_path):
    target = tmp_path / "deep" / "nested" / "place"

    assert _export(export, "--target", str(target), "--include-standalone-gate") == 0

    assert (target / ".githooks" / "pre-push").is_file()
    assert (target / "scripts" / "quality_gate.py").is_file()


def test_the_hook_and_the_gate_are_executable(export, tmp_path):
    target = tmp_path / "out"

    assert _export(export, "--target", str(target), "--include-standalone-gate") == 0

    for name in (".githooks/pre-push", STANDALONE):
        mode = (target / name).stat().st_mode
        assert mode & 0o111, f"{name} is not executable"


# --- the zero-branding promise --------------------------------------------


def test_no_generated_byte_carries_any_brand_token(export, tmp_path):
    target = tmp_path / "out"

    assert _export(export, "--target", str(target), "--include-standalone-gate") == 0

    texts = _all_texts(target)
    assert set(texts) >= {*EXPECTED, STANDALONE}
    leaks: list[str] = []
    for name, text in texts.items():
        lowered = text.lower()
        for token in LEAK_TOKENS:
            for match in re.finditer(re.escape(token.lower()), lowered):
                line = text[: match.start()].count("\n") + 1
                leaks.append(f"{name}:{line}: {token!r}")
    assert not leaks, "branding leaked into the export:\n" + "\n".join(leaks)


def test_the_exporter_refuses_to_write_a_leak(export, monkeypatch, tmp_path):
    module, _ = export
    target = tmp_path / "out"
    monkeypatch.setattr(module, "AGENTS_MD", module.AGENTS_MD + "\nsee swarm-forge\n")

    assert module.main(["--target", str(target)]) == 1

    assert not (target / "AGENTS.md").exists()


def test_no_ci_configuration_is_ever_generated(export, tmp_path):
    target = tmp_path / "out"

    assert _export(export, "--target", str(target), "--include-standalone-gate") == 0

    created = {path.relative_to(target).as_posix() for path in target.rglob("*")}
    assert ".gitlab-ci.yml" not in created
    assert not any(name.startswith(".github/") for name in created)
    assert not (target / ".gitlab-ci.yml").exists()


def test_the_generated_documents_state_the_local_enforcement_model(export, tmp_path):
    target = tmp_path / "out"
    assert _export(export, "--target", str(target), "--include-standalone-gate") == 0

    agents = (target / "AGENTS.md").read_text(encoding="utf-8")
    assert "make check-fast" in agents
    assert "make check" in agents
    assert "is not None" in agents
    assert "raises(Exception)" in agents
    assert ".feature" in agents
    assert "Dependency Rule" in agents
    assert "CRAP" in agents and "9.5" in agents
    assert "DRY" in agents and "0.78" in agents
    assert "design/baseline.json" in agents
    assert "no CI service" in agents


def test_project_thresholds_drive_the_exported_budgets(export, tmp_path):
    target = tmp_path / "out"
    assert _export(export, "--target", str(target), "--include-standalone-gate") == 0

    makefile = (target / "Makefile").read_text(encoding="utf-8")
    gate = (target / STANDALONE).read_text(encoding="utf-8")
    assert "CRAP_THRESHOLD ?= 9.5" in makefile
    assert "DRY_THRESHOLD ?= 0.78" in makefile
    assert "DEFAULT_CRAP = 9.5" in gate
    assert "DEFAULT_DRY = 0.78" in gate


def test_the_makefile_targets_cover_both_tiers(export, tmp_path):
    target = tmp_path / "out"
    assert _export(export, "--target", str(target), "--include-standalone-gate") == 0

    makefile = (target / "Makefile").read_text(encoding="utf-8")
    assert "check-fast:" in makefile
    assert "check:" in makefile
    assert "$(RUFF) check" in makefile
    assert "$(RUFF) format --check" in makefile
    assert "$(COVERAGE) run --branch" in makefile
    assert "$(COVERAGE) lcov" in makefile
    assert "--strict-changed" in makefile
    assert "crap " in makefile and "dry " in makefile
    assert "arch " in makefile


# --- portability: generated paths never encode the operator's layout -------


def _paths_in(text: str) -> list[str]:
    """Every backticked path, Makefile value, and YAML entry in generated text."""
    found = re.findall(r"`([^`\n]+)`", text)
    found += re.findall(r"\?=\s*(\S.*)$", text, re.MULTILINE)
    found += re.findall(r"(?:--source-root|--policy|--baseline)\s+(\S+)", text)
    found += re.findall(r"^/(?:design|docs|tests|scripts|[\w.-]+)/", text, re.MULTILINE)
    return found


def _assert_no_absolute_paths(target: Path, project: Path) -> None:
    """No generated byte may name an absolute host path."""
    home = str(Path.home())
    project_prefix = str(project.resolve())
    offenders: list[str] = []
    for name, text in _all_texts(target).items():
        for line_number, line in enumerate(text.splitlines(), start=1):
            if "/home/" in line or home in line or project_prefix in line:
                offenders.append(f"{name}:{line_number}: {line.strip()[:90]}")
            if re.search(r"^[A-Za-z]:[\\/]", line):
                offenders.append(f"{name}:{line_number}: {line.strip()[:90]}")
    assert not offenders, "absolute host paths in the export:\n" + "\n".join(offenders)


def test_paths_are_project_relative_when_exported_at_the_project_root(export, tmp_path):
    _, project = export
    project.mkdir(parents=True, exist_ok=True)
    _write(project / "app" / "core" / "extra.py", "def extra():\n    return 1\n")

    assert _export(export, "--include-standalone-gate") == 0

    _assert_no_absolute_paths(project, project)
    makefile = (project / "Makefile").read_text(encoding="utf-8")
    assert "--source-root app" in makefile
    assert "UNIT_TESTS ?= tests/unit" in makefile
    assert "POLICY ?= design/policy.json" in makefile


def test_paths_are_project_relative_when_exported_to_another_directory(
    export, tmp_path
):
    """The repro from review: a staging target must not leak the host layout."""
    _, project = export
    staging = tmp_path / "staging" / "elsewhere"

    assert _export(export, "--target", str(staging), "--include-standalone-gate") == 0

    _assert_no_absolute_paths(staging, project)
    makefile = (staging / "Makefile").read_text(encoding="utf-8")
    assert "--source-root app" in makefile
    assert "UNIT_TESTS ?= tests/unit" in makefile
    assert "POLICY ?= design/policy.json" in makefile
    assert ".." not in " ".join(
        line
        for line in makefile.splitlines()
        if line.startswith(("SOURCE_ROOTS", "UNIT_TESTS", "POLICY", "BASELINE"))
    )


def test_the_two_targets_produce_identical_paths(export, tmp_path):
    """Portability stated as an equation: target choice cannot change paths."""
    _, project = export
    staging = tmp_path / "staging"

    assert _export(export, "--include-standalone-gate") == 0
    at_root = _all_texts(project)
    assert _export(export, "--target", str(staging), "--include-standalone-gate") == 0
    staged = _all_texts(staging)

    generated = {*EXPECTED, STANDALONE}
    assert generated <= set(at_root)
    assert generated <= set(staged)
    differing = {
        name: (at_root[name], staged[name])
        for name in generated
        if at_root[name] != staged[name]
    }
    assert not differing, f"paths depend on --target: {sorted(differing)}"


def test_the_export_declares_its_paths_are_project_relative(export, tmp_path, capsys):
    staging = tmp_path / "staging"

    assert _export(export, "--target", str(staging)) == 0

    out = capsys.readouterr().out
    assert "relative to the project root" in out


def test_an_absolute_declaration_is_not_copied_into_the_export(export, tmp_path):
    """An absolute acceptance command is rewritten, or dropped, never leaked."""
    module, project = export
    staging = tmp_path / "staging"
    config = json.loads((module.PACK / "config" / "pack.json").read_text())
    entry = config["projects"]["demo"]
    entry["acceptance_command"] = (
        f"python3 {project}/tests/acceptance/run_acceptance.py"
    )

    facts = module.build_facts(
        "demo",
        entry,
        project,
        staging,
        config,
        include_gate=False,
        owner="@architecture-reviewers",
    )

    assert str(project) not in facts.acceptance
    assert facts.acceptance == "$(PY) tests/acceptance/run_acceptance.py"


def test_the_exporter_refuses_absolute_paths_it_did_not_derive(
    export, monkeypatch, tmp_path
):
    module, _ = export
    staging = tmp_path / "staging"
    monkeypatch.setattr(
        module, "AGENTS_MD", module.AGENTS_MD + "\nsee /home/someone/project/app\n"
    )

    assert module.main(["--target", str(staging)]) == 1

    assert not (staging / "AGENTS.md").exists()


# --- dry run ---------------------------------------------------------------


def test_dry_run_prints_every_path_and_writes_nothing(export, tmp_path, capsys):
    target = tmp_path / "out"

    assert (
        _export(
            export, "--target", str(target), "--dry-run", "--include-standalone-gate"
        )
        == 0
    )

    printed = capsys.readouterr().out
    for name in [*EXPECTED, STANDALONE]:
        assert name in printed
    assert not target.exists()


def test_dry_run_leaves_an_existing_export_untouched(export, tmp_path):
    target = tmp_path / "out"
    assert _export(export, "--target", str(target)) == 0
    before = _all_texts(target)

    assert _export(export, "--target", str(target), "--dry-run") == 0

    assert _all_texts(target) == before


# --- the Makefile fence ----------------------------------------------------


def test_the_makefile_fence_is_idempotent(export, tmp_path):
    target = tmp_path / "out"
    assert _export(export, "--target", str(target)) == 0
    first = (target / "Makefile").read_text(encoding="utf-8")

    assert _export(export, "--target", str(target)) == 0
    second = (target / "Makefile").read_text(encoding="utf-8")

    assert first == second
    assert second.count("# BEGIN QUALITY-GATE") == 1
    assert second.count("# END QUALITY-GATE") == 1


def test_an_existing_makefile_keeps_its_own_targets(export, tmp_path):
    target = tmp_path / "out"
    _write(
        target / "Makefile",
        "# project targets\n.PHONY: build\nbuild:\n\techo built\n",
    )

    assert _export(export, "--target", str(target)) == 0

    makefile = (target / "Makefile").read_text(encoding="utf-8")
    assert "build:" in makefile
    assert "echo built" in makefile
    assert makefile.count("# BEGIN QUALITY-GATE") == 1
    assert "check-fast:" in makefile


def test_the_fence_is_replaced_in_place_not_appended(export, tmp_path):
    target = tmp_path / "out"
    _write(
        target / "Makefile",
        "head:\n\techo head\n\n"
        "# BEGIN QUALITY-GATE\nstale content\n# END QUALITY-GATE\n\n"
        "tail:\n\techo tail\n",
    )

    assert _export(export, "--target", str(target)) == 0

    makefile = (target / "Makefile").read_text(encoding="utf-8")
    assert "stale content" not in makefile
    assert makefile.index("head:") < makefile.index("# BEGIN QUALITY-GATE")
    assert makefile.index("# END QUALITY-GATE") < makefile.index("tail:")
    assert makefile.count("# BEGIN QUALITY-GATE") == 1


def test_a_rerun_reports_the_files_as_unchanged(export, tmp_path, capsys):
    target = tmp_path / "out"
    assert _export(export, "--target", str(target), "--include-standalone-gate") == 0
    capsys.readouterr()

    assert _export(export, "--target", str(target), "--include-standalone-gate") == 0

    out = capsys.readouterr().out
    assert "unchanged" in out
    assert "  created" not in out


# --- never clobber a hand-written file ------------------------------------


def test_a_foreign_file_is_skipped_and_reported(export, tmp_path, capsys):
    target = tmp_path / "out"
    _write(target / "CODEOWNERS", "# the team wrote this by hand\n* @someone\n")

    assert _export(export, "--target", str(target)) == 0

    assert (
        (target / "CODEOWNERS")
        .read_text(encoding="utf-8")
        .startswith("# the team wrote this")
    )
    assert "skipped" in capsys.readouterr().out


def test_a_previously_generated_file_is_updated(export, tmp_path, capsys):
    target = tmp_path / "out"
    assert _export(export, "--target", str(target)) == 0
    path = target / "AGENTS.md"
    path.write_text(
        path.read_text(encoding="utf-8") + "\nhand edit\n", encoding="utf-8"
    )
    capsys.readouterr()

    assert _export(export, "--target", str(target)) == 0

    assert "hand edit" not in path.read_text(encoding="utf-8")
    assert "updated" in capsys.readouterr().out


# --- the machine-readable report -----------------------------------------


def test_json_reports_each_file_status_and_counts(export, tmp_path, capsys):
    target = tmp_path / "out"

    assert (
        _export(export, "--target", str(target), "--include-standalone-gate", "--json")
        == 0
    )

    payload = json.loads(capsys.readouterr().out)
    assert payload["project"] == "demo"
    assert payload["dry_run"] is False
    assert payload["branding_leaks"] == []
    assert payload["ci_files_created"] == []
    listed = {row["path"] for row in payload["files"]}
    assert set(EXPECTED) | {STANDALONE} <= listed
    assert payload["counts"]["created"] == len(payload["files"])
    assert payload["thresholds"]["crap"] == 9.5


def test_json_marks_a_dry_run(export, tmp_path, capsys):
    target = tmp_path / "out"

    assert _export(export, "--target", str(target), "--dry-run", "--json") == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert not target.exists()


# --- the emitted standalone gate ------------------------------------------


def test_the_emitted_gate_help_exits_zero_as_a_subprocess(export, tmp_path):
    target = tmp_path / "out"
    assert _export(export, "--target", str(target), "--include-standalone-gate") == 0

    result = subprocess.run(
        [sys.executable, str(target / STANDALONE), "--help"],
        cwd=target,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "usage" in result.stdout.lower()
    for command in ("crap", "dry", "arch", "ratchet", "all"):
        assert command in result.stdout


def test_the_emitted_gate_imports_nothing_from_the_harness(export, tmp_path):
    target = tmp_path / "out"
    assert _export(export, "--target", str(target), "--include-standalone-gate") == 0

    source = (target / STANDALONE).read_text(encoding="utf-8")
    imports = {
        line.split()[1].split(".")[0]
        for line in source.splitlines()
        if line.startswith(("import ", "from "))
    }

    assert imports <= sys.stdlib_module_names, imports
    assert "tools" not in source


def test_the_emitted_gate_fails_a_high_complexity_function(export, tmp_path):
    target = tmp_path / "out"
    assert _export(export, "--target", str(target), "--include-standalone-gate") == 0
    _write(
        target / "app" / "ugly.py",
        "def ugly(a, b, c, d, e, f, g, h):\n"
        "    total = 0\n"
        + "".join(f"    if {name}:\n        total += 1\n" for name in "abcdefgh")
        + "    for item in (a, b, c, d, e, f, g, h):\n"
        "        if item:\n            total += item\n"
        "        elif item is None:\n            total -= 1\n"
        "        else:\n            total += 2\n"
        "    return total\n",
    )

    result = subprocess.run(
        [
            sys.executable,
            str(target / STANDALONE),
            "crap",
            "--source-root",
            "app",
            "--no-coverage",
            "--threshold",
            "9.5",
        ],
        cwd=target,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert "complexity" in result.stderr


def test_the_emitted_gate_fails_a_dependency_cycle(export, tmp_path):
    target = tmp_path / "out"
    assert _export(export, "--target", str(target), "--include-standalone-gate") == 0
    _write(target / "app" / "left.py", "from app import right\n")
    _write(target / "app" / "right.py", "from app import left\n")

    result = subprocess.run(
        [sys.executable, str(target / STANDALONE), "arch", "--source-root", "app"],
        cwd=target,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert "dependency cycle" in result.stderr


def test_the_emitted_gate_fails_a_layer_violation(export, tmp_path):
    target = tmp_path / "out"
    assert _export(export, "--target", str(target), "--include-standalone-gate") == 0
    _write(target / "app" / "shell" / "__init__.py")
    _write(target / "app" / "shell" / "outer.py", "def outer():\n    return 1\n")
    _write(target / "app" / "core" / "inner.py", "from app.shell.outer import outer\n")
    _write(
        target / "design" / "policy.json",
        json.dumps({"root": "app", "levels": [["core"], ["shell"]]}),
    )

    result = subprocess.run(
        [
            sys.executable,
            str(target / STANDALONE),
            "arch",
            "--source-root",
            "app",
            "--policy",
            "design/policy.json",
        ],
        cwd=target,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert "dependency rule" in result.stderr


def test_the_emitted_gate_fails_a_near_duplicate_pair(export, tmp_path):
    target = tmp_path / "out"
    assert _export(export, "--target", str(target), "--include-standalone-gate") == 0
    body = (
        "def {name}(values, limit):\n"
        "    total = 0\n"
        "    for value in values:\n"
        "        if value > limit:\n"
        "            total += value\n"
        "        elif value == limit:\n"
        "            total += limit\n"
        "        else:\n"
        "            total -= value\n"
        "    return total * 2\n"
    )
    _write(target / "app" / "first.py", body.format(name="first"))
    _write(target / "app" / "second.py", body.format(name="second"))

    result = subprocess.run(
        [
            sys.executable,
            str(target / STANDALONE),
            "dry",
            "--source-root",
            "app",
            "--threshold",
            "0.78",
            "--min-lines",
            "4",
            "--min-nodes",
            "20",
        ],
        cwd=target,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert "DRY" in result.stderr


# --- the pre-push ratchet guard -------------------------------------------


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            "git",
            "-C",
            str(root),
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


@pytest.fixture(name="guarded")
def guarded_fixture(export, tmp_path):
    """A git checkout holding an export, with the seeded commit as the base."""
    target = tmp_path / "repo"
    assert _export(export, "--target", str(target), "--include-standalone-gate") == 0
    _write(
        target / "tests" / "features" / "one.feature", "Feature: one\n  Scenario: a\n"
    )
    _write(target / "app" / "thing.py", "def thing():\n    return 1\n")
    assert _git(target, "init", "-q", ".").returncode == 0
    assert _git(target, "add", "-A").returncode == 0
    assert _git(target, "commit", "-qm", "seed").returncode == 0
    return target


def _ratchet(target: Path, base: str = "HEAD") -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            sys.executable,
            str(target / STANDALONE),
            "ratchet",
            "--root",
            ".",
            "--base",
            base,
        ],
        cwd=target,
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_ratchet_guard_passes_a_clean_tree(guarded):
    result = _ratchet(guarded)

    assert result.returncode == 0, result.stderr
    assert "clean" in result.stdout


def test_the_ratchet_guard_rejects_new_baseline_debt(guarded):
    _write(
        guarded / "design" / "baseline.json",
        json.dumps({"app.thing:thing": {"cc": 4, "crap": 12.0, "cov": 0.2}}),
    )

    result = _ratchet(guarded)

    assert result.returncode == 2
    assert "new baseline exemption" in result.stderr


def test_the_ratchet_guard_rejects_growing_baseline_debt(guarded):
    _write(
        guarded / "design" / "baseline.json",
        json.dumps({"app.thing:thing": {"cc": 4, "crap": 6.0, "cov": 0.2}}),
    )
    assert _git(guarded, "add", "-A").returncode == 0
    assert _git(guarded, "commit", "-qm", "record debt").returncode == 0
    _write(
        guarded / "design" / "baseline.json",
        json.dumps({"app.thing:thing": {"cc": 4, "crap": 9.0, "cov": 0.2}}),
    )

    result = _ratchet(guarded)

    assert result.returncode == 2
    assert "grew" in result.stderr


def test_the_ratchet_guard_rejects_a_relaxed_threshold(guarded):
    _write(
        guarded / "design" / "policy.json",
        json.dumps({"levels": [["core"]], "thresholds": {"crap": 9.5}}),
    )
    assert _git(guarded, "add", "-A").returncode == 0
    assert _git(guarded, "commit", "-qm", "declare the budget").returncode == 0
    _write(
        guarded / "design" / "policy.json",
        json.dumps({"levels": [["core"]], "thresholds": {"crap": 25}}),
    )

    result = _ratchet(guarded)

    assert result.returncode == 2
    assert "relaxed" in result.stderr


def test_the_ratchet_guard_rejects_deleted_scenarios(guarded):
    _write(guarded / "tests" / "features" / "one.feature", "Feature: one\n")

    result = _ratchet(guarded)

    assert result.returncode == 2
    assert "scenarios deleted" in result.stderr


def test_the_ratchet_guard_rejects_a_new_skip_marker(guarded):
    _write(
        guarded / "app" / "sneaky.py",
        "import pytest\n\n\n@pytest.mark.skip\ndef helper():\n    return 1\n",
    )
    assert _git(guarded, "add", "-A").returncode == 0
    assert _git(guarded, "commit", "-qm", "smuggle a skip").returncode == 0

    result = _ratchet(guarded, "HEAD~1")

    assert result.returncode == 2
    assert "skip/xfail marker" in result.stderr


def test_the_ratchet_guard_rejects_a_noqa_on_a_changed_line(guarded):
    _write(
        guarded / "app" / "thing.py",
        "def thing():\n    return 1  # noqa: PLR2004\n",
    )

    result = _ratchet(guarded)

    assert result.returncode == 2
    assert "noqa" in result.stderr


def test_the_ratchet_guard_ignores_markers_inside_strings(guarded):
    """A regex or a help string that mentions a marker is not a suppression."""
    _write(
        guarded / "app" / "thing.py",
        'MARKERS = ("@pytest.mark.skip", "# noqa")\n\n\n'
        "def thing():\n    return MARKERS[0]\n",
    )

    result = _ratchet(guarded)

    assert result.returncode == 0, result.stderr


# --- the pre-push hook -----------------------------------------------------


def test_the_pre_push_hook_is_a_runnable_script(guarded):
    hook = guarded / ".githooks" / "pre-push"

    result = subprocess.run(
        ["sh", "-n", str(hook)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stderr == ""


def test_the_pre_push_hook_runs_make_check_and_the_guard(guarded):
    hook = (guarded / ".githooks" / "pre-push").read_text(encoding="utf-8")

    assert "make check" in hook
    assert "ratchet" in hook
    assert "the ratchet guard rejected this push" in hook


def _run_hook(guarded, tmp_path: Path) -> subprocess.CompletedProcess:
    """Run the hook with a stubbed `make`, so only the guard can fail it."""
    stub = tmp_path / "stub"
    _write(stub / "make", "#!/bin/sh\nexit 0\n")
    (stub / "make").chmod(0o755)
    local_sha = _git(guarded, "rev-parse", "HEAD").stdout.strip()
    return subprocess.run(
        ["sh", str(guarded / ".githooks" / "pre-push")],
        cwd=guarded,
        input=f"refs/heads/main {local_sha} refs/heads/main {local_sha}\n",
        capture_output=True,
        text=True,
        check=False,
        env={
            "PATH": f"{stub}:/usr/bin:/bin",
            "HOME": str(Path.home()),
        },
    )


def test_the_pre_push_hook_passes_a_clean_push(guarded, tmp_path):
    result = _run_hook(guarded, tmp_path)

    assert result.returncode == 0, result.stderr
    assert "contract intact" in result.stderr


def test_the_pre_push_hook_blocks_a_tampered_push(guarded, tmp_path):
    _write(
        guarded / "design" / "policy.json",
        json.dumps({"levels": [["core"]], "thresholds": {"crap": 9.5}}),
    )
    assert _git(guarded, "add", "-A").returncode == 0
    assert _git(guarded, "commit", "-qm", "declare the budget").returncode == 0
    _write(
        guarded / "design" / "policy.json",
        json.dumps({"levels": [["core"]], "thresholds": {"crap": 99}}),
    )

    result = _run_hook(guarded, tmp_path)

    assert result.returncode != 0
    assert "the ratchet guard rejected this push" in result.stderr
