"""Unit tests for the authentic Uncle Bob C++ gate (`tools/native/arch_cpp.py`).

Every case builds a *real* C/C++ tree under ``tmp_path`` — headers, translation
units, and a real LCOV report — and drives the same primitives the Python gate
uses. Nothing is mocked except the optional ``lizard`` accelerator, which is
faked by putting a stub executable on ``PATH`` precisely because it is a
subprocess, never an import.

Covered: quoted-``#include`` resolution (relative *and* root-based) with
``<system>`` includes ignored, header+source module folding, Tarjan ADP include
cycles, the Core/Shell Dependency Rule, the pure-Python McCabe fallback,
CRAP scoring against ``parse_lcov`` coverage, and the CLI contract.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1]
if str(PACK) not in sys.path:
    sys.path.insert(0, str(PACK))

from tools.metrics import crap as crap_metrics
from tools.native import arch_cpp

LAYER_RULES = {
    "core_paths": ["domain", "core"],
    "shell_paths": ["adapters", "http", "workers", "cli"],
}


def write_cpp(base: Path, files: dict[str, str]) -> Path:
    """Materialize C/C++ sources under *base*, creating parents as needed."""
    for rel, content in files.items():
        target = base / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return base


def write_lcov(path: Path, records: dict[str, list[tuple[int, int]]]) -> Path:
    """Write a real LCOV file: ``{source_path: [(line, hits), ...]}``."""
    lines: list[str] = []
    for source, hits in records.items():
        lines.append(f"SF:{source}")
        for line, count in hits:
            lines.append(f"DA:{line},{count}")
        lines.append("end_of_record")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# Include graph: resolution, module folding, system includes.
# --------------------------------------------------------------------------- #


INCLUDE_TREE = {
    "domain/port.h": "#pragma once\nnamespace domain { class Port {}; }\n",
    "domain/port.cpp": (
        '#include "domain/port.h"\n'
        "#include <vector>\n"
        "#include <string>\n"
        "namespace domain { int ping() { return 1; } }\n"
    ),
    "adapters/repo.h": (
        "#pragma once\n"
        '#include "../domain/port.h"\n'
        "namespace adapters { class Repo {}; }\n"
    ),
    "app/main.cpp": (
        '#include "adapters/repo.h"\n'
        '#include "domain/port.h"\n'
        "int main() { return 0; }\n"
    ),
}


def test_quoted_includes_resolve_relative_and_root_based(tmp_path: Path):
    root = write_cpp(tmp_path / "src", INCLUDE_TREE)
    graph = arch_cpp.scan_include_graph([root])

    assert sorted(graph.files) == ["adapters.repo", "app.main", "domain.port"]
    edges = {(src, dst) for src, dst, _kind in graph.edges}
    # Root-based spelling (main.cpp -> domain/port.h) and relative spelling
    # (adapters/repo.h -> ../domain/port.h) land on the SAME node.
    assert ("app.main", "domain.port") in edges
    assert ("adapters.repo", "domain.port") in edges
    # A header and its translation unit are one module: no self edge, no
    # duplicate node for domain/port.cpp.
    assert ("domain.port", "domain.port") not in edges
    assert "domain.port.cpp" not in graph.files
    assert len(graph.files["domain.port"].paths) == 2


def test_system_includes_are_ignored_not_graph_nodes(tmp_path: Path):
    root = write_cpp(
        tmp_path / "src",
        {
            "core/uses_std.h": (
                "#pragma once\n"
                "#include <vector>\n"
                "#include <string>\n"
                "#include <memory>\n"
                "namespace core { int f(); }\n"
            ),
            "core/omits_angle.h": "#pragma once\nnamespace core { int g(); }\n",
        },
    )
    graph = arch_cpp.scan_include_graph([root])
    targets = {dst for _src, dst, _kind in graph.edges}
    assert targets == set()
    assert "vector" not in graph.files
    assert "std" not in graph.files
    assert graph.unresolved == []


def test_include_inside_a_comment_is_not_a_dependency(tmp_path: Path):
    root = write_cpp(
        tmp_path / "src",
        {
            "core/a.h": (
                "#pragma once\n"
                "// #include \"shell/b.h\"\n"
                "/*\n#include \"shell/b.h\"\n*/\n"
                "namespace core { int a(); }\n"
            ),
            "shell/b.h": "#pragma once\nnamespace shell { int b(); }\n",
        },
    )
    graph = arch_cpp.scan_include_graph([root])
    assert graph.edges == []


def test_duplicate_include_of_one_target_is_one_edge(tmp_path: Path):
    root = write_cpp(
        tmp_path / "src",
        {
            "core/a.h": "#pragma once\n#include <cstdint>\nnamespace core { int a(); }\n",
            "core/b.h": (
                "#pragma once\n"
                '#include "core/a.h"\n'
                '#include "./a.h"\n'
                '#include "core/a.h"\n'
                "namespace core { int b(); }\n"
            ),
        },
    )
    graph = arch_cpp.scan_include_graph([root])
    assert [(src, dst) for src, dst, _k in graph.edges] == [("core.b", "core.a")]


def test_unresolved_include_is_reported_not_silently_dropped(tmp_path: Path):
    root = write_cpp(
        tmp_path / "src",
        {
            "core/a.h": (
                "#pragma once\n"
                '#include "core/missing.h"\n'
                "namespace core { int a(); }\n"
            ),
        },
    )
    graph = arch_cpp.scan_include_graph([root])
    assert graph.edges == []
    assert len(graph.unresolved) == 1
    assert graph.unresolved[0]["target"] == "core/missing.h"
    assert graph.unresolved[0]["file"] == "core.a"
    assert graph.unresolved[0]["line"] == 2


def test_multiple_roots_are_merged_with_one_namespace(tmp_path: Path):
    include_root = write_cpp(
        tmp_path / "include",
        {"domain/api.h": "#pragma once\nnamespace domain { int api(); }\n"},
    )
    src_root = write_cpp(
        tmp_path / "src",
        {
            "app/main.cpp": (
                '#include "domain/api.h"\nint main() { return 0; }\n'
            )
        },
    )
    graph = arch_cpp.scan_include_graph([include_root, src_root])
    assert sorted(graph.files) == ["app.main", "domain.api"]
    assert [(src, dst) for src, dst, _k in graph.edges] == [
        ("app.main", "domain.api")
    ]


def test_build_directories_are_skipped(tmp_path: Path):
    root = write_cpp(
        tmp_path / "src",
        {
            "core/a.h": "#pragma once\nnamespace core { int a(); }\n",
            "build/generated.h": '#pragma once\n#include "core/a.h"\n',
            "__pycache__/junk.h": "#pragma once\n",
        },
    )
    graph = arch_cpp.scan_include_graph([root])
    assert sorted(graph.files) == ["core.a"]


# --------------------------------------------------------------------------- #
# ADP: include cycles (reusing tools.arch.validate.find_cycles / tarjan_scc).
# --------------------------------------------------------------------------- #


def test_include_cycle_is_detected(tmp_path: Path):
    root = write_cpp(
        tmp_path / "src",
        {
            "core/a.h": (
                '#pragma once\n#include "shell/b.h"\n'
                "namespace core { int a(); }\n"
            ),
            "shell/b.h": (
                '#pragma once\n#include "core/a.h"\n'
                "namespace shell { int b(); }\n"
            ),
        },
    )
    graph = arch_cpp.scan_include_graph([root])
    cycles = arch_cpp.find_include_cycles(graph)
    assert [arch_cpp.format_cycle(cycle) for cycle in cycles] == [
        "core.a -> shell.b -> core.a"
    ]


def test_self_include_is_not_a_cycle_but_mutual_includes_are(tmp_path: Path):
    root = write_cpp(
        tmp_path / "src",
        {
            "core/self.h": '#pragma once\n#include "core/self.h"\n',
            "pkg/x.h": '#pragma once\n#include "pkg/y.h"\n',
            "pkg/y.h": '#pragma once\n#include "pkg/x.h"\n',
        },
    )
    graph = arch_cpp.scan_include_graph([root])
    cycles = arch_cpp.find_include_cycles(graph)
    assert [arch_cpp.format_cycle(cycle) for cycle in cycles] == [
        "pkg.x -> pkg.y -> pkg.x"
    ]


def test_acyclic_tree_reports_no_cycles(tmp_path: Path):
    root = write_cpp(tmp_path / "src", INCLUDE_TREE)
    graph = arch_cpp.scan_include_graph([root])
    assert arch_cpp.find_include_cycles(graph) == []


# --------------------------------------------------------------------------- #
# Dependency Rule: Core must not depend on Shell.
# --------------------------------------------------------------------------- #


def test_dependency_rule_flags_core_depending_on_shell(tmp_path: Path):
    root = write_cpp(
        tmp_path / "src",
        {
            "domain/entity.h": "#pragma once\nnamespace domain { int e(); }\n",
            "adapters/repo.h": (
                '#pragma once\n#include "domain/entity.h"\n'
                "namespace adapters { int r(); }\n"
            ),
            # The defect: an inner-layer header includes an outer-layer one.
            "domain/oops.h": (
                '#pragma once\n#include "adapters/repo.h"\n'
                "namespace domain { int oops(); }\n"
            ),
        },
    )
    graph = arch_cpp.scan_include_graph([root])
    levels = arch_cpp.layer_levels(graph, LAYER_RULES)
    assert levels[0] == ["domain.entity", "domain.oops"]
    assert levels[1] == ["adapters.repo"]

    violations = arch_cpp.dependency_rule_violations(graph, levels)
    assert violations == [("domain.oops", "adapters.repo", "include")]
    # Shell depending on core is the healthy direction: no violation.
    assert ("adapters.repo", "domain.entity", "include") not in violations


def test_dependency_rule_uses_policy_levels_verbatim(tmp_path: Path):
    root = write_cpp(
        tmp_path / "src",
        {
            "inner/a.h": (
                '#pragma once\n#include "outer/b.h"\n'
                "namespace inner { int a(); }\n"
            ),
            "outer/b.h": "#pragma once\nnamespace outer { int b(); }\n",
        },
    )
    graph = arch_cpp.scan_include_graph([root])
    # policy.json `levels` work for C++ unchanged: no layer_rules needed.
    assert arch_cpp.dependency_rule_violations(
        graph, [["inner"], ["outer"]]
    ) == [("inner.a", "outer.b", "include")]
    assert arch_cpp.unranked_nodes(graph, [["inner"]]) == ["outer.b"]


def test_layer_levels_returns_empty_without_rules(tmp_path: Path):
    root = write_cpp(tmp_path / "src", INCLUDE_TREE)
    graph = arch_cpp.scan_include_graph([root])
    assert arch_cpp.layer_levels(graph, None) == []
    assert arch_cpp.dependency_rule_violations(graph, []) == []
    assert arch_cpp.unranked_nodes(graph, []) == []


def test_unlisted_paths_are_unranked_not_silently_core(tmp_path: Path):
    root = write_cpp(
        tmp_path / "src",
        {
            "domain/a.h": "#pragma once\nnamespace domain { int a(); }\n",
            "misc/stray.h": "#pragma once\nnamespace misc { int s(); }\n",
        },
    )
    graph = arch_cpp.scan_include_graph([root])
    levels = arch_cpp.layer_levels(graph, LAYER_RULES)
    assert arch_cpp.unranked_nodes(graph, levels) == ["misc.stray"]


# --------------------------------------------------------------------------- #
# Pure-Python McCabe complexity fallback (the required path).
# --------------------------------------------------------------------------- #


def test_complexity_fallback_counts_decision_points(tmp_path: Path):
    root = write_cpp(
        tmp_path / "src",
        {
            "core/logic.cpp": """\
#include <vector>

int trivial() {
  return 1;
}

int branchy(int a, int b) {
  if (a > 0 && b > 0) {
    return a;
  }
  for (int i = 0; i < a; ++i) {
    while (b > i) {
      b -= 1;
    }
  }
  switch (a) {
    case 1:
      return 1;
    case 2:
      return 2;
    default:
      return 3;
  }
}
""",
        },
    )
    spans = arch_cpp.scan_function_spans(root / "core" / "logic.cpp", "core.logic")
    by_name = {span.name: span for span in spans}

    # CC = 1 + decisions; trivial has none.
    assert by_name["trivial"].cc == 1
    # if + && + for + while + switch + 2 case labels = 7 decisions -> CC 8.
    assert by_name["branchy"].cc == 8
    assert by_name["branchy"].line < by_name["branchy"].end_line


def test_complexity_fallback_ignores_comments_and_string_literals(tmp_path: Path):
    root = write_cpp(
        tmp_path / "src",
        {
            "core/noise.cpp": '''\
// if (a) { for (;;) {} }
/* while (b && c) { switch (x) { case 1: break; } } */
const char* msg = "if (x) { while (y) { switch (z) { case 9: break; } } }";
int plain(int a) {
  return a ? 1 : 2;
}
''',
        },
    )
    spans = arch_cpp.scan_function_spans(root / "core" / "noise.cpp", "core.noise")
    assert [span.name for span in spans] == ["plain"]
    # Only the real ternary counts: 1 + 1.
    assert spans[0].cc == 2


def test_complexity_fallback_ignores_preprocessor_braces(tmp_path: Path):
    root = write_cpp(
        tmp_path / "src",
        {
            "core/macro.cpp": """\
#define BEGIN_BLOCK {
#define END_BLOCK }
int guarded(int a) {
  if (a) {
    return 1;
  }
  return 0;
}
""",
        },
    )
    spans = arch_cpp.scan_function_spans(root / "core" / "macro.cpp", "core.macro")
    names = {span.name for span in spans}
    assert "guarded" in names
    guarded = next(span for span in spans if span.name == "guarded")
    assert guarded.cc == 2


def test_complexity_fallback_skips_control_flow_and_scope_initialisers(
    tmp_path: Path,
):
    root = write_cpp(
        tmp_path / "src",
        {
            "core/shapes.h": """\
#pragma once
namespace core {
struct Thing {
  int value;
};

int scoped(int a) {
  if (a) {
    return 1;
  }
  return 0;
}
}
""",
        },
    )
    spans = arch_cpp.scan_function_spans(root / "core" / "shapes.h", "core.shapes")
    assert [span.name for span in spans] == ["scoped"]
    assert spans[0].cc == 2


def test_scoped_engine_is_stdlib_when_lizard_is_absent(tmp_path: Path, monkeypatch):
    root = write_cpp(tmp_path / "src", INCLUDE_TREE)
    monkeypatch.setattr(arch_cpp.shutil, "which", lambda _name: None)
    files = {"domain.port": [root / "domain" / "port.cpp"]}
    spans, engine = arch_cpp.scan_complexity(files, use_lizard=True)
    assert engine == "stdlib"
    assert [span.name for span in spans] == ["ping"]


# --------------------------------------------------------------------------- #
# The optional lizard accelerator: subprocess only, never imported.
# --------------------------------------------------------------------------- #


@pytest.fixture(name="fake_lizard")
def fake_lizard_fixture(tmp_path: Path):
    """Install a stub ``lizard`` on PATH that prints real ``--csv`` columns."""
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    script = bin_dir / "lizard"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "path = sys.argv[-1]\n"
        "print('1,7,12,3,4,5,%s,accelerated,2,9' % path)\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return bin_dir


def test_lizard_is_used_when_installed(tmp_path: Path, fake_lizard, monkeypatch):
    root = write_cpp(tmp_path / "src", INCLUDE_TREE)
    monkeypatch.setenv("PATH", f"{fake_lizard}{os.pathsep}{os.environ.get('PATH', '')}")
    assert arch_cpp.lizard_available() is True

    files = {"domain.port": [root / "domain" / "port.cpp"]}
    spans, engine = arch_cpp.scan_complexity(files, use_lizard=True)
    assert engine == "lizard"
    assert [(span.name, span.cc) for span in spans] == [("accelerated", 7)]


def test_no_lizard_flag_forces_the_pure_python_scanner(
    tmp_path: Path, fake_lizard, monkeypatch
):
    root = write_cpp(tmp_path / "src", INCLUDE_TREE)
    monkeypatch.setenv("PATH", f"{fake_lizard}{os.pathsep}{os.environ.get('PATH', '')}")
    files = {"domain.port": [root / "domain" / "port.cpp"]}
    spans, engine = arch_cpp.scan_complexity(files, use_lizard=False)
    assert engine == "stdlib"
    assert [span.name for span in spans] == ["ping"]


def test_a_broken_lizard_falls_back_instead_of_failing(tmp_path: Path, monkeypatch):
    bin_dir = tmp_path / "badbin"
    bin_dir.mkdir()
    script = bin_dir / "lizard"
    script.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    root = write_cpp(tmp_path / "src", INCLUDE_TREE)
    files = {"domain.port": [root / "domain" / "port.cpp"]}
    spans, engine = arch_cpp.scan_complexity(files, use_lizard=True)
    assert engine == "stdlib"
    assert [span.name for span in spans] == ["ping"]


def test_arch_cpp_never_imports_lizard():
    """lizard is a subprocess accelerator, never an importable dependency."""
    import ast

    source = (PACK / "tools" / "native" / "arch_cpp.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert "lizard" not in imported
    assert "subprocess" in imported
    assert "shutil.which" in source  # discovered as a binary, not imported


# --------------------------------------------------------------------------- #
# CRAP: coverage via the shared parse_lcov, threshold <= 10.0.
# --------------------------------------------------------------------------- #


def test_crap_score_matches_the_shared_formula():
    # CC=10, 0% coverage -> 10^2 * 1 + 10 = 110.
    assert arch_cpp.crap_metrics.crap_score(10, 0.0) == 110.0
    # 100% coverage -> CRAP collapses to CC.
    assert arch_cpp.crap_metrics.crap_score(10, 100.0) == 10.0


def test_crap_uses_lcov_coverage_from_the_shared_parser(tmp_path: Path):
    root = write_cpp(
        tmp_path / "src",
        {
            "core/logic.cpp": """\
int simple(int a) {
  return a;
}

int tangled(int a) {
  if (a > 0) {
    return 1;
  }
  if (a < -5) {
    return 2;
  }
  if (a == 42) {
    return 3;
  }
  if (a == 7) {
    return 4;
  }
  return 0;
}
""",
        },
    )
    source = (root / "core" / "logic.cpp").resolve()
    lcov_path = write_lcov(
        tmp_path / "lcov.info",
        {
            # Every line of `simple` covered; only the signature line of
            # `tangled` is instrumented and covered, so its body scores ~0%.
            str(source): [
                (1, 1), (2, 1), (5, 1), (6, 0), (7, 0), (8, 0), (9, 0),
                (10, 0), (11, 0), (12, 0), (13, 0), (14, 0), (15, 0),
                (16, 0), (17, 0), (18, 0),
            ],
        },
    )
    lcov = crap_metrics.parse_lcov(lcov_path.read_text(encoding="utf-8"))
    assert lcov  # the real shared parser produced a record

    spans = arch_cpp.scan_function_spans(source, "core.logic")
    files = {"core.logic": [source]}
    rows = arch_cpp.score_crap(spans, lcov=lcov, files=files)
    by_name = {row.name: row for row in rows}

    assert by_name["simple"].coverage == 100.0
    assert by_name["simple"].crap == 1.0
    # tangled is barely covered AND branchy: CRAP explodes past the 10.0 line.
    assert by_name["tangled"].cc == 5
    assert by_name["tangled"].coverage is not None
    assert by_name["tangled"].coverage < 50
    assert by_name["tangled"].crap > 10.0
    assert [row.name for row in arch_cpp.crap_breaches(rows, 10.0)] == ["tangled"]


def test_crap_is_none_without_coverage_data(tmp_path: Path):
    root = write_cpp(
        tmp_path / "src",
        {"core/only.cpp": "int f(int a) { return a; }\n"},
    )
    source = root / "core" / "only.cpp"
    spans = arch_cpp.scan_function_spans(source, "core.only")
    rows = arch_cpp.score_crap(spans, lcov=None, files={"core.only": [source]})
    assert rows[0].coverage is None
    assert rows[0].crap is None
    # An unmeasured function cannot breach a threshold.
    assert arch_cpp.crap_breaches(rows, 10.0) == []


def test_check_project_clean_tree_is_ok(tmp_path: Path):
    root = write_cpp(tmp_path / "src", INCLUDE_TREE)
    report = arch_cpp.check_project([root], layer_rules=LAYER_RULES)
    assert report["ok"] is True
    assert report["problems"] == []
    assert report["summary"]["file_count"] == 3
    assert report["summary"]["cycle_count"] == 0
    assert report["summary"]["dependency_rule_violations"] == 0
    assert report["summary"]["engine"] == "stdlib"
    # `app/main.cpp` is the composition root: it matches no layer rule, so it is
    # reported (deterministically) but does not fail an unranked-lenient gate.
    assert report["unranked"] == ["app.main"]
    assert any("unranked file: app.main" in w for w in report["warnings"])


def test_check_project_strict_unranked_promotes_to_failure(tmp_path: Path):
    root = write_cpp(tmp_path / "src", INCLUDE_TREE)
    report = arch_cpp.check_project(
        [root], layer_rules=LAYER_RULES, strict_unranked=True
    )
    assert report["ok"] is False
    assert "unranked file: app.main" in report["problems"]


def test_check_project_reports_cycle_and_dependency_rule_together(tmp_path: Path):
    root = write_cpp(
        tmp_path / "src",
        {
            "domain/a.h": (
                '#pragma once\n#include "adapters/repo.h"\n'
                "namespace domain { int a(); }\n"
            ),
            "adapters/repo.h": (
                '#pragma once\n#include "domain/a.h"\n'
                "namespace adapters { int r(); }\n"
            ),
        },
    )
    report = arch_cpp.check_project([root], layer_rules=LAYER_RULES)
    assert report["ok"] is False
    assert report["cycles"] == ["adapters.repo -> domain.a -> adapters.repo"]
    assert report["summary"]["cycle_count"] == 1
    assert any(
        "dependency rule" in problem for problem in report["problems"]
    )


def test_check_project_crap_breach_is_reported(tmp_path: Path):
    body = "\n".join(
        [f"  if (a == {i}) {{ return {i}; }}" for i in range(12)]
    )
    root = write_cpp(
        tmp_path / "src",
        {
            "core/ugly.cpp": (
                "int ugly(int a) {\n" + body + "\n  return -1;\n}\n"
            )
        },
    )
    source = (root / "core" / "ugly.cpp").resolve()
    lcov_path = write_lcov(
        tmp_path / "lcov.info", {str(source): [(1, 1)]}
    )
    lcov = crap_metrics.parse_lcov(lcov_path.read_text(encoding="utf-8"))
    report = arch_cpp.check_project([root], lcov=lcov, threshold=10.0)
    assert report["ok"] is False
    assert report["summary"]["crap_breaches"] == 1
    assert any(
        "crap threshold exceeded" in problem for problem in report["problems"]
    )
    assert report["crap"][0]["coverage"] is not None


# --------------------------------------------------------------------------- #
# CLI contract.
# --------------------------------------------------------------------------- #


def run_cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "tools.native.arch_cpp", *args],
        cwd=PACK,
        capture_output=True,
        text=True,
        check=False,
    )


def test_cli_help_exits_zero():
    result = run_cli("--help")
    assert result.returncode == 0
    assert "Usage: native arch" in result.stdout
    assert "--cpp-root" in result.stdout


def test_cli_clean_tree_exits_zero_and_json_is_parseable(tmp_path: Path):
    root = write_cpp(tmp_path / "src", INCLUDE_TREE)
    result = run_cli("--cpp-root", str(root), "--json")
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["summary"]["file_count"] == 3


def test_cli_cycle_exits_one(tmp_path: Path):
    root = write_cpp(
        tmp_path / "src",
        {
            "core/a.h": (
                '#pragma once\n#include "shell/b.h"\n'
                "namespace core { int a(); }\n"
            ),
            "shell/b.h": (
                '#pragma once\n#include "core/a.h"\n'
                "namespace shell { int b(); }\n"
            ),
        },
    )
    result = run_cli("--cpp-root", str(root))
    assert result.returncode == 1
    assert "include cycle:" in result.stdout


def test_cli_crap_breach_exits_two(tmp_path: Path):
    body = "\n".join(
        [f"  if (a == {i}) {{ return {i}; }}" for i in range(12)]
    )
    root = write_cpp(
        tmp_path / "src",
        {
            "core/ugly.cpp": (
                "int ugly(int a) {\n" + body + "\n  return -1;\n}\n"
            )
        },
    )
    source = (root / "core" / "ugly.cpp").resolve()
    lcov_path = write_lcov(tmp_path / "lcov.info", {str(source): [(1, 1)]})
    result = run_cli(
        "--cpp-root", str(root), "--lcov", str(lcov_path), "--json"
    )
    assert result.returncode == 2, result.stdout
    payload = json.loads(result.stdout)
    assert payload["summary"]["crap_breaches"] == 1


def test_cli_uses_policy_levels_and_layer_rules(tmp_path: Path):
    root = write_cpp(
        tmp_path / "src",
        {
            "domain/oops.h": (
                '#pragma once\n#include "adapters/repo.h"\n'
                "namespace domain { int oops(); }\n"
            ),
            "adapters/repo.h": (
                "#pragma once\nnamespace adapters { int r(); }\n"
            ),
        },
    )
    policy_path = tmp_path / "policy.json"
    policy_path.write_text(
        json.dumps(
            {
                "levels": [["domain"], ["adapters"]],
                "layer_rules": LAYER_RULES,
            }
        ),
        encoding="utf-8",
    )
    result = run_cli(
        "--cpp-root", str(root), "--policy", str(policy_path)
    )
    assert result.returncode == 1
    assert "dependency rule: domain.oops -> adapters.repo" in result.stdout


def test_cli_rejects_a_missing_root(tmp_path: Path):
    result = run_cli("--cpp-root", str(tmp_path / "nowhere"))
    assert result.returncode == 1
    assert "root not found" in result.stderr
    assert "Traceback" not in result.stderr


def test_cli_rejects_a_missing_lcov_file(tmp_path: Path):
    root = write_cpp(tmp_path / "src", INCLUDE_TREE)
    result = run_cli(
        "--cpp-root", str(root), "--lcov", str(tmp_path / "none.info")
    )
    assert result.returncode == 1
    assert "LCOV report not found" in result.stderr
    assert "Traceback" not in result.stderr


def test_cli_reports_a_malformed_policy_cleanly(tmp_path: Path):
    root = write_cpp(tmp_path / "src", INCLUDE_TREE)
    bad = tmp_path / "policy.json"
    bad.write_text("{ nope", encoding="utf-8")
    result = run_cli("--cpp-root", str(root), "--policy", str(bad))
    assert result.returncode == 1
    assert "cannot read policy" in result.stderr
    assert "Traceback" not in result.stderr


def test_cli_without_roots_and_without_config_fails_cleanly(
    tmp_path: Path, monkeypatch
):
    monkeypatch.delenv("SWARM_WORKDIR", raising=False)
    result = run_cli("--json")
    # The pack config in this repo declares no cpp_roots, so there is nothing to
    # scan: that is a clean usage error, not a traceback.
    assert result.returncode == 1
    assert "Traceback" not in result.stderr
    assert "no C/C++ roots" in result.stderr


def test_cli_unresolved_include_is_a_warning_until_strict(tmp_path: Path):
    root = write_cpp(
        tmp_path / "src",
        {
            "core/a.h": (
                '#pragma once\n#include "core/missing.h"\n'
                "namespace core { int a(); }\n"
            )
        },
    )
    tolerant = run_cli("--cpp-root", str(root))
    assert tolerant.returncode == 0
    assert "warning:" in tolerant.stdout

    strict = run_cli("--cpp-root", str(root), "--strict")
    assert strict.returncode == 1
    assert "missing.h" in strict.stdout


def test_mask_cpp_source_preserves_offsets_and_newlines():
    text = 'int a; // if (x) {\n/* while (y) */\nint b = 1;\n'
    masked = arch_cpp.mask_cpp_source(text)
    assert len(masked) == len(text)
    assert masked.count("\n") == text.count("\n")
    assert "if" not in masked and "while" not in masked
    assert "int b = 1;" in masked


def test_mask_cpp_source_keeps_literals_when_asked():
    text = '#include "core/a.h"\nconst char* s = "if";\n'
    kept = arch_cpp.mask_cpp_source(text, keep_literals=True)
    # The include target must survive for the include parser to read it.
    assert '"core/a.h"' in kept
    assert len(kept) == len(text)

    blanked = arch_cpp.mask_cpp_source(text, keep_literals=False)
    # ... and the complexity scanner must NOT see the "if" inside the literal.
    assert "if" not in blanked
    assert '"core/a.h"' not in blanked
