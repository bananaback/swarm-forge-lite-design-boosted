"""Contract tests for pure-Python AST CRAP analyzer (tools/metrics/crap.py)."""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[2]
for _p in (PACK, PACK / "tools" / "refactorer", PACK / "tools" / "umlview"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

crapper_cli = importlib.import_module("crapper.cli")
edn_loads = importlib.import_module("tools.umlview.edn").loads
crap = importlib.import_module("tools.metrics.crap")


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


def test_crap_formula_and_clamping():
    assert crap.crap_score(5, None) is None
    assert crap.crap_score(5, 100.0) == 5.0
    assert crap.crap_score(5, 150.0) == 5.0
    assert crap.crap_score(5, 0.0) == 30.0
    assert crap.crap_score(5, -20.0) == 30.0
    # 4^2 * (1 - 0.5)^3 + 4 = 16 * 0.125 + 4 = 6.0
    assert crap.crap_score(4, 50.0) == 6.0


def test_cyclomatic_complexity_constructs(tmp_path):
    src = tmp_path / "app"
    src.mkdir()
    mod = src / "complex_mod.py"
    mod.write_text(
        """\
async def kitchen_sink(items, flag, val):
    if flag and val > 0 or val < -10:          # +1 If, +2 BoolOp
        pass
    elif val == 0:                             # +1 If
        pass
    for x in items:                            # +1 For
        while x > 0:                           # +1 While
            x -= 1
    async for y in items:                      # +1 AsyncFor
        pass
    try:
        z = [a for a in items if a > 0 if a < 5]  # +1 comp, +2 ifs
    except ValueError:                         # +1 ExceptHandler
        z = []
    except KeyError:                           # +1 ExceptHandler
        z = [1 if flag else 2]                 # +1 IfExp
    match val:
        case 1 | 2 | 3 if flag:                # +1 MatchCase, +1 guard, +2 MatchOr
            return 10
        case _:                                # +1 MatchCase
            return 0
""",
        encoding="utf-8",
    )
    specs = crap.extract_functions(
        mod.read_text(encoding="utf-8"), mod, [src], tmp_path
    )
    assert len(specs) == 1
    # 1 base + 1 + 2 + 1 + 1 + 1 + 1 + 3 + 1 + 1 + 1 + 4 + 1 = 19
    assert specs[0].cc == 19


def test_nested_class_excluded_from_outer_cc_and_coverage(tmp_path):
    src = tmp_path / "app"
    src.mkdir()
    mod = src / "nested.py"
    mod.write_text(
        """\
def outer(flag):
    class Inner:
        def method(self, x):
            if x > 0:
                return x
            return -x
    if flag:
        return Inner().method(1)
    return 0
""",
        encoding="utf-8",
    )
    lcov_text = (
        f"SF:{mod}\n"
        "DA:1,1\n"  # def outer (excluded from body)
        "DA:2,1\n"  # class Inner:
        "DA:3,0\n"  # method (inside nested class, excluded)
        "DA:4,0\n"  # if x > 0 (inside nested class, excluded)
        "DA:5,0\n"  # return x
        "DA:6,0\n"  # return -x
        "DA:7,1\n"  # if flag:
        "DA:8,1\n"  # return Inner().method(1)
        "DA:9,1\n"  # return 0
        "end_of_record\n"
    )
    lcov = crap.parse_lcov(lcov_text)
    entries = crap.analyze_files([mod], [src], tmp_path, lcov)
    by_name = {e.name: e for e in entries}
    assert (
        by_name["outer"].cc == 2
    )  # only outer `if flag`, not Inner.method's `if x > 0`
    assert by_name["outer"].coverage == 100.0
    assert by_name["method"].cc == 2
    assert by_name["method"].coverage == 0.0


def test_def_line_coverage_inflation_and_docstring_excluded(tmp_path):
    src = tmp_path / "app"
    src.mkdir()
    mod = src / "uncalled.py"
    mod.write_text(
        """\
def never_called(
    alpha: int,
    beta: int,
) -> int:
    \"\"\"Docstring spanning
    multiple lines.
    \"\"\"
    total = alpha + beta
    return total
""",
        encoding="utf-8",
    )
    # coverage.py marks def lines as hit at import time!
    lcov = crap.parse_lcov(
        f"SF:{mod}\n"
        "DA:1,1\n"
        "DA:2,1\n"
        "DA:3,1\n"
        "DA:4,1\n"
        "DA:5,1\n"
        "DA:8,0\n"
        "DA:9,0\n"
        "end_of_record\n"
    )
    entries = crap.analyze_files([mod], [src], tmp_path, lcov)
    assert len(entries) == 1
    assert entries[0].coverage == 0.0
    assert entries[0].line == 1
    assert entries[0].end_line == 9


def test_skips_abstract_protocol_overload_and_stubs(tmp_path):
    src = tmp_path / "app"
    src.mkdir()
    mod = src / "stubs.py"
    mod.write_text(
        """\
from abc import ABC, abstractmethod
from typing import Protocol, overload

class Port(Protocol):
    def send(self, msg: str) -> None: ...
    def recv(self) -> str:
        \"\"\"Doc only.\"\"\"

class Base(ABC):
    @abstractmethod
    def run(self) -> int:
        pass

    @abstractmethod
    def stop(self) -> None:
        raise NotImplementedError("override me")

@overload
def parse(x: int) -> int: ...

@overload
def parse(x: str) -> str: ...

def parse(x):
    return x

def unimplemented(a):
    \"\"\"Stub.\"\"\"
    raise NotImplementedError
""",
        encoding="utf-8",
    )
    specs = crap.extract_functions(
        mod.read_text(encoding="utf-8"), mod, [src], tmp_path
    )
    assert [s.name for s in specs] == ["parse"]


def test_lcov_sums_duplicate_sf_and_combines_line_and_branch(tmp_path):
    src = tmp_path / "app"
    src.mkdir()
    mod = src / "branched.py"
    mod.write_text(
        """\
def check(a, b):
    if a:
        x = 1
    else:
        x = 2
    y = b + 1
    z = y + 2
    return z
""",
        encoding="utf-8",
    )
    # Two SF blocks for same file:
    # Block 1 covers lines 2,3 and branch (2,0,0), misses lines 5,6,7,8 and branch (2,0,1)
    # Block 2 covers lines 2,5 and branch (2,0,1), still misses lines 6,7,8!
    lcov = crap.parse_lcov(
        f"SF:{mod}\n"
        "DA:1,1\n"
        "DA:2,1\nDA:3,1\nDA:5,0\nDA:6,0\nDA:7,0\nDA:8,0\n"
        "BRDA:2,0,0,1\nBRDA:2,0,1,-\n"
        "end_of_record\n"
        f"SF:{mod}\n"
        "DA:2,1\nDA:3,0\nDA:5,1\nDA:6,0\nDA:7,0\nDA:8,0\n"
        "BRDA:2,0,0,-\nBRDA:2,0,1,1\n"
        "end_of_record\n"
    )
    entries = crap.analyze_files([mod], [src], tmp_path, lcov)
    assert len(entries) == 1
    # Body lines 2,3,5 covered (3/6) + branches (2/2) => 5/8 = 62.5%
    assert entries[0].coverage == 62.5


def test_namespace_and_crap_edn_schema(tmp_path):
    source_root = tmp_path / "app"
    target = source_root / "pipeline" / "integration" / "shell"
    target.mkdir(parents=True)
    mod = target / "pipeline_runtime.py"
    mod.write_text(
        """\
class PipelineRuntime:
    def _retire(self, x):
        if x:
            return x + 1
        return 0
""",
        encoding="utf-8",
    )
    artifacts = tmp_path / "artifacts"
    lcov_path = artifacts / "target" / "coverage" / "python" / "lcov.info"
    lcov_path.parent.mkdir(parents=True, exist_ok=True)
    lcov_path.write_text(
        f"SF:{mod.resolve()}\nDA:3,0\nDA:4,0\nDA:5,0\nend_of_record\n",
        encoding="utf-8",
    )
    code = crapper_cli.run(
        [
            "--root",
            str(artifacts),
            "--source-root",
            str(source_root),
            "--use-existing-coverage",
            "--threshold",
            "10",
        ]
    )
    assert code == 0  # CC=2, cov=0% -> CRAP=6.0 <= 10
    edn_path = artifacts / ".metrics" / "crap.edn"
    assert edn_path.is_file()
    doc = edn_loads(edn_path.read_text(encoding="utf-8"))
    assert doc["threshold"] == 10.0
    assert doc["worst"] == 6.0
    assert len(doc["entries"]) == 1
    entry = doc["entries"][0]
    assert entry["name"] == "_retire"
    assert (
        entry["namespace"]
        == "app.pipeline.integration.shell.pipeline_runtime.PipelineRuntime"
    )
    assert entry["file"] == "pipeline/integration/shell/pipeline_runtime.py"
    assert entry["line"] == 2
    assert entry["end-line"] == 5
    assert entry["cc"] == 2
    assert entry["complexity"] == 2
    assert entry["coverage"] == 0.0
    assert entry["crap"] == 6.0


def test_changed_anchors_git_at_source_root_not_artifacts(tmp_path):
    repo = tmp_path / "repo"
    app = repo / "app"
    app.mkdir(parents=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Tester")

    clean = app / "clean.py"
    clean.write_text("def ok():\n    return 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    dirty = app / "dirty.py"
    dirty.write_text(
        "def risky(a, b, c, d):\n"
        "    if a and b and c and d:\n"
        "        return 1\n"
        "    return 0\n",
        encoding="utf-8",
    )

    artifacts = tmp_path / "separate_artifacts_not_git"
    lcov_path = artifacts / "lcov.info"
    lcov_path.parent.mkdir(parents=True, exist_ok=True)
    lcov_path.write_text(
        f"SF:{dirty.resolve()}\nDA:2,0\nDA:3,0\nDA:4,0\nend_of_record\n",
        encoding="utf-8",
    )
    code = crap.run(
        [
            "--root",
            str(artifacts),
            "--source-root",
            str(app),
            "--changed",
            "--use-existing-coverage",
            "--threshold",
            "10",
        ]
    )
    # CC=4, cov=0% -> CRAP=20 > 10 => exit 2, and only dirty.py analyzed
    assert code == 2
    doc = edn_loads((artifacts / ".metrics" / "crap.edn").read_text(encoding="utf-8"))
    assert [e["name"] for e in doc["entries"]] == ["risky"]


def test_baseline_ratchet_and_strict_changed(tmp_path):
    repo = tmp_path / "repo"
    app = repo / "app"
    app.mkdir(parents=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Tester")

    mod = app / "mod.py"
    mod.write_text(
        "def legacy(a, b, c):\n    if a and b and c:\n        return 1\n    return 0\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    artifacts = tmp_path / "artifacts"
    lcov_path = artifacts / "lcov.info"
    lcov_path.parent.mkdir(parents=True, exist_ok=True)
    lcov_path.write_text(
        f"SF:{mod.resolve()}\nDA:2,0\nDA:3,0\nDA:4,0\nend_of_record\n",
        encoding="utf-8",
    )
    baseline_file = tmp_path / "crap-baseline.json"

    assert (
        crap.run(
            [
                "--root",
                str(artifacts),
                "--source-root",
                str(app),
                "--use-existing-coverage",
                "--threshold",
                "10",
                "--write-baseline",
                str(baseline_file),
            ]
        )
        == 0
    )
    saved = json.loads(baseline_file.read_text(encoding="utf-8"))
    assert "app.mod:legacy" in saved

    # Unchanged breach in baseline passes
    assert (
        crap.run(
            [
                "--root",
                str(artifacts),
                "--source-root",
                str(app),
                "--use-existing-coverage",
                "--threshold",
                "10",
                "--baseline",
                str(baseline_file),
            ]
        )
        == 0
    )

    # Touching mod.py with --strict-changed fails even if legacy didn't get worse
    mod.write_text(
        "def legacy(a, b, c):\n    if a and b and c:\n        return 2\n    return 0\n",
        encoding="utf-8",
    )
    assert (
        crap.run(
            [
                "--root",
                str(artifacts),
                "--source-root",
                str(app),
                "--use-existing-coverage",
                "--threshold",
                "10",
                "--baseline",
                str(baseline_file),
                "--strict-changed",
            ]
        )
        == 2
    )

    # Without --strict-changed, adding another decision increases CC -> regression -> exit 2
    mod.write_text(
        "def legacy(a, b, c, d):\n"
        "    if a and b and c and d:\n"
        "        return 2\n"
        "    return 0\n",
        encoding="utf-8",
    )
    assert (
        crap.run(
            [
                "--root",
                str(artifacts),
                "--source-root",
                str(app),
                "--use-existing-coverage",
                "--threshold",
                "10",
                "--baseline",
                str(baseline_file),
            ]
        )
        == 2
    )


def test_baseline_edn_roundtrip_and_errors(tmp_path):
    baseline = importlib.import_module("tools.metrics.baseline")
    assert baseline.edn_float(None) == "nil"
    assert baseline.edn_float(3.0) == "3.0"
    assert baseline.edn_string('a\\b"c\nd\te') == '"a\\\\b\\"c\\nd\\te"'

    parsed = baseline.loads_edn(
        '{:ok true :no false :empty nil :nums [1 2.5 (3 4)] :txt "hi\\nthere" :sym foo}'
    )
    assert parsed == {
        "ok": True,
        "no": False,
        "empty": None,
        "nums": [1, 2.5, [3, 4]],
        "txt": "hi\nthere",
        "sym": "foo",
    }

    import pytest

    for bad_edn in ("", "{:a", "{:a 1", "[1 2", "}"):
        with pytest.raises(ValueError):
            baseline.loads_edn(bad_edn)

    edn_path = tmp_path / "bl.edn"
    data = {
        "mod:fn": {
            "cc": 4,
            "crap": 20.0,
            "cov": 0.0,
            "flag": True,
            "note": None,
            "extra": [1],
        }
    }
    baseline.write_baseline(edn_path, data)
    loaded = baseline.load_baseline(edn_path)
    assert loaded["mod:fn"]["cc"] == 4
    assert loaded["mod:fn"]["crap"] == 20.0
    assert loaded["mod:fn"]["flag"] is True
    assert loaded["mod:fn"]["note"] is None

    wrapped_json = tmp_path / "wrapped.json"
    wrapped_json.write_text(
        json.dumps({"entries": {"mod.fn": {"cc": 3, "crap": 12.0}}}),
        encoding="utf-8",
    )
    assert "mod.fn" in baseline.load_baseline(wrapped_json)

    list_json = tmp_path / "list.json"
    list_json.write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(TypeError):
        baseline.load_baseline(list_json)


def test_lcov_bundle_url_decode_and_disambiguation(tmp_path):
    assert crap.normalize_path("file:./a//b%20c\\d.py") == "a/b c/d.py"
    assert crap._parse_int_or_zero("not-an-int") == 0

    (tmp_path / "lcov.info").write_text(
        "SF:pkg/sub/item.py\nDA:1,1\nend_of_record\n", encoding="utf-8"
    )
    nested_cov = tmp_path / "coverage" / "unit" / "lcov.info"
    nested_cov.parent.mkdir(parents=True)
    nested_cov.write_text(
        "SF:pkg/sub/item.py\nDA:2,1\nend_of_record\n", encoding="utf-8"
    )
    bundle = crap.load_lcov_bundle(tmp_path)
    assert bundle["pkg/sub/item.py"].lines == {1: 1, 2: 1}

    # Forward suffix match + longer source disambiguation
    source_parts = [("a", "item.py"), ("b", "a", "item.py")]
    keys = ["workspace/b/a/item.py", "workspace/x/a/item.py"]
    assert (
        crap.select_lcov_key(keys, "a/item.py", source_parts) == "workspace/x/a/item.py"
    )

    # Reverse suffix match when LCOV omits leading prefix
    assert (
        crap.select_lcov_key(["item.py"], "pkg/sub/item.py", [("other", "thing.py")])
        == "item.py"
    )
    # Ambiguous reverse match returns None if another source also ends with key
    assert (
        crap.select_lcov_key(
            ["item.py"],
            "pkg/sub/item.py",
            [("pkg", "sub", "item.py"), ("other", "item.py")],
        )
        is None
    )

    assert crap.coverage_for_span(None, 1, 5) == 0.0
    lcov = crap.parse_lcov("SF:x.py\nBRDA:1,0,0,1\nend_of_record\n")["x.py"]
    assert crap.coverage_for_span(lcov, 5, 10) == 0.0


def test_metrics_helpers_and_module_namespaces(tmp_path):
    helpers = importlib.import_module("tools.metrics")
    assert helpers.is_test_file(Path("conftest.py"))
    assert helpers.is_test_file(Path("foo_test.py"))
    assert helpers.is_test_file(Path("tests/helper.py"))

    src = tmp_path / "src"
    pkg = src / "pkg"
    pkg.mkdir(parents=True)
    init_file = pkg / "__init__.py"
    init_file.write_text("def boot():\n    return 1\n", encoding="utf-8")
    mod_file = pkg / "mod.py"
    mod_file.write_text(
        "import typing\n"
        "class P(typing.Protocol[int]):\n"
        "    def m(self): ...\n"
        "def f():\n"
        "    @dec\n"
        "    class Inner:\n"
        "        pass\n"
        "    return 1\n",
        encoding="utf-8",
    )
    (pkg / "test_ignore.py").write_text("x = 1\n", encoding="utf-8")
    files = helpers.iter_python_files([tmp_path / "missing", mod_file, src])
    assert files == [init_file.resolve(), mod_file.resolve()]

    assert crap.module_namespace(init_file, src.resolve(), tmp_path) == "pkg"
    assert crap.module_namespace(mod_file, None, tmp_path.resolve()) == "src.pkg.mod"
    assert crap.module_namespace(mod_file, None, tmp_path / "other") == "mod"
    assert helpers.relative_to_sources(mod_file, [], tmp_path / "other")[0].endswith(
        "mod.py"
    )
    assert helpers.resolve_user_path(str(mod_file), tmp_path) == mod_file.resolve()
    assert helpers.resolve_user_path("src/pkg/mod.py", tmp_path) == mod_file.resolve()

    specs = crap.extract_functions(
        mod_file.read_text(encoding="utf-8"), mod_file, [src.resolve()], tmp_path
    )
    assert [s.name for s in specs] == ["f"]


def test_crap_cli_options_errors_and_coverage_command(tmp_path, monkeypatch, capsys):
    import pytest

    assert crap.run(["--help"]) == 0
    assert "Usage:" in capsys.readouterr().out

    for bad in (
        ["--unknown-flag"],
        ["--threshold", "abc"],
        ["--source-root"],
        ["--no-coverage", "--coverage-command", "true"],
    ):
        assert crap.run(bad) == 1
        assert capsys.readouterr().err

    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    assert crap.run(["--root", str(empty_root), "--no-coverage"]) == 0
    assert "No source files to analyze." in capsys.readouterr().out

    # Non-git dir with --changed returns GitError code
    assert crap.run(["--root", str(empty_root), "--changed", "--no-coverage"]) != 0
    assert capsys.readouterr().err

    # Positional file + filter + --coverage-command failure & success + baseline regression
    app = tmp_path / "proj" / "app"
    app.mkdir(parents=True)
    mod = app / "worker.py"
    mod.write_text(
        "def heavy(a, b, c):\n    if a and b and c:\n        return 1\n    return 0\n",
        encoding="utf-8",
    )
    (app / "other.py").write_text("def light():\n    return 1\n", encoding="utf-8")

    # Failing coverage command returns {} -> 0% coverage -> CRAP 12 > 5 -> exit 2
    assert (
        crap.run(
            [
                "--root",
                str(tmp_path / "proj"),
                "--coverage-command",
                "false",
                "--threshold",
                "5",
                str(mod),
                "worker.py",
            ]
        )
        == 2
    )
    assert "Coverage command exited" in capsys.readouterr().err

    # Succeeding coverage command using --no-coverage and positional path
    assert (
        crap.run(
            [
                "--root",
                str(tmp_path / "proj"),
                "--coverage-command",
                "true",
                "--threshold",
                "20",
                "app/other.py",
            ]
        )
        == 0
    )

    # --use-existing-coverage without any LCOV report fails cleanly (exit 1), never phantom 0% (exit 2)
    fresh_root = tmp_path / "fresh_proj"
    assert (
        crap.run(
            [
                "--root",
                str(fresh_root),
                "--source-root",
                str(app),
                "--use-existing-coverage",
                "--threshold",
                "10",
            ]
        )
        == 1
    )
    missing_err = capsys.readouterr().err
    assert "no existing LCOV" in missing_err
    assert "threshold exceeded" not in missing_err
    assert not (fresh_root / ".metrics" / "crap.edn").exists()

    # Write real LCOV report so --use-existing-coverage evaluates baseline regression genuinely
    lcov_path = tmp_path / "proj" / "target" / "coverage" / "python" / "lcov.info"
    lcov_path.parent.mkdir(parents=True, exist_ok=True)
    lcov_path.write_text(
        f"SF:{mod.resolve()}\nDA:2,0\nDA:3,0\nDA:4,0\nend_of_record\n",
        encoding="utf-8",
    )

    # Regression via crap increase in baseline (.edn)
    bl = tmp_path / "proj" / "crap.edn"
    bl.write_text(
        '{"app.worker:heavy" {:cc 3 :crap 2.0 :cov 80.0}}\n', encoding="utf-8"
    )
    assert (
        crap.run(
            [
                "--root",
                str(tmp_path / "proj"),
                "--source-root",
                str(app),
                "--use-existing-coverage",
                "--threshold",
                "5",
                "--baseline",
                str(bl),
            ]
        )
        == 2
    )
    assert "CRAP baseline regression:" in capsys.readouterr().err

    # main() exits via SystemExit
    with pytest.raises(SystemExit) as exc:
        crap.main(["--help"])
    assert exc.value.code == 0

    # --strict-changed outside git triggers GitError in _evaluate_gate
    assert (
        crap.run(
            [
                "--root",
                str(tmp_path / "proj"),
                "--source-root",
                str(app),
                "--no-coverage",
                "--strict-changed",
                "--baseline",
                str(bl),
            ]
        )
        != 0
    )
