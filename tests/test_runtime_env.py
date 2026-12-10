"""P1 — one runtime-env builder for gates *and* workbenches, plus a coverage guard.

Two defects are pinned here.

*Split brain.* ``tools/workbench.py`` exported ``SWARM_WORKTREE``/
``SWARM_WORKDIR`` while ``tools/gate.py`` exported neither, so a gate
subprocess never learned which tree it ran in. :mod:`runtimeenv` is now the one
builder both call; these tests prove its identity invariants with and without a
worktree, prove ``wb env --json`` still emits exactly the keys and values it
emitted before the refactor, and prove a real gate subprocess carries the
worktree identity into its environment and working directory.

*Empty coverage.* A coverage run that collects nothing exits 0, and CRAP then
scores every source line as untested and maximally complex. The guard fails
closed on either independent signal — the tool's own ``No data was collected``
warning, or artefacts with no executed line — so these tests drive it through
the real step loop with a synthetic pack, and against the populated artefact a
genuine run leaves on this machine.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACK / "tools" / "shared"))
sys.path.insert(0, str(PACK / "tools"))

import runtimeenv


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _load(name: str, path: Path):
    """Load one tool module the way the contract suite does."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(name="workbench")
def workbench_fixture():
    return _load("runtimeenv_workbench", PACK / "tools" / "workbench.py")


@pytest.fixture(name="gate")
def gate_fixture():
    module = _load("runtimeenv_gate", PACK / "tools" / "gate.py")
    module._reset_xdist_probe()
    return module


@pytest.fixture(autouse=True)
def _isolate_environment(monkeypatch):
    """A developer's workbench/tooling env must never decide a test's verdict."""
    for key in (
        "PACK_PROJECT",
        "SWARM_WB",
        "SWARM_WORKDIR",
        "SWARM_WORKTREE",
        "SWARM_ARTIFACTS_DIR",
        "SWARM_CONFIG",
        "COVERAGE_FILE",
        "PYTEST_ADDOPTS",
    ):
        monkeypatch.delenv(key, raising=False)


def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    )


def _make_repo(root: Path) -> Path:
    """A real repository with one commit, so worktree creation is real git."""
    (root / "app").mkdir(parents=True)
    (root / "app" / "calc.py").write_text("x = 1\n", encoding="utf-8")
    (root / "tests" / "unit").mkdir(parents=True)
    (root / "tests" / "unit" / "test_calc.py").write_text(
        "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
    )
    _git("init", cwd=root)
    _git("config", "user.email", "test@example.com", cwd=root)
    _git("config", "user.name", "Test", cwd=root)
    _git("add", ".", cwd=root)
    _git("commit", "-m", "init", cwd=root)
    return root


def _make_pack(tmp_path: Path, repo: Path, *, gates: dict | None = None) -> Path:
    """A one-project pack whose artefacts live inside the pack, never the repo."""
    pack = tmp_path / "pack"
    entry: dict = {
        "project_root": str(repo),
        "source_roots": ["app"],
        "unit_paths": "tests/unit",
        "lint_paths": ".",
        "artifacts_root": "<PACK>/tmp/demo",
        "gates": gates or {},
    }
    config = {
        "selector_env": "PACK_PROJECT",
        "default_project": "demo",
        "projects": {"demo": entry},
    }
    cfg_path = pack / "config" / "pack.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    return pack


@pytest.fixture(name="repo")
def repo_fixture(tmp_path: Path) -> Path:
    return _make_repo(tmp_path / "proj")


# ---------------------------------------------------------------------------
# A. the builder's identity invariants
# ---------------------------------------------------------------------------


def test_with_a_worktree_both_variables_name_the_worktree(tmp_path):
    worktree = tmp_path / ".wt-T01"
    worktree.mkdir()

    env = runtimeenv.runtime_env(
        tmp_path / "pack",
        "demo",
        {"project_root": "proj"},
        worktree=worktree,
    )

    assert env == {
        "PACK_PROJECT": "demo",
        "SWARM_WORKTREE": str(worktree),
        "SWARM_WORKDIR": str(worktree),
    }


def test_without_a_worktree_workdir_is_the_resolved_project_root(tmp_path):
    env = runtimeenv.runtime_env(
        tmp_path / "pack", "demo", {"project_root": "proj"}
    )

    # No SWARM_WORKTREE at all: "no worktree" must be distinguishable from
    # "a worktree that happens to sit at the checkout".
    assert env == {
        "PACK_PROJECT": "demo",
        "SWARM_WORKDIR": str((tmp_path / "pack" / "proj").resolve()),
    }


@pytest.mark.parametrize("absolute", [False, True])
def test_project_root_resolves_exactly_as_the_workbench_always_did(
    tmp_path, absolute
):
    pack = tmp_path / "pack"
    pack.mkdir()
    root = tmp_path / "elsewhere" if absolute else "proj"

    resolved = runtimeenv.resolve_project_root(pack, {"project_root": str(root)})

    expected = Path(str(root)) if absolute else pack / str(root)
    assert resolved == expected.resolve()


def test_an_entry_without_a_project_root_falls_back_to_the_pack(tmp_path):
    assert runtimeenv.resolve_project_root(tmp_path, {}) == tmp_path.resolve()


def test_no_project_name_means_no_selector_variable(tmp_path):
    env = runtimeenv.runtime_env(tmp_path, "", {"project_root": "proj"})

    assert "PACK_PROJECT" not in env
    assert env["SWARM_WORKDIR"] == str((tmp_path / "proj").resolve())


# ---------------------------------------------------------------------------
# B. `wb env --json` output is unchanged, key for key
# ---------------------------------------------------------------------------


def test_wb_env_json_keeps_every_preexisting_key_and_value(
    tmp_path, repo, workbench, monkeypatch, capsys
):
    pack = _make_pack(tmp_path, repo)
    monkeypatch.setattr(workbench, "PACK", pack)
    assert workbench.main(["create", "T01", "--project", "demo", "--worktree"]) == 0
    capsys.readouterr()

    assert workbench.main(["env", "T01", "--json"]) == 0
    env = json.loads(capsys.readouterr().out)

    wdir = pack / "tmp" / "wb" / "T01"
    worktree = workbench.wt_dir(pack, "T01")
    gates = (wdir / "gates").resolve()
    # The exact pre-refactor payload: same keys, same order, same values.
    assert env == {
        "SWARM_WB": "T01",
        "SWARM_ARTIFACTS_DIR": str(gates),
        "SWARM_GATES_DIR": str(gates),
        "SWARM_REPORTS_DIR": str((wdir / "reports").resolve()),
        "SWARM_LOGS_DIR": str((wdir / "logs").resolve()),
        "SWARM_SCRATCH_DIR": str((wdir / "scratch").resolve()),
        "PACK_PROJECT": "demo",
        "SWARM_WORKTREE": str(worktree),
        "SWARM_WORKDIR": str(worktree),
        "UV_CACHE_DIR": str((pack / "tmp" / ".cache" / "uv").resolve()),
        "CCACHE_DIR": str((pack / "tmp" / ".cache" / "ccache").resolve()),
        "RUFF_CACHE_DIR": str((pack / "tmp" / ".cache" / "ruff" / "T01").resolve()),
        "PYTEST_ADDOPTS": (
            f"-o cache_dir={(pack / 'tmp' / '.cache' / 'pytest' / 'T01').resolve()}"
        ),
        "SWARM_WORKERS": "3",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def test_wb_env_json_without_a_worktree_has_no_worktree_key(
    tmp_path, repo, workbench, monkeypatch, capsys
):
    pack = _make_pack(tmp_path, repo)
    monkeypatch.setattr(workbench, "PACK", pack)
    assert workbench.main(["create", "P02", "--project", "demo"]) == 0
    capsys.readouterr()

    assert workbench.main(["env", "P02", "--json"]) == 0
    env = json.loads(capsys.readouterr().out)

    assert "SWARM_WORKTREE" not in env
    assert env["SWARM_WORKDIR"] == str(repo.resolve())
    assert env["PACK_PROJECT"] == "demo"


def test_a_gate_builds_exactly_the_identity_the_workbench_exports(
    tmp_path, repo, workbench, gate, monkeypatch
):
    pack = _make_pack(tmp_path, repo)
    monkeypatch.setattr(workbench, "PACK", pack)
    assert workbench.main(["create", "T01", "--project", "demo", "--worktree"]) == 0

    env_wb, _ = workbench.resolve_env_map(pack, workbench.load_meta(pack, "T01"))
    monkeypatch.setenv("SWARM_WB", "T01")
    env_gate = gate._environment(
        "demo",
        {"project_root": str(repo), "source_roots": ["app"]},
        workbench.wt_dir(pack, "T01"),
        pack=pack,
        artifacts=pack / "tmp" / "demo",
    )

    for key in runtimeenv.OWNED_KEYS:
        assert env_gate[key] == env_wb[key], key


# ---------------------------------------------------------------------------
# C. a gate subprocess carries the worktree identity
# ---------------------------------------------------------------------------

GATE_PROBE = (
    "import json, os\n"
    "keys = ('PACK_PROJECT', 'SWARM_WORKDIR', 'SWARM_WORKTREE')\n"
    "row = {key: os.environ.get(key) for key in keys}\n"
    "row['cwd'] = os.getcwd()\n"
    "print(json.dumps(row))\n"
)


def _probe_gate(gate, pack, monkeypatch, capsys, wb_id: str) -> tuple[int, dict]:
    monkeypatch.setattr(gate, "PACK", pack)
    monkeypatch.setenv("SWARM_WB", wb_id)
    monkeypatch.setenv("SWARM_CONFIG", str(pack / "config" / "pack.json"))
    code = gate.main(["unit"])
    out = capsys.readouterr().out.strip()
    return code, json.loads(out.splitlines()[-1])


def test_a_gate_subprocess_runs_in_the_worktree_with_its_identity(
    tmp_path, repo, workbench, gate, monkeypatch, capsys
):
    pack = _make_pack(
        tmp_path, repo, gates={"unit": [sys.executable, "-c", GATE_PROBE]}
    )
    monkeypatch.setattr(workbench, "PACK", pack)
    assert workbench.main(["create", "T01", "--project", "demo", "--worktree"]) == 0
    worktree = str(workbench.wt_dir(pack, "T01"))

    code, row = _probe_gate(gate, pack, monkeypatch, capsys, "T01")

    assert code == 0
    assert row["PACK_PROJECT"] == "demo"
    assert row["SWARM_WORKTREE"] == worktree
    assert row["SWARM_WORKDIR"] == worktree
    assert row["cwd"] == worktree


def test_a_gate_without_a_worktree_runs_in_the_checkout(
    tmp_path, repo, workbench, gate, monkeypatch, capsys
):
    pack = _make_pack(
        tmp_path, repo, gates={"unit": [sys.executable, "-c", GATE_PROBE]}
    )
    monkeypatch.setattr(workbench, "PACK", pack)
    assert workbench.main(["create", "P02", "--project", "demo"]) == 0

    code, row = _probe_gate(gate, pack, monkeypatch, capsys, "P02")

    assert code == 0
    assert row["SWARM_WORKTREE"] is None
    assert row["SWARM_WORKDIR"] == str(repo.resolve())
    assert row["cwd"] == str(repo.resolve())


# ---------------------------------------------------------------------------
# D. the coverage guard fails closed
# ---------------------------------------------------------------------------

FAKE_COVERAGE = '''"""Stand-in coverage step: records what the guard must notice."""
import os
import sqlite3
import sys
from pathlib import Path

artifacts = Path(os.environ["SWARM_ARTIFACTS_DIR"])
artifacts.mkdir(parents=True, exist_ok=True)
data = artifacts / ".coverage"
mode = sys.argv[1]


def record(executed: bool) -> None:
    if data.exists():
        data.unlink()
    connection = sqlite3.connect(data)
    connection.execute("create table coverage_schema (version integer)")
    connection.execute("create table file (id integer primary key, path text)")
    connection.execute(
        "create table line_bits (file_id integer, context_id integer, "
        "numbits blob)"
    )
    connection.execute("insert into coverage_schema values (7)")
    connection.execute("insert into file (path) values ('app/calc.py')")
    blob = bytes([1, 1, 1, 0]) if executed else bytes([0, 0, 0, 0])
    connection.execute("insert into line_bits values (1, 1, ?)", (blob,))
    connection.commit()
    connection.close()


if mode == "warning":
    print("No data was collected.", file=sys.stderr)
elif mode == "zero":
    record(False)
else:
    record(True)
'''


FAKE_LCOV = '''"""Stand-in lcov step: exports a report with the requested hit count."""
import os
import sys
from pathlib import Path

artifacts = Path(os.environ["SWARM_ARTIFACTS_DIR"])
report = artifacts / "target" / "coverage" / "python" / "lcov.info"
report.parent.mkdir(parents=True, exist_ok=True)
hits = sys.argv[1]
report.write_text(
    f"SF:app/calc.py\\nDA:1,{hits}\\nDA:2,{hits}\\nend_of_record\\n",
    encoding="utf-8",
)
'''


@pytest.fixture(name="coverage_pack")
def coverage_pack_fixture(tmp_path, repo):
    """A pack whose ``coverage`` gate is the fake above, plus its artefacts dir."""
    script = tmp_path / "fake_coverage.py"
    script.write_text(FAKE_COVERAGE, encoding="utf-8")
    pack = _make_pack(
        tmp_path, repo, gates={"coverage": [sys.executable, str(script), "warning"]}
    )
    return pack, script, (pack / "tmp" / "demo")


@pytest.fixture(name="lcov_pack")
def lcov_pack_fixture(tmp_path, repo):
    """A pack whose ``lcov`` gate is the fake above, plus its artefacts dir."""
    script = tmp_path / "fake_lcov.py"
    script.write_text(FAKE_LCOV, encoding="utf-8")
    pack = _make_pack(
        tmp_path, repo, gates={"lcov": [sys.executable, str(script), "0"]}
    )
    return pack, script, (pack / "tmp" / "demo")


def _run_lcov(gate, pack, monkeypatch, capsys, script, hits, *argv):
    config_path = pack / "config" / "pack.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["projects"]["demo"]["gates"]["lcov"] = [sys.executable, str(script), hits]
    config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    monkeypatch.setattr(gate, "PACK", pack)
    monkeypatch.setenv("SWARM_CONFIG", str(config_path))
    code = gate.main(list(argv) or ["lcov"])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _run_coverage(gate, pack, monkeypatch, capsys, script, mode, *argv):
    config_path = pack / "config" / "pack.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["projects"]["demo"]["gates"]["coverage"] = [
        sys.executable,
        str(script),
        mode,
    ]
    config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    monkeypatch.setattr(gate, "PACK", pack)
    monkeypatch.setenv("SWARM_CONFIG", str(config_path))
    code = gate.main(list(argv) or ["coverage"])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_a_warning_only_coverage_run_fails_closed(
    coverage_pack, gate, monkeypatch, capsys
):
    pack, script, _artifacts = coverage_pack

    code, _out, err = _run_coverage(
        gate, pack, monkeypatch, capsys, script, "warning", "coverage", "--receipt"
    )

    assert code == gate.EXIT_COVERAGE_EMPTY == 2
    assert "ERROR [gate=coverage]" in err
    assert "CAUSE: coverage recorded no executed lines" in err
    assert "No data was collected" in err
    assert "NEXT:" in err


def test_a_zero_line_data_file_alone_fails_closed(
    coverage_pack, gate, monkeypatch, capsys
):
    pack, script, _artifacts = coverage_pack

    code, _out, err = _run_coverage(
        gate, pack, monkeypatch, capsys, script, "zero", "coverage", "--receipt"
    )

    assert code == gate.EXIT_COVERAGE_EMPTY
    assert "records no executed line" in err
    receipt = json.loads(
        (pack / "tmp" / "demo" / "receipts" / "coverage.json").read_text(
            encoding="utf-8"
        )
    )
    # The receipt must not claim the pass the subprocess's exit code claimed.
    assert receipt["exit_code"] == gate.EXIT_COVERAGE_EMPTY


def test_a_stale_all_zero_lcov_report_does_not_fail_the_coverage_step(
    coverage_pack, gate, monkeypatch, capsys
):
    """A report from an earlier run judges nothing: only this run's data counts.

    `lcov` runs *after* `coverage`, so at coverage time any report on disk is
    the previous run's.  Reading it there failed a healthy run whose data file
    was fully populated — the trap the split removes.
    """
    pack, script, artifacts = coverage_pack
    lcov = artifacts / "target" / "coverage" / "python" / "lcov.info"
    lcov.parent.mkdir(parents=True, exist_ok=True)
    lcov.write_text(
        "SF:app/calc.py\nDA:1,0\nDA:2,0\nend_of_record\n", encoding="utf-8"
    )

    code, _out, err = _run_coverage(
        gate, pack, monkeypatch, capsys, script, "populated"
    )

    assert code == 0, err


def test_an_all_zero_lcov_report_fails_the_lcov_step(
    lcov_pack, gate, monkeypatch, capsys
):
    pack, script, _artifacts = lcov_pack

    code, _out, err = _run_lcov(
        gate, pack, monkeypatch, capsys, script, "0", "lcov", "--receipt"
    )

    assert code == gate.EXIT_COVERAGE_EMPTY
    assert "CAUSE: lcov report recorded no executed lines" in err
    assert "every DA record" in err
    assert "before exporting LCOV" in err
    receipt = json.loads(
        (pack / "tmp" / "demo" / "receipts" / "lcov.json").read_text(encoding="utf-8")
    )
    # The receipt must not claim the pass the subprocess's exit code claimed.
    assert receipt["exit_code"] == gate.EXIT_COVERAGE_EMPTY


def test_a_populated_lcov_report_passes_the_lcov_step(
    lcov_pack, gate, monkeypatch, capsys
):
    pack, script, _artifacts = lcov_pack

    code, _out, err = _run_lcov(gate, pack, monkeypatch, capsys, script, "3")

    assert code == 0, err


def test_the_full_composite_applies_the_guard_to_the_lcov_step(
    tmp_path, repo, gate, monkeypatch, capsys
):
    """`full` runs `coverage` then `lcov`; the populated data must not save it."""
    coverage_script = tmp_path / "fake_coverage.py"
    coverage_script.write_text(FAKE_COVERAGE, encoding="utf-8")
    lcov_script = tmp_path / "fake_lcov.py"
    lcov_script.write_text(FAKE_LCOV, encoding="utf-8")
    pack = _make_pack(
        tmp_path,
        repo,
        gates={
            "lint": [sys.executable, "-c", "pass"],
            "format_check": [sys.executable, "-c", "pass"],
            "coverage": [sys.executable, str(coverage_script), "populated"],
            "lcov": [sys.executable, str(lcov_script), "0"],
        },
    )
    config_path = pack / "config" / "pack.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["projects"]["demo"]["capabilities"] = {
        "crap": False,
        "duplication": False,
        "gherkin": False,
    }
    config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    monkeypatch.setattr(gate, "PACK", pack)
    monkeypatch.setenv("SWARM_CONFIG", str(config_path))

    code = gate.main(["full", "--receipt"])

    err = capsys.readouterr().err
    assert code == gate.EXIT_COVERAGE_EMPTY
    assert "CAUSE: lcov report recorded no executed lines" in err
    full = json.loads(
        (pack / "tmp" / "demo" / "receipts" / "full.json").read_text(
            encoding="utf-8"
        )
    )
    assert [step["gate"] for step in full["steps"]] == [
        "lint",
        "format_check",
        "coverage",
        "lcov",
    ]
    assert full["steps"][2]["exit_code"] == 0
    assert full["steps"][3]["exit_code"] == gate.EXIT_COVERAGE_EMPTY
    assert full["exit_code"] == gate.EXIT_COVERAGE_EMPTY


def test_a_populated_run_passes_the_guard(coverage_pack, gate, monkeypatch, capsys):
    pack, script, artifacts = coverage_pack
    lcov = artifacts / "target" / "coverage" / "python" / "lcov.info"
    lcov.parent.mkdir(parents=True, exist_ok=True)
    lcov.write_text("SF:app/calc.py\nDA:1,3\nDA:2,1\nend_of_record\n", encoding="utf-8")

    code, _out, err = _run_coverage(
        gate, pack, monkeypatch, capsys, script, "populated"
    )

    assert code == 0, err


def test_the_full_composite_applies_the_same_guard(
    coverage_pack, gate, monkeypatch, capsys
):
    pack, script, _artifacts = coverage_pack
    config_path = pack / "config" / "pack.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    entry = config["projects"]["demo"]
    # Cheap stand-ins for the steps before coverage; the metrics tiers are
    # disabled so only the guard itself can decide the outcome.
    entry["gates"] = {
        "lint": [sys.executable, "-c", "pass"],
        "format_check": [sys.executable, "-c", "pass"],
        "coverage": [sys.executable, str(script), "warning"],
    }
    entry["capabilities"] = {
        "crap": False,
        "duplication": False,
        "gherkin": False,
    }
    config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    monkeypatch.setattr(gate, "PACK", pack)
    monkeypatch.setenv("SWARM_CONFIG", str(config_path))

    code = gate.main(["full", "--receipt"])

    err = capsys.readouterr().err
    assert code == gate.EXIT_COVERAGE_EMPTY
    assert "CAUSE: coverage recorded no executed lines" in err
    full = json.loads(
        (pack / "tmp" / "demo" / "receipts" / "full.json").read_text(
            encoding="utf-8"
        )
    )
    assert full["exit_code"] == gate.EXIT_COVERAGE_EMPTY
    assert [step["gate"] for step in full["steps"]][:3] == [
        "lint",
        "format_check",
        "coverage",
    ]
    assert full["steps"][2]["exit_code"] == gate.EXIT_COVERAGE_EMPTY


# ---------------------------------------------------------------------------
# D'. the artefact readers
# ---------------------------------------------------------------------------


def _coverage_db(path: Path, *, bits: bytes) -> Path:
    connection = sqlite3.connect(path)
    connection.execute("create table coverage_schema (version integer)")
    connection.execute("create table file (id integer primary key, path text)")
    connection.execute(
        "create table line_bits (file_id integer, context_id integer, "
        "numbits blob)"
    )
    connection.execute("insert into coverage_schema values (7)")
    connection.execute("insert into file (path) values ('app/calc.py')")
    if bits:
        connection.execute("insert into line_bits values (1, 1, ?)", (bits,))
    connection.commit()
    connection.close()
    return path


def test_the_data_file_reader_counts_executed_line_bytes(tmp_path, gate):
    populated = _coverage_db(tmp_path / "populated", bits=bytes([1, 0, 1, 1]))
    empty = _coverage_db(tmp_path / "empty", bits=bytes([0, 0, 0, 0]))
    no_rows = _coverage_db(tmp_path / "none", bits=b"")

    assert gate.coverage_executed_lines(populated) == 3
    assert gate.coverage_executed_lines(empty) == 0
    assert gate.coverage_executed_lines(no_rows) == 0


def test_the_data_file_reader_counts_branch_arcs(tmp_path, gate):
    """A ``--branch`` run keeps no ``line_bits`` rows; its lines live in ``arc``."""
    path = tmp_path / "branch"
    connection = sqlite3.connect(path)
    connection.execute("create table coverage_schema (version integer)")
    connection.execute("create table file (id integer primary key, path text)")
    connection.execute(
        "create table line_bits (file_id integer, context_id integer, "
        "numbits blob)"
    )
    connection.execute(
        "create table arc (file_id integer, context_id integer, "
        "fromno integer, tono integer)"
    )
    connection.execute("insert into file (path) values ('app/calc.py')")
    connection.execute("insert into arc values (1, 1, -1, 1)")
    connection.execute("insert into arc values (1, 1, 1, 3)")
    connection.execute("insert into arc values (1, 1, 3, -1)")
    connection.commit()
    connection.close()

    assert gate.coverage_executed_lines(path) == 2


def test_an_unrecognised_schema_degrades_to_signal_unavailable(tmp_path, gate):
    unknown = tmp_path / "unknown"
    connection = sqlite3.connect(unknown)
    connection.execute("create table mystery (value integer)")
    connection.execute("insert into mystery values (1)")
    connection.commit()
    connection.close()
    plain = tmp_path / "not-sqlite"
    plain.write_text("hello\n", encoding="utf-8")

    assert gate.coverage_executed_lines(tmp_path / "missing") is None
    assert gate.coverage_executed_lines(unknown) is None
    assert gate.coverage_executed_lines(plain) is None


def test_the_lcov_reader_distinguishes_no_records_from_zero_hits(tmp_path, gate):
    zero = tmp_path / "zero.info"
    zero.write_text("SF:a.py\nDA:1,0\nDA:2,0\nend_of_record\n", encoding="utf-8")
    hits = tmp_path / "hits.info"
    hits.write_text("SF:a.py\nDA:1,0\nDA:2,4\nend_of_record\n", encoding="utf-8")
    empty = tmp_path / "empty.info"
    empty.write_text("SF:a.py\nend_of_record\n", encoding="utf-8")

    assert gate.lcov_hit_lines(zero) == 0
    assert gate.lcov_hit_lines(hits) == 1
    assert gate.lcov_hit_lines(empty) is None
    assert gate.lcov_hit_lines(tmp_path / "missing.info") is None


@pytest.mark.skipif(
    not (PACK / "tmp" / "deepstream" / ".coverage").is_file(),
    reason="no populated coverage run on this machine",
)
def test_a_genuine_populated_run_is_not_mistaken_for_an_empty_one(gate):
    """The parser must read a real branch-coverage artefact, not just fixtures."""
    data = PACK / "tmp" / "deepstream" / ".coverage"
    lcov = PACK / "tmp" / "deepstream" / "target" / "coverage" / "python" / "lcov.info"

    assert gate.coverage_executed_lines(data) > 0
    if lcov.is_file():
        assert gate.lcov_hit_lines(lcov) > 0
