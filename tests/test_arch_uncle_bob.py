"""Unit tests for the Uncle Bob metrics/validation drift fixes and `arch check`.

Every case builds a *real* Python source tree under ``tmp_path`` and scans it, so
the assertions are about observed AST behaviour rather than mocks. The three
defects pinned here are the ones the v3 plan names:

1. an isolated group (``Ca == 0 and Ce == 0``) has an **undefined** instability,
   not "maximally stable" ``0.0``, and SDP never compares an undefined value;
2. layer detection is driven by configured ``layer_rules``, not by a hardcoded
   ``"shell"`` path segment;
3. ``if TYPE_CHECKING:`` edges are exempt from module *and* class cycles unless
   they are explicitly counted.

Plus the single-pass ``arch check`` subcommand: one scan, every rule, deterministic
exit codes, and worktree-anchored source roots.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1]
if str(PACK) not in sys.path:
    sys.path.insert(0, str(PACK))
if str(PACK / "tests") not in sys.path:
    sys.path.insert(0, str(PACK / "tests"))

from conftest import import_arch

from tools.arch.metrics import (
    UNCLASSIFIED_LAYER,
    format_metrics_table,
    layer_of_path,
    module_metrics,
    package_metrics,
)
from tools.arch.scan import scan_sources
from tools.arch.validate import (
    check_class_layers,
    find_class_cycles,
    find_module_cycles,
    find_package_cycles,
    report_architecture,
)

arch = import_arch()

LAYER_RULES = {
    "core_paths": ["domain", "core"],
    "shell_paths": ["adapters", "http", "workers", "cli"],
}


def write_tree(base: Path, files: dict[str, str]) -> Path:
    """Materialize *files* (relative path -> source) under *base*."""
    for rel, content in files.items():
        target = base / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return base


def write_project(
    root: Path,
    source: dict[str, str],
    *,
    policy: dict | None = None,
    app: str = "app",
    design: str = "design",
    docs: bool = True,
    runtime: dict | None = None,
) -> Path:
    """Build a full fake project (source + design + optional docs) under *root*."""
    project = root / "proj"
    write_tree(project / app, {"__init__.py": "", **source})
    design_dir = project / design
    design_dir.mkdir(parents=True, exist_ok=True)
    (design_dir / "overlay.json").write_text(
        json.dumps({"nodes": [], "edges": [], "annotations": {}}), encoding="utf-8"
    )
    (design_dir / "policy.json").write_text(
        json.dumps({"prefix": app, "levels": [], **(policy or {})}), encoding="utf-8"
    )
    if runtime is not None:
        (design_dir / "runtime.json").write_text(
            json.dumps(runtime), encoding="utf-8"
        )
    if docs:
        (project / "docs" / "specs").mkdir(parents=True, exist_ok=True)
    return project


def write_config(
    root: Path,
    project: Path,
    *,
    app: str = "app",
    extra: dict | None = None,
    name: str = "demo",
) -> Path:
    """Write a pack config selecting *project* and point SWARM_CONFIG at it."""
    cfg = root / "pack.json"
    entry = {
        "project_root": str(project),
        "source_roots": [app],
        "class_root": app,
        "docs_root": "docs",
        "design_root": "design",
        **(extra or {}),
    }
    cfg.write_text(
        json.dumps(
            {
                "selector_env": "PACK_PROJECT",
                "default_project": name,
                "projects": {name: entry},
            }
        ),
        encoding="utf-8",
    )
    return cfg


@pytest.fixture(name="project_env")
def project_env_fixture(tmp_path: Path, monkeypatch):
    """Return a builder that installs a fake project as the selected one.

    ``arch`` reads ``paths`` once at import, so the builder monkeypatches the
    resolved attributes rather than reloading the module: that keeps each test's
    project fully isolated while still exercising the real resolution helpers.
    """
    monkeypatch.setattr(arch.paths, "NAME", "demo")
    monkeypatch.setattr(arch.paths, "SOURCE", "default_project")
    monkeypatch.setattr(arch.paths, "SUBSYSTEMS", [])
    monkeypatch.setattr(arch.paths, "LEGACY_DESIGN", False)
    # `CFG` only exists once paths.py exposes it; patch it when present so the
    # `layer_rules` config path is exercised without requiring that attribute.
    if hasattr(arch.paths, "CFG"):
        monkeypatch.setattr(arch.paths, "CFG", {})
    monkeypatch.delenv("SWARM_WORKDIR", raising=False)

    def build(source: dict[str, str], **kwargs) -> Path:
        cfg_extra = kwargs.pop("extra", None)
        project = write_project(tmp_path, source, **kwargs)
        app = kwargs.get("app", "app")
        docs = project / "docs"
        design_dir = project / kwargs.get("design", "design")
        monkeypatch.setattr(arch.paths, "PROJECT", project)
        monkeypatch.setattr(arch.paths, "APP", project / app)
        monkeypatch.setattr(arch.paths, "PIPELINE", project / app)
        monkeypatch.setattr(arch.paths, "SOURCE_ROOTS", [project / app])
        monkeypatch.setattr(arch.paths, "DOCS", docs)
        monkeypatch.setattr(arch.paths, "DESIGN_DIR", design_dir)
        monkeypatch.setattr(arch.paths, "DESIGN", design_dir / "overlay.json")
        monkeypatch.setattr(arch.paths, "POLICY", design_dir / "policy.json")
        monkeypatch.setattr(arch.paths, "RUNTIME", design_dir / "runtime.json")
        monkeypatch.setattr(arch.paths, "SPECS", {})
        monkeypatch.setattr(arch, "PIPELINE", project / app)
        monkeypatch.setattr(arch, "RUNTIME", design_dir / "runtime.json")
        monkeypatch.setattr(arch, "DOCS", docs)
        monkeypatch.setattr(arch, "SPECS", {})
        monkeypatch.setattr(arch, "SPEC_DIR", docs / "specs")
        if cfg_extra is not None:
            monkeypatch.setattr(arch.paths, "CFG", dict(cfg_extra))
            if "layer_rules" in cfg_extra:
                # Also mirror into the policy so the fallback path agrees.
                policy_path = design_dir / "policy.json"
                data = json.loads(policy_path.read_text(encoding="utf-8"))
                data["layer_rules"] = cfg_extra["layer_rules"]
                policy_path.write_text(json.dumps(data), encoding="utf-8")
        return project

    return build


# --------------------------------------------------------------------------- #
# A1. Isolated groups have an undefined instability, and SDP skips them.
# --------------------------------------------------------------------------- #


def test_isolated_group_instability_and_distance_are_none(tmp_path: Path):
    root = write_tree(
        tmp_path / "sys",
        {
            "__init__.py": "",
            "isolated/alone.py": "class Alone:\n    pass\n",
            "stable/port.py": "class Port:\n    pass\n",
            "user/use.py": "from sys.stable.port import Port\n\nclass Use:\n    pass\n",
        },
    )
    report = package_metrics(scan_sources(root), prefix="sys")
    packages = report["packages"]

    assert packages["isolated"]["ca"] == 0
    assert packages["isolated"]["ce"] == 0
    assert packages["isolated"]["instability"] is None
    assert packages["isolated"]["distance"] is None
    # An undefined position is not evidence of the Zone of Pain.
    assert packages["isolated"]["zone"] == "normal"

    # A coupled group still gets real numbers: Ca=1, Ce=0 -> I=0.0 -> D=1.0.
    assert packages["stable"]["ca"] == 1
    assert packages["stable"]["instability"] == 0.0
    assert packages["stable"]["distance"] == 1.0
    assert packages["user"]["instability"] == 1.0


def test_sdp_skips_comparisons_where_either_side_is_undefined(tmp_path: Path):
    root = write_tree(
        tmp_path / "sys",
        {
            "__init__.py": "",
            # isolated depends on leaf: isolated has Ca=0, Ce=1 -> I=1.0.
            "isolated/alone.py": "from sys.leaf.c import C\n\nclass Alone:\n    pass\n",
            "leaf/c.py": "class C:\n    pass\n",
            # caller depends on nothing external and is depended on by nobody
            # except... nothing: caller is Ca=0, Ce=0 -> I is None.
            "caller/x.py": "class X:\n    pass\n",
            # mid -> isolated gives mid Ca=1 (leaf? no) and Ce=1.
            "mid/m.py": "from sys.isolated.alone import Alone\n\nclass M:\n    pass\n",
        },
    )
    report = package_metrics(scan_sources(root), prefix="sys")
    packages = report["packages"]

    assert packages["caller"]["instability"] is None
    assert packages["leaf"]["instability"] == 0.0

    # leaf has no outgoing edges, so no comparison is even attempted for it.
    # The pairs that WOULD have compared against an undefined value are listed
    # as "unrated" rather than reported as violations.
    violated = {(v["from"], v["to"]) for v in report["sdp_violations"]}
    unrated = {(u["from"], u["to"]) for u in report["sdp_unrated"]}
    assert not violated & unrated
    for pair in unrated:
        assert (
            packages[pair[0]]["instability"] is None
            or packages[pair[1]]["instability"] is None
        )
    # mid (I=1.0) -> item it depends on (isolated I=1.0): not a violation.
    assert ("mid", "isolated") not in violated


def test_isolated_group_never_produces_an_sdp_violation(tmp_path: Path):
    """The exact defect: a stable leaf depends on a standalone module.

    Before the fix the standalone module reported ``I = 0.0``, so ``leaf``
    (``I = 0.0`` too, or any ``I > 0``) compared as "depends on something more
    stable than itself" or, worse, the standalone looked maximally stable and
    its dependents were flagged. With ``None`` there is nothing to compare.
    """
    root = write_tree(
        tmp_path / "sys",
        {
            "__init__.py": "",
            # `alone` references nothing and nothing references it: I is undefined.
            "alone/thing.py": "class Thing:\n    pass\n",
            # A normal coupled pair still gets real numbers.
            "unstable/user.py": "class U:\n    pass\n",
            "downstream/again.py": (
                "from sys.unstable.user import U\n\nclass A:\n    def u(self) -> U:\n"
                "        return U()\n"
            ),
        },
    )
    report = package_metrics(scan_sources(root), prefix="sys")
    assert report["packages"]["alone"]["instability"] is None
    assert report["packages"]["unstable"]["instability"] == 0.0
    # No SDP violation is invented out of an undefined instability.
    assert report["sdp_violations"] == []


# --------------------------------------------------------------------------- #
# A3. format_metrics_table renders N/A and never crashes on None.
# --------------------------------------------------------------------------- #


def test_format_metrics_table_renders_na_for_undefined_values(tmp_path: Path):
    root = write_tree(
        tmp_path / "sys",
        {
            "__init__.py": "",
            "isolated/alone.py": "class Alone:\n    pass\n",
            "stable/port.py": "class Port:\n    pass\n",
            "user/use.py": "from sys.stable.port import Port\n\nclass Use:\n    pass\n",
        },
    )
    report = package_metrics(scan_sources(root), prefix="sys")
    table = format_metrics_table(report)

    assert "N/A" in table
    assert "None" not in table
    isolated_row = next(
        line for line in table.splitlines() if line.startswith("isolated")
    )
    assert "N/A" in isolated_row
    # The summary line aggregates only scored distances and says how many were
    # unscored, instead of printing a number derived from nothing.
    assert "mean_D=" in table and "unscored=1" in table


def test_format_metrics_table_summary_is_all_na_when_nothing_is_scored(tmp_path: Path):
    root = write_tree(
        tmp_path / "sys",
        {"__init__.py": "", "one/a.py": "class A:\n    pass\n"},
    )
    table = format_metrics_table(package_metrics(scan_sources(root), prefix="sys"))
    summary = next(line for line in table.splitlines() if "summary:" in line)
    assert "mean_D=N/A" in summary
    assert "max_D=N/A" in summary
    assert "0.00" not in summary


def test_format_metrics_table_still_reports_a_real_sdp_violation(tmp_path: Path):
    root = write_tree(
        tmp_path / "app",
        {
            "__init__.py": "",
            "stable/a.py": "from app.unstable.b import B\n\nclass A:\n    pass\n",
            "unstable/b.py": "from app.leaf.c import C\n\nclass B:\n    pass\n",
            "leaf/c.py": "class C:\n    pass\n",
            "c1/x.py": "from app.stable.a import A\n",
            "c2/y.py": "from app.stable.a import A\n",
        },
    )
    report = package_metrics(scan_sources(root), prefix="app")
    assert [v["from"] for v in report["sdp_violations"]] == ["stable"]
    assert "SDP: stable" in format_metrics_table(report)


# --------------------------------------------------------------------------- #
# A4. Configurable layer rules.
# --------------------------------------------------------------------------- #


def test_layer_of_path_uses_legacy_rule_only_without_config():
    assert layer_of_path("core/port.py") == "core"
    assert layer_of_path("shell/impl.py") == "shell"
    assert layer_of_path("a/shell/b.py") == "shell"


def test_layer_of_path_honours_configured_lists():
    # The defect: `domain/` is core in a control-server, not shell, and
    # `adapters/`/`http/`/`workers/` are shell.
    assert layer_of_path("domain/logic.py", LAYER_RULES) == "core"
    assert layer_of_path("core/port.py", LAYER_RULES) == "core"
    assert layer_of_path("adapters/mqtt.py", LAYER_RULES) == "shell"
    assert layer_of_path("http/health.py", LAYER_RULES) == "shell"
    assert layer_of_path("workers/control_worker.py", LAYER_RULES) == "shell"


def test_layer_of_path_is_deterministic_for_unlisted_paths():
    # Neither list matches: the answer is the documented constant, not "core".
    assert layer_of_path("misc/whatever.py", LAYER_RULES) == UNCLASSIFIED_LAYER
    assert UNCLASSIFIED_LAYER == "unclassified"
    # ... and it is stable across calls (no set iteration luck).
    assert {layer_of_path("misc/whatever.py", LAYER_RULES) for _ in range(20)} == {
        "unclassified"
    }


def test_layer_of_path_prefers_shell_when_both_lists_match():
    # A path under both a core and a shell rule is the conservative answer.
    assert layer_of_path("domain/adapters/x.py", LAYER_RULES) == "shell"


def test_layer_of_path_matches_multi_segment_and_dotted_rules():
    rules = {"core_paths": ["app/domain", "app.core"], "shell_paths": []}
    assert layer_of_path("app/domain/x.py", rules) == "core"
    assert layer_of_path("app/core/y.py", rules) == "core"
    assert layer_of_path("other/domain/x.py", rules) == "unclassified"


def test_group_by_layer_uses_configured_rules(tmp_path: Path):
    root = write_tree(
        tmp_path / "app",
        {
            "__init__.py": "",
            "domain/logic.py": "class Logic:\n    pass\n",
            "adapters/mqtt.py": (
                "from app.domain.logic import Logic\n\nclass Mqtt:\n    pass\n"
            ),
            "misc/stray.py": "class Stray:\n    pass\n",
        },
    )
    scan_result = scan_sources(root)

    legacy = package_metrics(scan_result, prefix="app", group_by="layer")
    # Legacy rule: only a literal `shell` segment is shell, so domain and
    # adapters both collapse into core -- the misclassification being fixed.
    assert set(legacy["packages"]) == {"core"}

    configured = package_metrics(
        scan_result, prefix="app", group_by="layer", layer_rules=LAYER_RULES
    )
    assert set(configured["packages"]) == {"core", "shell", "unclassified"}
    assert "app.domain.logic" in configured["packages"]["core"]["modules"]
    assert "app.adapters.mqtt" in configured["packages"]["shell"]["modules"]
    assert "app.misc.stray" in configured["packages"]["unclassified"]["modules"]


def test_module_metrics_accepts_layer_rules(tmp_path: Path):
    root = write_tree(
        tmp_path / "app",
        {"__init__.py": "", "domain/logic.py": "class Logic:\n    pass\n"},
    )
    # module_metrics groups by module, so rules must be accepted and harmless.
    report = module_metrics(scan_sources(root), prefix="app", layer_rules=LAYER_RULES)
    assert "domain.logic" in report["packages"]


def test_check_class_layers_honours_layer_rules(tmp_path: Path):
    root = write_tree(
        tmp_path / "app",
        {
            "__init__.py": "",
            "domain/logic.py": (
                "from app.adapters.repo import Repo\n\n"
                "class Logic:\n"
                "    def make(self) -> Repo:\n"
                "        return Repo()\n"
            ),
            "adapters/repo.py": "class Repo:\n    pass\n",
        },
    )
    scan_result = scan_sources(root)
    # Legacy layer attribute: neither module has a `shell` segment, so both are
    # "core" and the violation is invisible.
    assert check_class_layers(scan_result.classes, scan_result.class_edges) == []
    # With rules, domain -> adapters is exactly a core-depends-on-shell defect.
    problems = check_class_layers(
        scan_result.classes, scan_result.class_edges, layer_rules=LAYER_RULES
    )
    assert problems == [
        (
            "core depends on shell: app.domain.logic.Logic -> "
            "app.adapters.repo.Repo (dependency)"
        )
    ]


# --------------------------------------------------------------------------- #
# A5. TYPE_CHECKING is handled consistently for module, package and class cycles.
# --------------------------------------------------------------------------- #


TYPE_ONLY_TREE = {
    "__init__.py": "",
    "core/a.py": (
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    from app.shell.b import B\n"
        "\n"
        "class A:\n"
        "    def use(self, value: 'B') -> None:\n"
        "        return None\n"
    ),
    "shell/b.py": (
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    from app.core.a import A\n"
        "\n"
        "class B:\n"
        "    pass\n"
    ),
}


def test_type_checking_exempts_module_and_package_cycles_by_default(tmp_path: Path):
    scan_result = scan_sources(write_tree(tmp_path / "app", TYPE_ONLY_TREE))

    assert find_module_cycles(scan_result, prefix="app") == []
    assert find_package_cycles(scan_result, prefix="app") == []
    assert find_class_cycles(scan_result) == []

    # Counting the type-only edges discovers the cycle the exemption hides.
    assert find_module_cycles(
        scan_result, prefix="app", ignore_type_only=False
    ) == [["core.a", "shell.b", "core.a"]]
    assert find_package_cycles(
        scan_result, prefix="app", ignore_type_only=False
    ) == [["core", "shell", "core"]]


def test_report_architecture_defaults_to_exempting_type_only_edges(tmp_path: Path):
    scan_result = scan_sources(write_tree(tmp_path / "app", TYPE_ONLY_TREE))

    default_report = report_architecture(scan_result, prefix="app")
    assert [f for f in default_report["findings"] if "cycle" in f["category"]] == []

    strict_report = report_architecture(
        scan_result, prefix="app", ignore_type_only=False
    )
    categories = {f["category"] for f in strict_report["findings"]}
    assert {"module_cycle", "package_cycle"} <= categories


def test_real_runtime_cycle_is_still_detected(tmp_path: Path):
    root = write_tree(
        tmp_path / "app",
        {
            "__init__.py": "",
            "core/a.py": "from app.shell.b import B\n\nclass A:\n    pass\n",
            "shell/b.py": "from app.core.a import A\n\nclass B:\n    pass\n",
        },
    )
    scan_result = scan_sources(root)
    cycles = find_module_cycles(scan_result, prefix="app")
    assert cycles == [["core.a", "shell.b", "core.a"]]
    report = report_architecture(scan_result, prefix="app")
    assert not report["ok"]
    assert any("module cycle" in problem for problem in report["problems"])


# --------------------------------------------------------------------------- #
# B. Single-pass `arch check`.
# --------------------------------------------------------------------------- #


def test_check_reports_dependency_rule_across_all_edge_kinds(
    tmp_path: Path, project_env, capsys
):
    project_env(
        {
            "domain/logic.py": (
                "from app.adapters.repo import Repo\n\n"
                "class Logic:\n"
                "    def make(self) -> Repo:\n"
                "        return Repo()\n"
            ),
            "adapters/repo.py": "class Repo:\n    pass\n",
        },
        policy={"levels": [["domain"], ["adapters"]], "layer_rules": LAYER_RULES},
    )
    (Path(arch.paths.PROJECT) / "design" / "policy.json").write_text(
        json.dumps(
            {
                "prefix": "app",
                "levels": [["domain"], ["adapters"]],
                "layer_rules": LAYER_RULES,
            }
        ),
        encoding="utf-8",
    )
    capsys.readouterr()

    assert arch.main(["check"]) == 1
    output = capsys.readouterr().out
    assert "dependency rule: domain.logic -> adapters.repo (dependency)" in output
    assert "core depends on shell" in output

    # --json emits the machine-readable report and the same verdict.
    assert arch.main(["check", "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    categories = {finding["category"] for finding in payload["findings"]}
    assert {"dependency_rule", "core_to_shell"} <= categories
    assert payload["policy"]["check_cycles"] is True
    assert payload["policy"]["sdp_check"] is True


def test_check_flags_are_enabled_by_default(tmp_path: Path, project_env, capsys):
    """The defect: umlview defaulted check_cycles/sdp_check to False."""
    (project_env(
        {
            "core/a.py": "from app.shell.b import B\n\nclass A:\n    pass\n",
            "shell/b.py": "from app.core.a import A\n\nclass B:\n    pass\n",
        }
    ) / "design" / "policy.json").write_text(
        json.dumps({"prefix": "app", "levels": [["core"], ["shell"]]}),
        encoding="utf-8",
    )
    capsys.readouterr()

    assert arch.main(["check"]) == 1
    output = capsys.readouterr().out
    assert "module cycle:" in output
    assert "package cycle:" in output


def test_check_policy_can_opt_out_explicitly(tmp_path: Path, project_env, capsys):
    # Both modules are in the same layer, so no Dependency Rule violation hides
    # here: the cycle is the only defect, and check_cycles=False must hide it.
    (project_env(
        {
            "core/a.py": "from app.core.b import B\n\nclass A:\n    pass\n",
            "core/b.py": "from app.core.a import A\n\nclass B:\n    pass\n",
        }
    ) / "design" / "policy.json").write_text(
        json.dumps({"prefix": "app", "levels": [["core"]], "check_cycles": False}),
        encoding="utf-8",
    )
    capsys.readouterr()

    assert arch.main(["check"]) == 0
    assert "ok:" in capsys.readouterr().out


def test_check_enforces_forbid_foreign_and_strict_unranked(
    tmp_path: Path, project_env, capsys
):
    (project_env(
        {
            "domain/logic.py": "import fastapi\n\nclass Logic:\n    pass\n",
            "loose/extra.py": "class Extra:\n    pass\n",
        }
    ) / "design" / "policy.json").write_text(
        json.dumps(
            {
                "prefix": "app",
                "levels": [["domain"]],
                "strict_unranked": True,
                "forbid_foreign_in": {"domain": ["fastapi"]},
            }
        ),
        encoding="utf-8",
    )
    capsys.readouterr()

    assert arch.main(["check"]) == 1
    output = capsys.readouterr().out
    assert "forbidden foreign import in domain.logic: fastapi" in output
    assert "unranked module: loose.extra" in output


def test_check_exempts_type_only_edges_unless_asked(tmp_path: Path, project_env, capsys):
    project_env(
        {
            "core/a.py": TYPE_ONLY_TREE["core/a.py"],
            "shell/b.py": TYPE_ONLY_TREE["shell/b.py"],
        }
    )
    (Path(arch.paths.PROJECT) / "design" / "policy.json").write_text(
        json.dumps({"prefix": "app", "levels": [["core"], ["shell"]]}),
        encoding="utf-8",
    )
    capsys.readouterr()

    assert arch.main(["check"]) == 0
    capsys.readouterr()

    # --include-type-only counts the forward references as real edges.
    assert arch.main(["check", "--include-type-only"]) == 1
    assert "module cycle:" in capsys.readouterr().out


def test_check_ignore_type_only_alias_matches_include_type_only(
    tmp_path: Path, project_env, capsys
):
    project_env(
        {
            "core/a.py": TYPE_ONLY_TREE["core/a.py"],
            "shell/b.py": TYPE_ONLY_TREE["shell/b.py"],
        }
    )
    (Path(arch.paths.PROJECT) / "design" / "policy.json").write_text(
        json.dumps({"prefix": "app", "levels": [["core"], ["shell"]]}),
        encoding="utf-8",
    )
    capsys.readouterr()

    # Both spellings mean "count type-only edges"; neither silently no-ops.
    assert arch.main(["check", "--ignore-type-only"]) == 1
    alias_out = capsys.readouterr().out
    assert arch.main(["check", "--include-type-only"]) == 1
    canonical_out = capsys.readouterr().out
    assert alias_out == canonical_out


def test_check_json_summary_counts_and_cycles(tmp_path: Path, project_env, capsys):
    project_env(
        {
            "core/a.py": "from app.shell.b import B\n\nclass A:\n    pass\n",
            "shell/b.py": "from app.core.a import A\n\nclass B:\n    pass\n",
        }
    )
    (Path(arch.paths.PROJECT) / "design" / "policy.json").write_text(
        json.dumps({"prefix": "app", "levels": [["core"], ["shell"]]}),
        encoding="utf-8",
    )
    capsys.readouterr()

    assert arch.main(["check", "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["cycles"]["module"] == ["core.a -> shell.b -> core.a"]
    assert payload["cycles"]["package"] == ["core -> shell -> core"]
    assert payload["summary"]["error_count"] == len(payload["problems"])
    assert payload["summary"]["modules"] == 2
    assert payload["policy"]["path"].endswith("policy.json")


def test_check_clean_project_exits_zero(tmp_path: Path, project_env, capsys):
    project_env(
        {
            "domain/logic.py": "class Logic:\n    pass\n",
            "adapters/repo.py": (
                "from app.domain.logic import Logic\n\nclass Repo:\n    pass\n"
            ),
        },
        policy={"levels": [["domain"], ["adapters"]], "layer_rules": LAYER_RULES},
    )
    capsys.readouterr()

    assert arch.main(["check"]) == 0
    output = capsys.readouterr().out
    assert "ok:" in output
    assert "0 violations" in output


def test_check_metrics_flag_prints_the_table(tmp_path: Path, project_env, capsys):
    project_env(
        {
            "domain/logic.py": "class Logic:\n    pass\n",
            "adapters/repo.py": (
                "from app.domain.logic import Logic\n\nclass Repo:\n    pass\n"
            ),
        },
        policy={"levels": [["domain"], ["adapters"]], "layer_rules": LAYER_RULES},
    )
    capsys.readouterr()

    assert arch.main(["check", "--metrics"]) == 0
    output = capsys.readouterr().out
    assert "Ca" in output and "Ce" in output
    # Both segments are covered by the rules, so nothing is unclassified here.
    assert "unclassified" not in output

    assert arch.main(["check", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert "packages" in payload["metrics"]
    isolated = [
        name
        for name, pkg in payload["metrics"]["packages"].items()
        if pkg["ca"] == 0 and pkg["ce"] == 0
    ]
    for name in isolated:
        assert payload["metrics"]["packages"][name]["instability"] is None


def test_check_validates_docs_and_runtime(tmp_path: Path, project_env, capsys):
    project_env(
        {"domain/logic.py": "class Logic:\n    pass\n"},
        runtime={
            "canvas": [100, 100],
            "zones": [],
            "nodes": [
                {
                    "id": "domain",
                    "tone": "entry",
                    "label": "Domain",
                    "package": "domain",
                    "x": 0,
                    "y": 0,
                    "w": 10,
                    "h": 10,
                    "sub": "domain",
                    "note": "",
                }
            ],
            "edges": [],
        },
        docs=False,
    )
    capsys.readouterr()
    assert arch.main(["check"]) == 0
    capsys.readouterr()

    # A runtime edge to an unknown node is a violation the single pass catches.
    runtime_path = Path(arch.paths.PROJECT) / "design" / "runtime.json"
    data = json.loads(runtime_path.read_text(encoding="utf-8"))
    data["edges"] = [{"from": "domain", "to": "ghost", "kind": "calls"}]
    runtime_path.write_text(json.dumps(data), encoding="utf-8")

    assert arch.main(["check"]) == 1
    assert "edge to unknown node ghost" in capsys.readouterr().out


def test_check_resolves_source_root_from_swarm_workdir(
    tmp_path: Path, project_env, monkeypatch, capsys
):
    """A worktree check must read the worktree, never the main checkout."""
    project = project_env({"domain/logic.py": "class Logic:\n    pass\n"})
    # Main checkout is clean...
    assert arch.main(["check"]) == 0
    capsys.readouterr()

    # ... and the worktree has the dirty copy of the same module.
    workdir = tmp_path / "wt"
    write_tree(
        workdir / "app",
        {
            "__init__.py": "",
            "domain/logic.py": (
                "from app.adapters.repo import Repo\n\nclass Logic:\n    pass\n"
            ),
            "adapters/repo.py": "class Repo:\n    pass\n",
        },
    )
    (workdir / "design").mkdir(parents=True, exist_ok=True)
    (workdir / "design" / "policy.json").write_text(
        json.dumps(
            {
                "prefix": "app",
                "levels": [["domain"], ["adapters"]],
                "layer_rules": LAYER_RULES,
            }
        ),
        encoding="utf-8",
    )
    (workdir / "design" / "overlay.json").write_text(
        json.dumps({"nodes": [], "edges": [], "annotations": {}}), encoding="utf-8"
    )
    monkeypatch.setenv("SWARM_WORKDIR", str(workdir))

    assert arch._source_roots() == [(workdir / "app").resolve()]
    assert arch._pipeline_root() == (workdir / "app").resolve()
    assert arch._policy_path() == (workdir / "design" / "policy.json").resolve()

    assert arch.main(["check"]) == 1
    capsys.readouterr()
    assert arch.main(["check", "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["workdir"] == str(workdir.resolve())
    assert any("dependency rule" in p for p in payload["problems"])
    # The worktree's policy and source roots were read, not the main checkout's.
    assert payload["policy"]["path"].startswith(str(workdir.resolve()))
    assert payload["source_roots"] == [str((workdir / "app").resolve())]
    assert payload["class_root"] == str((workdir / "app").resolve())
    assert str(project) not in json.dumps(payload["source_roots"])
    assert str(project) not in payload["policy"]["path"]


def test_check_ignores_a_stale_swarm_workdir(
    tmp_path: Path, project_env, monkeypatch, capsys
):
    project_env({"domain/logic.py": "class Logic:\n    pass\n"})
    monkeypatch.setenv("SWARM_WORKDIR", str(tmp_path / "does-not-exist"))
    capsys.readouterr()
    assert arch.main(["check"]) == 0
    assert "ok:" in capsys.readouterr().out


def test_check_without_source_roots_exits_two(
    tmp_path: Path, project_env, monkeypatch, capsys
):
    project_env({"domain/logic.py": "class Logic:\n    pass\n"})
    monkeypatch.setattr(arch.paths, "PROJECT", tmp_path / "gone")
    monkeypatch.setattr(arch.paths, "APP", tmp_path / "gone" / "app")
    monkeypatch.setattr(arch.paths, "SOURCE_ROOTS", [tmp_path / "gone" / "app"])
    capsys.readouterr()

    assert arch.main(["check"]) == 2
    assert "no source roots" in capsys.readouterr().err

    assert arch.main(["check", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["ok"] is False


def test_check_reads_policy_from_configured_policy_file(
    tmp_path: Path, project_env, monkeypatch, capsys
):
    """The new per-project `policy_file` key wins over <design_root>/policy.json."""
    project = project_env({"domain/logic.py": "class Logic:\n    pass\n"})
    nested = project / "config"
    nested.mkdir()
    (nested / "arch-policy.json").write_text(
        json.dumps(
            {
                "prefix": "app",
                "levels": [["domain"], ["adapters"]],
                "layer_rules": LAYER_RULES,
            }
        ),
        encoding="utf-8",
    )
    write_tree(
        project / "app",
        {
            "adapters/repo.py": "class Repo:\n    pass\n",
            "domain/bad.py": "from app.adapters.repo import Repo\n",
        },
    )
    monkeypatch.setattr(arch.paths, "POLICY", nested / "arch-policy.json")
    capsys.readouterr()

    assert arch.main(["check"]) == 1
    assert "dependency rule" in capsys.readouterr().out


def test_check_reports_unreadable_policy_without_a_traceback(
    tmp_path: Path, project_env, monkeypatch, capsys
):
    project = project_env({"domain/logic.py": "class Logic:\n    pass\n"})
    broken = project / "design" / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(arch.paths, "POLICY", broken)
    capsys.readouterr()

    # Unreadable policy degrades to "no policy" with a clean stderr message.
    assert arch.main(["check"]) == 0
    captured = capsys.readouterr()
    assert "cannot read policy" in captured.err


def test_check_help_exits_zero():
    with pytest.raises(SystemExit) as exit_info:
        arch.main(["check", "--help"])
    assert exit_info.value.code == 0


def test_check_does_not_import_or_shell_out_to_umlview():
    source = (PACK / "tools" / "design" / "arch.py").read_text(encoding="utf-8")
    lowered = source.lower()
    assert "umlview" not in lowered
    assert "model.json" not in lowered
    assert "viewer.html" not in lowered
    assert "subprocess" not in lowered


def test_arch_metrics_reports_layer_rules_in_json(tmp_path: Path, project_env, capsys):
    project_env(
        {"domain/logic.py": "class Logic:\n    pass\n"},
        extra={"layer_rules": LAYER_RULES},
    )
    capsys.readouterr()
    assert arch.main(["metrics", "--group-by", "layer", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert "core" in payload["packages"]


def test_arch_cli_metrics_table_holds_na_for_an_isolated_project(
    tmp_path: Path, project_env, capsys
):
    project_env({"alone/thing.py": "class Thing:\n    pass\n"})
    capsys.readouterr()
    assert arch.main(["metrics", "--group-by", "package"]) == 0
    output = capsys.readouterr().out
    assert "N/A" in output
    assert "None" not in output


@pytest.mark.parametrize(
    "flag", ["--help", "check"]
)
def test_arch_cli_help_surface_is_stable(flag: str):
    result = subprocess.run(
        [sys.executable, str(PACK / "tools" / "design" / "arch.py"), flag, "--help"],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PACK_PROJECT": "deepstream"},
    )
    assert result.returncode == 0, result.stderr
    assert "usage:" in result.stdout
