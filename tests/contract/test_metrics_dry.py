"""Contract tests for pure-Python AST DRY detector (tools/metrics/dry.py)."""

from __future__ import annotations

import importlib
import subprocess
import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[2]
if str(PACK) not in sys.path:
    sys.path.insert(0, str(PACK))

edn_loads = importlib.import_module("tools.metrics.baseline").loads_edn
dry = importlib.import_module("tools.metrics.dry")


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


def _pair_score(src_a: str, src_b: str, tmp_path: Path) -> float:
    app = tmp_path / "app"
    app.mkdir(exist_ok=True)
    fa = app / "a.py"
    fb = app / "b.py"
    fa.write_text(src_a, encoding="utf-8")
    fb.write_text(src_b, encoding="utf-8")
    entries, warnings = dry.scan_files(
        [fa, fb], [app], tmp_path, min_lines=2, min_nodes=2
    )
    assert not warnings
    assert len(entries) == 2
    return dry.jaccard(entries[0].fingerprints, entries[1].fingerprints)


def test_preserves_python_operators_for_opposite_conditions(tmp_path):
    is_none = """\
def check_a(value):
    if value is None:
        return 0
    return value + 1
"""
    is_not_none = """\
def check_b(item):
    if item is not None:
        return 0
    return item + 1
"""
    score_is = _pair_score(is_none, is_not_none, tmp_path)
    assert score_is < 0.82

    in_seq = """\
def has_a(target, seq):
    if target in seq:
        return seq[target]
    return None
"""
    not_in_seq = """\
def has_b(target, seq):
    if target not in seq:
        return seq[target]
    return None
"""
    score_in = _pair_score(in_seq, not_in_seq, tmp_path)
    assert score_in < 0.82

    floordiv = """\
def calc_a(x, y):
    total = x // y
    total //= 2
    return total
"""
    truediv = """\
def calc_b(x, y):
    total = x / y
    total /= 2
    return total
"""
    assert _pair_score(floordiv, truediv, tmp_path) < 0.82

    matmul = """\
def mat_a(a, b):
    res = a @ b
    res @= a
    return res
"""
    power = """\
def pow_b(a, b):
    res = a ** b
    res **= a
    return res
"""
    assert _pair_score(matmul, power, tmp_path) < 0.82


def test_strips_docstrings_and_normalizes_fstrings_consistently(tmp_path):
    fn_a = '''\
def format_err(code):
    """Short doc."""
    msg = "error: " f"{code}"
    return msg.strip()
'''
    fn_b = '''\
def build_warn(status):
    """A much longer
    multiline docstring that should not alter similarity.
    """
    out = f"{status}: warning"
    return out.strip()
'''
    assert _pair_score(fn_a, fn_b, tmp_path) == 1.0


def test_keeps_callee_names_distinct_while_normalizing_locals(tmp_path):
    fn_a = """\
def collect_a(items):
    out = []
    for item in items:
        out.append(item)
    return out
"""
    fn_b = """\
def collect_b(values):
    acc = []
    for v in values:
        acc.extend(v)
    return acc
"""
    score = _pair_score(fn_a, fn_b, tmp_path)
    assert score < 1.0


def test_skips_stubs_and_emits_names_and_relative_paths(tmp_path, capsys):
    app = tmp_path / "app"
    sub = app / "sub"
    sub.mkdir(parents=True)
    stub_file = sub / "ports.py"
    stub_file.write_text(
        """\
from abc import ABC, abstractmethod
from typing import Protocol

class Proto(Protocol):
    def handle(self, x: int, y: int) -> int:
        if x > y:
            return x
        return y

class Abstract(ABC):
    @abstractmethod
    def run(self, x: int) -> int:
        if x > 0:
            return x
        return 0
""",
        encoding="utf-8",
    )
    body = """\
class Worker:
    def process(self, items):
        total = 0
        for item in items:
            total += item * 2
        return total
"""
    (sub / "one.py").write_text(body, encoding="utf-8")
    (sub / "two.py").write_text(
        body.replace("Worker", "Runner").replace("process", "execute"), encoding="utf-8"
    )

    artifacts = tmp_path / "artifacts"
    code = dry.run(
        [
            "--root",
            str(artifacts),
            "--source-root",
            str(app),
            "--threshold",
            "0.82",
            "--min-lines",
            "4",
            "--min-nodes",
            "10",
        ]
    )
    assert code == 2
    out = capsys.readouterr().out
    assert "DUPLICATE score=1.00" in out
    assert "sub/one.py:2-6 (Worker.process)" in out
    assert "sub/two.py:2-6 (Runner.execute)" in out

    doc = edn_loads((artifacts / ".metrics" / "dry.edn").read_text(encoding="utf-8"))
    assert len(doc["candidates"]) == 1
    cand = doc["candidates"][0]
    assert cand["left"]["file"] == "sub/one.py"
    assert cand["left"]["name"] == "Worker.process"
    assert cand["right"]["file"] == "sub/two.py"
    assert cand["right"]["name"] == "Runner.execute"


def test_changed_compares_changed_files_against_all_scanned_functions(tmp_path):
    repo = tmp_path / "repo"
    app = repo / "app"
    app.mkdir(parents=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Tester")

    base_fn = """\
def untouched_a(items):
    total = 0
    for x in items:
        if x > 0:
            total += x * 2
    return total
"""
    dup_untouched = base_fn.replace("untouched_a", "untouched_b")
    (app / "a.py").write_text(base_fn, encoding="utf-8")
    (app / "b.py").write_text(dup_untouched, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "existing duplicate")

    artifacts = tmp_path / "artifacts"
    # No changed files -> exit 0
    assert (
        dry.run(
            [
                "--root",
                str(artifacts),
                "--source-root",
                str(app),
                "--changed",
                "--min-lines",
                "4",
                "--min-nodes",
                "10",
            ]
        )
        == 0
    )

    # Add a third file copying untouched_a -> --changed catches (c.py, a.py) and (c.py, b.py),
    # while NOT reporting pre-existing (a.py, b.py).
    (app / "c.py").write_text(
        base_fn.replace("untouched_a", "new_copy"), encoding="utf-8"
    )
    code = dry.run(
        [
            "--root",
            str(artifacts),
            "--source-root",
            str(app),
            "--changed",
            "--min-lines",
            "4",
            "--min-nodes",
            "10",
        ]
    )
    assert code == 2
    doc = edn_loads((artifacts / ".metrics" / "dry.edn").read_text(encoding="utf-8"))
    files = {(c["left"]["file"], c["right"]["file"]) for c in doc["candidates"]}
    assert ("a.py", "b.py") not in files
    assert ("a.py", "c.py") in files
    assert ("b.py", "c.py") in files


def test_dry_baseline_ratchet_and_deep_expression(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    # 1,200-deep expression must not raise RecursionError
    deep_expr = " + ".join(["x"] * 1200)
    (app / "deep.py").write_text(
        f"def deep(x):\n    y = {deep_expr}\n    return y\n",
        encoding="utf-8",
    )

    body = """\
def alpha(items):
    total = 0
    for item in items:
        total += item * 2
    return total
"""
    (app / "a.py").write_text(body, encoding="utf-8")
    (app / "b.py").write_text(body.replace("alpha", "beta"), encoding="utf-8")

    artifacts = tmp_path / "artifacts"
    baseline_file = tmp_path / "dry-baseline.json"
    assert (
        dry.run(
            [
                "--root",
                str(artifacts),
                "--source-root",
                str(app),
                "--min-lines",
                "3",
                "--min-nodes",
                "10",
                "--write-baseline",
                str(baseline_file),
            ]
        )
        == 0
    )
    assert (
        dry.run(
            [
                "--root",
                str(artifacts),
                "--source-root",
                str(app),
                "--min-lines",
                "3",
                "--min-nodes",
                "10",
                "--baseline",
                str(baseline_file),
            ]
        )
        == 0
    )

    # New duplicate pair fails baseline
    (app / "c.py").write_text(body.replace("alpha", "gamma"), encoding="utf-8")
    assert (
        dry.run(
            [
                "--root",
                str(artifacts),
                "--source-root",
                str(app),
                "--min-lines",
                "3",
                "--min-nodes",
                "10",
                "--baseline",
                str(baseline_file),
            ]
        )
        == 2
    )


def test_dry_ast_constructs_and_jaccard_empty(tmp_path):
    assert dry.jaccard(frozenset(), frozenset()) == 0.0

    src_a = """\
import math as m

def rich_fn(a, b=1, *, c=2, **kw):
    global STATE
    STATE = -a if (a and b) else +b
    msg = f"{a:.2f}"
    try:
        match kw:
            case {"k": val, **rest}:
                return val
            case [*items]:
                return items
            case _ as other:
                return other
    except ValueError:
        return 0
    except:
        return -1
"""
    src_b = """\
import math as m2

def rich_clone(x, y=1, *, z=2, **opts):
    global OTHER_STATE
    OTHER_STATE = -x if (x and y) else +y
    txt = f"{x:.4f}"
    try:
        match opts:
            case {"key": v, **tail}:
                return v
            case [*elems]:
                return elems
            case _ as fallback:
                return fallback
    except ValueError:
        return 0
    except:
        return -1
"""
    assert _pair_score(src_a, src_b, tmp_path) == 1.0

    # ClassDef inside a function + async def with *args/**kwargs/kw_defaults
    cls_src = """\
class BaseMeta(type):
    pass

async def make_box(*args, flag=True, **kwargs):
    class Box(object, metaclass=BaseMeta):
        def run(self):
            return len(args) + len(kwargs)
    return Box().run()
"""
    app = tmp_path / "cls_app"
    app.mkdir()
    cf = app / "cls.py"
    cf.write_text(cls_src, encoding="utf-8")
    entries, warnings = dry.scan_files([cf], [app], tmp_path, min_lines=1, min_nodes=1)
    assert not warnings
    assert any(e.qualname == "make_box" for e in entries)
    assert any(e.qualname == "Box.run" for e in entries)


def test_dry_cli_formats_errors_syntax_warning_and_baseline_regression(
    tmp_path, capsys
):
    import pytest

    assert dry.run(["--help"]) == 0
    assert "Usage:" in capsys.readouterr().out

    for bad_args, expected_code in (
        (["--unknown"], 1),
        (["--threshold", "nan_text"], 1),
        (["--min-lines", "-1"], 1),
        (["--min-lines", "abc"], 1),
        (["--min-nodes"], 1),
        (["--format", "xml"], 2),
    ):
        assert dry.run(bad_args) == expected_code
        assert capsys.readouterr().err

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    assert dry.run(["--root", str(empty_dir)]) == 0
    assert "No source files to analyze." in capsys.readouterr().out
    assert dry.run(["--root", str(empty_dir), "--changed"]) != 0
    assert capsys.readouterr().err

    app = tmp_path / "proj" / "app"
    app.mkdir(parents=True)
    (app / "broken.py").write_text("def oops(:\n", encoding="utf-8")
    body = (
        "def fn_one(items):\n"
        "    total = 0\n"
        "    for item in items:\n"
        "        total += item * 2\n"
        "    return total\n"
    )
    fa = app / "a.py"
    fb = app / "b.py"
    fa.write_text(body, encoding="utf-8")
    fb.write_text(body.replace("fn_one", "fn_two"), encoding="utf-8")

    # --edn output + syntax warning + positional filter
    code = dry.run(
        [
            "--root",
            str(tmp_path / "proj"),
            "--edn",
            "--min-lines",
            "3",
            "--min-nodes",
            "10",
            str(fa),
            str(fb),
            "app/",
        ]
    )
    assert code == 2
    out = capsys.readouterr().out
    assert ":candidates" in out

    # Syntax warning reported when scanning broken.py
    assert (
        dry.run(
            [
                "--root",
                str(tmp_path / "proj"),
                "--text",
                "--format",
                "text",
                "--min-lines",
                "3",
                "--min-nodes",
                "10",
            ]
        )
        == 2
    )
    err = capsys.readouterr().err
    assert "dry:" in err

    # Baseline regression when baseline has lower score
    bl = tmp_path / "proj" / "dry-bl.edn"
    bl.write_text(
        '{"a.py::fn_one <-> b.py::fn_two" {:score 0.85}}\n',
        encoding="utf-8",
    )
    assert (
        dry.run(
            [
                "--root",
                str(tmp_path / "proj"),
                "--source-root",
                str(app),
                "--min-lines",
                "3",
                "--min-nodes",
                "10",
                "--baseline",
                str(bl),
            ]
        )
        == 2
    )
    assert "DRY baseline regression:" in capsys.readouterr().err

    with pytest.raises(SystemExit) as exc:
        dry.main(["--help"])
    assert exc.value.code == 0
