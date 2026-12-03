"""Contract tests for the unified Uncle Bob architecture core, metrics, and bugfixes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[2]
if str(PACK) not in sys.path:
    sys.path.insert(0, str(PACK))
if str(PACK / "tools" / "design") not in sys.path:
    sys.path.insert(0, str(PACK / "tools" / "design"))
if str(PACK / "tests") not in sys.path:
    sys.path.insert(0, str(PACK / "tests"))
if str(PACK / "tools" / "umlview") not in sys.path:
    sys.path.insert(0, str(PACK / "tools" / "umlview"))

from conftest import import_arch

arch = import_arch()
import class_model
import metrics as uml_metrics
import overlay
import policy as uml_policy
import runtime_view
import scan as uml_scan
from model import Edge, Model, Node, Op

from tools.arch.metrics import (
    format_metrics_table,
    module_metrics,
    package_metrics,
)
from tools.arch.scan import scan_class_packages, scan_sources
from tools.arch.validate import (
    check_class_layers,
    check_dependency_rule,
    check_forbid_foreign,
    check_unranked,
    find_cycles,
    format_cycle,
    tarjan_scc,
    validate_architecture,
)


def _write_tree(base: Path, files: dict[str, str]) -> Path:
    for rel, content in files.items():
        target = base / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return base


def test_init_reexports_and_direct_imports_are_resolved(tmp_path: Path):
    root = _write_tree(
        tmp_path / "app",
        {
            "__init__.py": "",
            "core/__init__.py": (
                "from .models import Item\n"
                "from .helper import build_item\n"
                "__all__ = ['Item', 'build_item']\n"
            ),
            "core/models.py": "class Item:\n    pass\n",
            "core/helper.py": "from .models import Item\n\ndef build_item() -> Item:\n    return Item()\n",
            "pkg/__init__.py": "from app.core import Item\n",
            "caller.py": (
                "from app.pkg import Item\n"
                "from app import core\n\n"
                "def run():\n"
                "    return core.build_item()\n"
            ),
        },
    )
    res = scan_sources(root)
    mod_pairs = {(e.src, e.dst) for e in res.module_edges if not e.foreign}

    assert ("app.caller", "app.core.models") in mod_pairs
    assert ("app.caller", "app.core.helper") in mod_pairs
    assert ("app.pkg.__init__", "app.core.models") in mod_pairs
    assert ("app.core.__init__", "app.core.models") in mod_pairs
    assert ("app.core.__init__", "app.core.helper") in mod_pairs


def test_async_def_aliases_qualified_calls_generics_and_module_funcs(tmp_path: Path):
    root = _write_tree(
        tmp_path / "pkg",
        {
            "__init__.py": "",
            "types.py": ("class Token:\n    pass\n\nclass Payload:\n    pass\n"),
            "service.py": (
                "import pkg.types as tmod\n"
                "from pkg.types import Token as Tok\n\n"
                "async def fetch_all(items: list[Tok]) -> tmod.Payload | None:\n"
                "    return tmod.Payload()\n\n"
                "class AsyncWorker:\n"
                "    def __init__(self, tokens: list[Tok]) -> None:\n"
                "        self.tokens = tokens\n"
                "        self.payload = tmod.Payload()\n\n"
                "    async def process(self, extra: tmod.Payload | None) -> list[Tok]:\n"
                "        return self.tokens\n"
            ),
        },
    )
    res = scan_sources(root)
    worker = res.classes["pkg.service.AsyncWorker"]
    assert worker.methods == ["process"]
    assert worker.method_sigs["process"].is_async is True
    assert "fetch_all" in res.modules["pkg.service"].functions

    edges = {(e.src, e.dst, e.kind) for e in res.class_edges}
    assert ("pkg.service.AsyncWorker", "pkg.types.Payload", "composition") in edges
    assert ("pkg.service.AsyncWorker", "pkg.types.Token", "aggregation") in edges


def test_structural_protocol_matching_uses_signatures_not_name_suffix(tmp_path: Path):
    root = _write_tree(
        tmp_path / "svc",
        {
            "__init__.py": "",
            "ports.py": (
                "from typing import Protocol\n\n"
                "class ClockWriter(Protocol):\n"
                "    async def set_epoch_ms(self, epoch_ms: int) -> None: ...\n"
            ),
            "impls.py": (
                "class SystemClock:\n"
                "    async def set_epoch_ms(self, epoch_ms: int) -> None:\n"
                "        return None\n\n"
                "class SyncWrongClock:\n"
                "    def set_epoch_ms(self, epoch_ms: int) -> None:\n"
                "        return None\n\n"
                "class BadArityClock:\n"
                "    async def set_epoch_ms(self) -> None:\n"
                "        return None\n\n"
                "class BadTypeClock:\n"
                "    async def set_epoch_ms(self, epoch_ms: str) -> None:\n"
                "        return None\n"
            ),
        },
    )
    res = scan_sources(root)
    implements = {(e.src, e.dst) for e in res.class_edges if e.kind == "implements"}
    assert ("svc.impls.SystemClock", "svc.ports.ClockWriter") in implements
    assert ("svc.impls.SyncWrongClock", "svc.ports.ClockWriter") not in implements
    assert ("svc.impls.BadArityClock", "svc.ports.ClockWriter") not in implements
    assert ("svc.impls.BadTypeClock", "svc.ports.ClockWriter") not in implements


def test_type_only_and_lazy_edge_tags(tmp_path: Path):
    root = _write_tree(
        tmp_path / "app",
        {
            "__init__.py": "",
            "a.py": (
                "from __future__ import annotations\n"
                "from typing import TYPE_CHECKING\n"
                "if TYPE_CHECKING:\n"
                "    from .b import B\n\n"
                "class A:\n"
                "    def use(self, b: B) -> None:\n"
                "        pass\n\n"
                "def lazy_user():\n"
                "    from .c import C\n"
                "    return C()\n"
            ),
            "b.py": "from .a import A\nclass B:\n    def make(self) -> A:\n        return A()\n",
            "c.py": "class C:\n    pass\n",
        },
    )
    res = scan_sources(root)
    mod_edges = {(e.src, e.dst): e for e in res.module_edges if not e.foreign}
    assert mod_edges[("app.a", "app.b")].type_only is True
    assert mod_edges[("app.a", "app.b")].lazy is False
    assert mod_edges[("app.a", "app.c")].type_only is False
    assert mod_edges[("app.a", "app.c")].lazy is True
    assert mod_edges[("app.b", "app.a")].type_only is False

    # Type-only class cycle exists when ignore_type_only=False, disappears when True.
    assert (
        len(find_cycles(res.class_edges, nodes=res.classes, ignore_type_only=False))
        == 1
    )
    assert find_cycles(res.class_edges, nodes=res.classes, ignore_type_only=True) == []


def test_robert_c_martin_metrics_zones_and_sdp(tmp_path: Path):
    root = _write_tree(
        tmp_path / "sys",
        {
            "__init__.py": "",
            "domain/port.py": (
                "from typing import Protocol\n"
                "class Repo(Protocol):\n"
                "    def get(self, key: str) -> str: ...\n"
            ),
            "domain/entity.py": "class Entity:\n    pass\n",
            "core_pain/concrete.py": "class ConcreteTool:\n    pass\n",
            "middle/service.py": (
                "from sys.domain.entity import Entity\n"
                "from sys.core_pain.concrete import ConcreteTool\n"
                "from sys.adapters.repo import SqlRepo\n"
                "class Service:\n    pass\n"
            ),
            "adapters/repo.py": (
                "from sys.domain.port import Repo\n"
                "class SqlRepo:\n"
                "    def get(self, key: str) -> str:\n"
                "        return key\n"
            ),
            "unused/iface.py": (
                "from typing import Protocol\n"
                "from sys.adapters.repo import SqlRepo\n"
                "class UnusedPort(Protocol):\n"
                "    def ping(self) -> None: ...\n"
            ),
            "isolated/alone.py": "class Alone:\n    pass\n",
        },
    )
    res = scan_sources(root)
    report = package_metrics(res, prefix="sys")
    pkgs = report["packages"]

    # Isolated package: Ca=0, Ce=0 -> I=0.0
    assert pkgs["isolated"]["ca"] == 0
    assert pkgs["isolated"]["ce"] == 0
    assert pkgs["isolated"]["instability"] == 0.0

    # domain: 2 incoming (middle, adapters), 0 outgoing -> I=0.0, Na=1, Nc=2 -> A=0.5, D=0.5
    assert pkgs["domain"]["ca"] == 2
    assert pkgs["domain"]["ce"] == 0
    assert pkgs["domain"]["instability"] == 0.0
    assert pkgs["domain"]["abstractness"] == 0.5
    assert pkgs["domain"]["distance"] == 0.5

    # core_pain: A=0.0, I=0.0 -> zone of pain
    assert pkgs["core_pain"]["zone"] == "pain"

    # unused: Ca=0, Ce=1 -> I=1.0, Na=1, Nc=1 -> A=1.0 -> zone of uselessness
    assert pkgs["unused"]["instability"] == 1.0
    assert pkgs["unused"]["abstractness"] == 1.0
    assert pkgs["unused"]["zone"] == "uselessness"

    # SDP: middle (Ca=0, Ce=3? wait: adapters depends on domain, unused depends on adapters)
    # Check module_metrics works too.
    mod_rep = module_metrics(res, prefix="sys")
    assert "domain.entity" in mod_rep["packages"]
    assert "Package" in format_metrics_table(report)


def test_sdp_violation_and_dependency_rule_all_edge_kinds(tmp_path: Path):
    root = _write_tree(
        tmp_path / "app",
        {
            "__init__.py": "",
            "stable/a.py": "from app.unstable.b import B\nclass A:\n    pass\n",
            "unstable/b.py": "from app.leaf.c import C\nclass B:\n    pass\n",
            "leaf/c.py": "class C:\n    pass\n",
            "caller/x.py": "from app.stable.a import A\nclass X:\n    pass\n",
            "caller/y.py": "from app.stable.a import A\nclass Y:\n    pass\n",
        },
    )
    res = scan_sources(root)
    report = package_metrics(res, prefix="app")
    # stable has Ca=2 (caller.x, caller.y), Ce=1 (unstable.b) -> I=0.3333
    # unstable has Ca=1 (stable.a), Ce=1 (leaf.c) -> I=0.5
    # stable -> unstable violates SDP (0.3333 < 0.5)!
    assert any(
        v["from"] == "stable" and v["to"] == "unstable"
        for v in report["sdp_violations"]
    )

    # Dependency rule applies to ALL edge kinds (no exemption for association/implements).
    edges = [
        Edge(src="inner.a", dst="outer.b", kind="association"),
        Edge(src="inner.a", dst="outer.c", kind="implements"),
    ]
    viols = check_dependency_rule(edges, [["inner"], ["outer"]])
    assert len(viols) == 2

    # Policy.validate with all_kinds=True catches non-dependency edges; default preserves selftest.
    nodes = [Node(id=n, ns=n, name=n) for n in ("inner.a", "outer.b", "outer.c")]
    assert (
        len(uml_policy.validate(nodes, edges, [["inner"], ["outer"]], all_kinds=True))
        == 2
    )


def test_cross_subsystem_core_to_shell_and_tarjan_adp_with_dependency(tmp_path: Path):
    root = _write_tree(
        tmp_path / "pipe",
        {
            "sub_a/core/a.py": "from sub_b.shell.b import B\nclass A:\n    def f(self, b: B):\n        pass\n",
            "sub_b/shell/b.py": "class B:\n    pass\n",
        },
    )
    res = scan_sources(root)
    problems = check_class_layers(res.classes, res.class_edges)
    assert any("core depends on shell" in p for p in problems)

    # Tarjan SCC finds dependency cycle when include_dependency=True
    cyc_edges = [
        ("A", "B", "dependency"),
        ("B", "C", "dependency"),
        ("C", "A", "dependency"),
    ]
    sccs = tarjan_scc(["A", "B", "C"], [(s, d) for s, d, _ in cyc_edges])
    assert sccs == [["A", "B", "C"]]
    cycles = find_cycles(cyc_edges, nodes=["A", "B", "C"], include_dependency=True)
    assert [format_cycle(c) for c in cycles] == ["A -> B -> C -> A"]


def test_policy_additive_fields_and_write_preserves_hierarchical(tmp_path: Path):
    root = _write_tree(
        tmp_path / "app",
        {
            "__init__.py": "",
            "domain/logic.py": "import fastapi\nclass Logic:\n    pass\n",
            "loose/extra.py": "class Extra:\n    pass\n",
        },
    )
    res = scan_sources(root)
    problems = validate_architecture(
        res,
        levels=[["domain"]],
        prefix="app",
        strict_unranked=True,
        forbid_foreign_in={"domain": ["fastapi"]},
        check_cycles=True,
    )
    assert any("unranked module: loose.extra" in p for p in problems)
    assert any(
        "forbidden foreign import in domain.logic: fastapi" in p for p in problems
    )
    assert check_unranked(res.modules, [["domain"]], prefix="app") == ["loose.extra"]
    assert check_forbid_foreign(res, {"domain": ["fastapi"]}, prefix="app")

    pol_path = tmp_path / "policy.json"
    pol = uml_policy.Policy(
        title="demo",
        hierarchical=True,
        strict_unranked=True,
        forbid_foreign_in={"domain": ["fastapi"]},
        check_cycles=True,
        sdp_check=True,
    )
    pol.write(pol_path)
    reloaded = uml_policy.Policy.read(pol_path)
    assert reloaded.hierarchical is True
    assert reloaded.strict_unranked is True
    assert reloaded.forbid_foreign_in == {"domain": ["fastapi"]}
    assert reloaded.check_cycles is True
    assert reloaded.sdp_check is True


def test_design_bugfixes_remove_edge_docs_multispec_runtime_zones_and_overlay(
    tmp_path: Path, monkeypatch, capsys
):
    # 1. arch classes remove edge SRC DST
    design_file = tmp_path / "design.json"
    monkeypatch.setattr(arch.paths, "DESIGN", design_file)
    assert arch.main(["classes", "add", "edge", "pkg.A", "pkg.B"]) == 0
    assert arch.main(["classes", "remove", "edge", "pkg.A", "pkg.B"]) == 0
    assert json.loads(design_file.read_text())["edges"] == []

    # 2. _code_edges 2-tuple mismatch fix catches stale overlay edge in diff/validate
    rows = overlay.diff(
        {"pkg.A", "pkg.B"},
        {("pkg.A", "pkg.B")},
        {
            "nodes": [],
            "edges": [{"from": "pkg.A", "to": "pkg.B", "kind": "dependency"}],
            "annotations": {},
        },
    )
    assert any("stale overlay edge" in r for r in rows)

    # 3. docs validate multi-spec shared subsystem + word-boundary check
    monkeypatch.setattr(arch, "SPECS", {"s1.md": "sub", "s2.md": "sub"})
    spec_dir = tmp_path / "specs"
    spec_dir.mkdir()
    template = (
        "# spec\n\n## Responsibility\nx\n\n## Structure\nx\n\n"
        "## Classes\n| Class | Role |\n|---|---|\n{row}\n\n"
        "## Flow\nx\n\n## Design rules\nx\n\n## Rejected\nx\n"
    )
    (spec_dir / "s1.md").write_text(
        template.format(row="| `MessagePort` | outer |"), encoding="utf-8"
    )
    (spec_dir / "s2.md").write_text(
        template.format(row="| `SecondOne` | second |"), encoding="utf-8"
    )

    model = {
        "sub.core.port.Port": (
            "sub",
            class_model.ClassInfo(name="Port", module="sub/core/port", group="core"),
        ),
        "sub.core.msg.MessagePort": (
            "sub",
            class_model.ClassInfo(
                name="MessagePort", module="sub/core/msg", group="core"
            ),
        ),
        "sub.core.two.SecondOne": (
            "sub",
            class_model.ClassInfo(
                name="SecondOne", module="sub/core/two", group="core"
            ),
        ),
    }
    problems = arch.docs_problems(spec_dir, model)
    # `Port` is NOT covered by `MessagePort` (word boundary), while `SecondOne` from s2.md IS covered!
    assert len(problems) == 1
    assert "Port" in problems[0]
    assert "SecondOne" not in problems[0]

    # 4. runtime_view left/right zone anchors + updated footer
    rt = {
        "title": "rt",
        "canvas": [300, 200],
        "zones": [{"id": "z1", "x": 10, "y": 10, "w": 100, "h": 80, "label": "Z"}],
        "nodes": [
            {
                "id": "n1",
                "x": 180,
                "y": 20,
                "w": 80,
                "h": 40,
                "label": "N1",
                "sub": "",
                "note": None,
                "tone": "entry",
            }
        ],
        "edges": [
            {
                "from": "z1",
                "side": "right",
                "to": "n1",
                "to_side": "left",
                "kind": "solid",
                "label": "e",
                "dx": 0,
                "dy": 0,
            }
        ],
    }
    rt_path = tmp_path / "runtime.json"
    rt_out = tmp_path / "ARCHITECTURE.html"
    rt_path.write_text(json.dumps(rt), encoding="utf-8")
    runtime_view.render(rt_path, rt_out, project="demo")
    html = rt_out.read_text(encoding="utf-8")
    assert "design/runtime.json" in html
    assert "architecture/&lt;project&gt;" not in html


def test_umlview_bugfixes_merge_edges_orphan_foreign_and_metrics_namespaces(
    tmp_path: Path,
):
    # 1. _merge_edges does not stamp violating=True unconditionally
    merged = uml_scan._merge_edges([Edge(src="a", dst="b", kind="dependency")])
    assert merged[0].violating is False

    # 2. empty policy.foreign links foreign nodes instead of leaving orphans
    root = _write_tree(
        tmp_path / "app",
        {
            "__init__.py": "",
            "mod.py": "import json\n\ndef f():\n    return json.dumps({})\n",
        },
    )
    pol = uml_policy.Policy(title="t", root="app", foreign=[])
    model = uml_scan.scan(root, pol)
    assert "json" in model.foreign
    assert any(e.src == "app.mod" and e.dst == "json" for e in model.edges)

    # 3. metrics.py matches both Phase 1B relative namespaces and legacy dotted namespaces
    crap_edn = tmp_path / "crap.edn"
    crap_edn.write_text(
        "{:entries ["
        '  {:name "do_a", :namespace "app.mod.Worker", :complexity 2, :coverage 100.0, :crap 2.0}'
        '  {:name "do_b", :namespace ".home.user.proj.app.mod.Worker", :complexity 3, :coverage 100.0, :crap 3.0}'
        "]}\n",
        encoding="utf-8",
    )
    m = Model(
        title="t",
        prefix="",
        nodes=[
            Node(
                id="app.mod",
                ns="app.mod",
                name="mod",
                ops=[Op(name="Worker.do_a"), Op(name="Worker.do_b")],
            )
        ],
    )
    matched = uml_metrics.attach(m, crap_edn, "app")
    assert matched == 2
    assert m.nodes[0].ops[0].crap == 2.0
    assert m.nodes[0].ops[1].crap == 3.0


def test_umlview_cli_live_validate_cached_and_metrics_subcommand(tmp_path: Path):
    proj = tmp_path / "proj"
    _write_tree(
        proj / "app",
        {
            "__init__.py": "",
            "inner/a.py": "from app.outer.b import B\nclass A:\n    pass\n",
            "outer/b.py": "class B:\n    pass\n",
        },
    )
    pol_path = proj / "policy.json"
    pol_path.write_text(
        json.dumps(
            {
                "title": "app",
                "root": "app",
                "prefix": "app",
                "levels": [["inner"], ["outer"]],
                "foreign": [],
            }
        ),
        encoding="utf-8",
    )
    cfg_path = tmp_path / "pack.json"
    cfg_path.write_text(
        json.dumps(
            {
                "selector_env": "PACK_PROJECT",
                "default_project": "demo",
                "projects": {
                    "demo": {
                        "project_root": str(proj),
                        "source_roots": ["app"],
                        "umlview": {
                            "policy": "policy.json",
                            "out": str(tmp_path / "out"),
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["SWARM_CONFIG"] = str(cfg_path)
    env.pop("PACK_PROJECT", None)

    # Live validate catches inner -> outer WITHOUT running `scan` first!
    res = subprocess.run(
        [sys.executable, str(PACK / "tools" / "umlview"), "validate"],
        cwd=PACK,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert res.returncode == 1
    assert "VIOLATION inner.a -> outer.b" in res.stdout

    # umlview metrics works and prints Ca/Ce/I/A/D table
    res_m = subprocess.run(
        [sys.executable, str(PACK / "tools" / "umlview"), "metrics"],
        cwd=PACK,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert res_m.returncode == 0, res_m.stderr
    assert "inner" in res_m.stdout and "outer" in res_m.stdout
    assert "Ca" in res_m.stdout and "Ce" in res_m.stdout

    # --cached requires model.json
    res_cached = subprocess.run(
        [sys.executable, str(PACK / "tools" / "umlview"), "validate", "--cached"],
        cwd=PACK,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert res_cached.returncode != 0


def test_class_model_scan_qualified_prevents_bare_name_collision(tmp_path: Path):
    root = _write_tree(
        tmp_path / "sub",
        {
            "a/mod.py": "class Hold:\n    pass\n",
            "b/mod.py": "class Hold:\n    pass\n",
        },
    )
    classes, edges = scan_class_packages(root, ("a", "b"))
    assert "a.mod.Hold" in classes
    assert "b.mod.Hold" in classes
    assert edges == []


def test_arch_metrics_zones_grouping_and_table_formatting(tmp_path: Path):
    from tools.arch.metrics import format_metrics_table, module_metrics, strip_prefix

    assert strip_prefix("app.__init__", "app") == "app.__init__"
    assert strip_prefix("other.mod", "app") == "other.mod"
    assert format_metrics_table({"packages": {}}) == "(no packages)"

    # Build a project exercising Zone of Pain (concrete core with incoming dep, Ca>0, Ce=0, A=0, I=0),
    # Zone of Uselessness (abstract leaf depending on pain, A=1, I=1), and SDP violation.
    root = _write_tree(
        tmp_path / "app",
        {
            "__init__.py": "",
            "pain/concrete.py": "class Concrete:\n    pass\n",
            "shell/useless.py": (
                "from typing import Protocol\n"
                "from app.pain.concrete import Concrete\n"
                "class AbstractOnly(Protocol):\n"
                "    def run(self, c: Concrete) -> None: ...\n"
            ),
            "core/facade.py": (
                "from app.pain.concrete import Concrete\n"
                "class Facade:\n"
                "    def use(self) -> Concrete:\n"
                "        return Concrete()\n"
            ),
        },
    )
    res = scan_sources(root)
    rep_sub = package_metrics(
        res,
        prefix="app",
        group_by="subsystem",
        subsystems=[
            {"label": "PainSub", "packages": ["pain"]},
            ("2", "ShellSub", ["shell"]),
        ],
    )
    assert rep_sub["packages"]["PainSub"]["zone"] == "pain"
    assert rep_sub["packages"]["ShellSub"]["zone"] == "uselessness"
    assert rep_sub["summary"]["pain_count"] == 1
    assert rep_sub["summary"]["uselessness_count"] == 1

    # SDP violation: core/facade (Ca=0, Ce=1 -> I=1.0) vs pain (Ca=2, Ce=0 -> I=0.0)
    # Also test package/layer/explicit groups and module_metrics
    rep_layer = package_metrics(res, prefix="app", group_by="layer")
    assert set(rep_layer["packages"]) == {"core", "shell"}
    rep_pkg = package_metrics(res, prefix="app", group_by="package")
    assert "pain" in rep_pkg["packages"]
    rep_groups = package_metrics(
        res,
        groups={"stable": ["app.core.facade"], "unstable": ["app.shell.useless"]},
    )
    assert "stable" in rep_groups["packages"]
    rep_mod = module_metrics(res, prefix="app")
    assert "pain.concrete" in rep_mod["packages"]

    # Force an SDP violation (stable -> unstable) via synthetic edges in validate_architecture
    sdp_root = _write_tree(
        tmp_path / "sdp_app",
        {
            "__init__.py": "",
            "stable/a.py": "from sdp_app.unstable.b import B\nclass A:\n    pass\n",
            "unstable/b.py": "from sdp_app.leaf.c import C\nclass B:\n    pass\n",
            "leaf/c.py": "class C:\n    pass\n",
            "other1/d.py": "from sdp_app.stable.a import A\n",
            "other2/e.py": "from sdp_app.stable.a import A\n",
        },
    )
    sdp_res = scan_sources(sdp_root)
    sdp_rep = package_metrics(sdp_res, prefix="sdp_app")
    assert sdp_rep["sdp_violations"]
    table = format_metrics_table(sdp_rep)
    assert "SDP: stable" in table


def test_arch_validate_cycles_unranked_and_forbid_foreign_variants(tmp_path: Path):
    # Direct tarjan_scc with self-loop & unseen edge endpoints, find_cycles tuple/object variants
    assert tarjan_scc(["a"], [("a", "a"), ("x", "y"), ("y", "x")]) == [
        ["a"],
        ["x", "y"],
    ]

    class ObjEdge:
        def __init__(self, src, dst, kind="dependency", type_only=False):
            self.src = src
            self.dst = dst
            self.kind = kind
            self.type_only = type_only

    assert find_cycles(
        [("a", "b"), ("b", "a"), ("c", "d", "dependency")],
        include_dependency=False,
    ) == [["a", "b", "a"]]
    assert (
        find_cycles(
            [ObjEdge("a", "b", type_only=True), ObjEdge("b", "a")],
            ignore_type_only=True,
        )
        == []
    )
    assert (
        find_cycles(
            [ObjEdge("a", "b", kind="dependency"), ObjEdge("b", "a", kind="inherits")],
            include_dependency=False,
        )
        == []
    )

    # check_dependency_rule & check_class_layers variants
    assert check_dependency_rule(
        [("core.a", "shell.b"), ObjEdge("core.c", "shell.d", "calls", type_only=True)],
        [["core"], ["shell"]],
        ignore_type_only=True,
    ) == [("core.a", "shell.b", "dependency")]

    root = _write_tree(
        tmp_path / "arch_proj",
        {
            "__init__.py": "",
            "core/a.py": (
                "from typing import TYPE_CHECKING\n"
                "import sqlite3\n"
                "from arch_proj.shell.b import B\n"
                "if TYPE_CHECKING:\n"
                "    import subprocess\n"
                "class A:\n"
                "    pass\n"
            ),
            "shell/b.py": "from arch_proj.core.a import A\nclass B:\n    pass\n",
            "extra/c.py": "class C:\n    pass\n",
        },
    )
    res = scan_sources(root)
    assert check_unranked(res.modules, [["core"], ["shell"]], prefix="arch_proj") == [
        "extra.c"
    ]
    assert check_forbid_foreign(
        res,
        {"core/a.py": ["sqlite3", "subprocess"]},
        prefix="arch_proj",
        ignore_type_only=True,
    ) == ["forbidden foreign import in core.a: sqlite3 (rule: core/a.py)"]
    assert check_class_layers(
        res.classes, [("arch_proj.core.a.A", "arch_proj.shell.b.B", "uses")]
    ) == ["core depends on shell: arch_proj.core.a.A -> arch_proj.shell.b.B (uses)"]

    problems = validate_architecture(
        res,
        levels=[["core"], ["shell"]],
        prefix="arch_proj",
        strict_unranked=True,
        forbid_foreign_in={"core": ["sqlite3"]},
        check_cycles=True,
        sdp_check=True,
    )
    assert any("dependency rule: core.a -> shell.b" in p for p in problems)
    assert any("unranked module: extra.c" in p for p in problems)
    assert any("forbidden foreign import" in p for p in problems)
    assert any("module cycle:" in p for p in problems)
    assert any("package cycle:" in p for p in problems)


def test_umlview_model_metrics_and_scan_branches(tmp_path: Path):
    import pytest
    from model import (
        Document,
        Package,
        Summary,
        combined_grade,
        crap_grade,
        grade,
        mutation_grade,
        mutation_ratio,
        validate_model,
    )

    # Empty scan dir raises FileNotFoundError
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    with pytest.raises(FileNotFoundError):
        uml_scan.scan(empty_dir, uml_policy.Policy(title="e", root="empty"))

    # _module_name & _resolve_relative & _collapse & omit_edges
    assert uml_scan._module_name("pkg", Path("__init__.py")) == "pkg"
    assert uml_scan._resolve_relative("pkg.sub.mod", 2, "other") == "pkg.sub.other"
    assert uml_scan._resolve_relative("pkg.sub.mod", 2, None) == "pkg.sub"
    assert uml_scan._collapse({"urllib.request", "json"}, ["urllib"]) == ["urllib"]

    src_root = _write_tree(
        tmp_path / "src",
        {
            "__init__.py": "def init_fn():\n    return 1\n",
            "mod.py": (
                "import urllib.request\n"
                "class Worker:\n"
                "    def run(self):\n"
                "        return 1\n"
            ),
        },
    )
    pol = uml_policy.Policy(
        title="t",
        root="src",
        foreign=["urllib"],
        omit_edges=[["src.mod", "urllib"]],
    )
    model = uml_scan.scan(src_root, pol)
    assert not any(e.src == "src.mod" and e.dst == "urllib" for e in model.edges)

    # uml_metrics with package="src" and attach_mutation (.json and .edn)
    crap_edn = tmp_path / "crap.edn"
    crap_edn.write_text(
        "{:entries ["
        '  {:name "init_fn", :namespace "src", :cc 1, :coverage 1.0, :crap 1.0}'
        '  {:name "run", :namespace "mod.Worker", :complexity 2, :coverage 50.0, :crap 3.5}'
        "]}\n",
        encoding="utf-8",
    )
    m_src = Model(
        title="t",
        prefix="",
        nodes=[
            Node(id="__init__", ns="src", name="__init__", ops=[Op(name="init_fn")]),
            Node(id="mod", ns="src.mod", name="mod", ops=[Op(name="Worker.run")]),
            Node(id="other", ns="src.other", name="other", ops=[Op(name="f")]),
        ],
    )
    assert uml_metrics.attach(m_src, crap_edn, "src") == 2

    # Missing mutate dir
    assert uml_metrics.attach_mutation(m_src, tmp_path / "no_mutate", "src") == 0
    assert m_src.mutation_present is False

    mut_dir = tmp_path / "mutate"
    mut_dir.mkdir()
    (mut_dir / "mod.json").write_text(
        json.dumps(
            {
                "namespace": "mod",
                "forms": [
                    {
                        "id": "mod/Worker.run",
                        "killed": 3,
                        "survived": 1,
                        "uncovered": 0,
                        "sites": 4,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (mut_dir / "bad.edn").write_text("{corrupt", encoding="utf-8")
    assert uml_metrics.attach_mutation(m_src, mut_dir, "src") == 1
    assert m_src.mutation_present is True
    assert m_src.nodes[1].killed == 3
    assert m_src.nodes[2].mut_gap == 1

    # model.py serialization, validation errors, and grading math
    bad_model = Model(
        title="bad",
        prefix="",
        mode="packages",
        packages=[
            Package(
                id="p1",
                label="",
                classes=[
                    Node(
                        id="c1",
                        ns="c1",
                        name="C1",
                        coverage=1.5,
                        cc=-1,
                        ops=[Op(name="op", coverage=-0.1)],
                    ),
                    Node(id="c1", ns="c1", name="C1"),
                ],
            )
        ],
        edges=[Edge(src="missing_src", dst="missing_dst", type_only=True, lazy=True)],
        arch_metrics={"summary": {}},
    )
    errs = validate_model(bad_model)
    assert any("duplicate class id" in e for e in errs)
    assert any("coverage out of range on c1:" in e for e in errs)
    assert any("negative cc" in e for e in errs)
    assert any("package needs a label" in e for e in errs)
    assert any("edge from unknown class" in e for e in errs)

    doc_path = tmp_path / "out" / "doc.json"
    doc = Document(title="Doc", diagrams=[bad_model])
    doc.to_path(doc_path)
    reloaded = Document.read(doc_path)
    assert reloaded.diagrams[0].edges[0].type_only is True
    assert reloaded.diagrams[0].edges[0].lazy is True

    m_path = tmp_path / "out" / "single.json"
    bad_model.to_path(m_path)
    assert Model.read(m_path).arch_metrics == {"summary": {}}
    assert Document.read(m_path).diagrams[0].title == "bad"

    assert uml_metrics.summarize([]) is None
    from model import combine

    assert combine([]) is None
    pooled = combine(
        [
            Summary(n=2, mu=2.0, sigma=0.0, max=2.0),
            Summary(n=2, mu=4.0, sigma=0.0, max=4.0),
        ]
    )
    assert pooled is not None and pooled.n == 4 and pooled.mu == 3.0
    assert crap_grade(None) == 1.0
    assert crap_grade(1.0) == 10.0
    assert crap_grade(10.0) > 1.0
    assert grade(100.0) == 1.0
    assert mutation_ratio(m_src.nodes[1]) == 3 / 4
    assert mutation_grade(None) == 1.0
    assert mutation_grade(0.7) == 1.0
    assert mutation_grade(0.95) > 1.0
    assert combined_grade(8.0, 6.0) == 7.0


def test_design_arch_cli_metrics_audit_render_and_remove_edge(
    tmp_path: Path, monkeypatch, capsys
):
    proj = tmp_path / "proj"
    _write_tree(
        proj / "app",
        {
            "__init__.py": "",
            "core/port.py": "class Port:\n    def ping(self) -> int:\n        return 1\n",
            "shell/impl.py": "from app.core.port import Port\nclass Impl(Port):\n    pass\n",
        },
    )
    docs = proj / "docs"
    docs.mkdir()
    design_dir = proj / "design"
    design_dir.mkdir()
    overlay_path = design_dir / "overlay.json"
    overlay_path.write_text(
        '{"nodes": [], "edges": [], "annotations": {}}', encoding="utf-8"
    )
    runtime_path = design_dir / "runtime.json"
    runtime_path.write_text(
        json.dumps(
            {
                "canvas": [800, 600],
                "zones": [],
                "nodes": [
                    {
                        "id": "core",
                        "tone": "entry",
                        "label": "Core",
                        "package": "core",
                        "x": 10,
                        "y": 10,
                        "w": 120,
                        "h": 60,
                        "sub": "core",
                        "note": "",
                    },
                    {
                        "id": "shell",
                        "tone": "pipe",
                        "label": "Shell",
                        "package": "shell",
                        "x": 200,
                        "y": 10,
                        "w": 120,
                        "h": 60,
                        "sub": "shell",
                        "note": "",
                    },
                ],
                "edges": [
                    {
                        "from": "shell",
                        "side": "left",
                        "to": "core",
                        "to_side": "right",
                        "kind": "calls",
                        "label": "ping",
                        "dx": 0,
                        "dy": 0,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    policy_path = design_dir / "policy.json"
    policy_path.write_text(
        json.dumps(
            {"prefix": "app", "levels": [["core"], ["shell"]], "check_cycles": True}
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(arch, "PIPELINE", proj / "app")
    monkeypatch.setattr(arch, "DOCS", docs)
    monkeypatch.setattr(arch, "RUNTIME", runtime_path)
    monkeypatch.setattr(arch, "SPECS", {})
    monkeypatch.setattr(arch, "SPEC_DIR", docs / "specs")
    monkeypatch.setattr(arch.paths, "NAME", "demo")
    monkeypatch.setattr(arch.paths, "SOURCE", "default_project")
    monkeypatch.setattr(arch.paths, "PROJECT", proj)
    monkeypatch.setattr(arch.paths, "APP", proj / "app")
    monkeypatch.setattr(arch.paths, "PIPELINE", proj / "app")
    monkeypatch.setattr(arch.paths, "SOURCE_ROOTS", [proj / "app"])
    monkeypatch.setattr(arch.paths, "DOCS", docs)
    monkeypatch.setattr(arch.paths, "DESIGN_DIR", design_dir)
    monkeypatch.setattr(arch.paths, "DESIGN", overlay_path)
    monkeypatch.setattr(arch.paths, "RUNTIME", runtime_path)
    monkeypatch.setattr(arch.paths, "POLICY", policy_path)
    monkeypatch.setattr(arch.paths, "SUBSYSTEMS", [])
    monkeypatch.setattr(arch.paths, "ARTIFACTS", tmp_path / "art")
    monkeypatch.setattr(arch.paths, "LEGACY_DESIGN", False)

    assert arch.main(["env"]) == 0
    assert "project:      demo" in capsys.readouterr().out

    assert arch.main(["metrics", "--group-by", "package"]) == 0
    assert "Ca" in capsys.readouterr().out
    assert arch.main(["metrics", "--json"]) == 0
    assert "packages" in json.loads(capsys.readouterr().out)

    assert arch.main(["audit", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert arch.main(["audit"]) == 0
    assert "0 violations" in capsys.readouterr().out

    assert arch.main(["render", "all"]) == 0
    assert (docs / "diagrams.html").is_file()
    assert (docs / "ARCHITECTURE.html").is_file()

    # Exercise `classes add edge` and `classes remove edge` variants (--from/--to, positional, id)
    assert (
        arch.main(
            [
                "classes",
                "add",
                "edge",
                "e1",
                "--from",
                "core.port.Port",
                "--to",
                "shell.impl.Impl",
            ]
        )
        == 0
    )
    assert (
        arch.main(
            [
                "classes",
                "remove",
                "edge",
                "--from",
                "core.port.Port",
                "--to",
                "shell.impl.Impl",
            ]
        )
        == 0
    )
    assert (
        arch.main(["classes", "add", "edge", "e2", "core.port.Port", "shell.impl.Impl"])
        == 0
    )
    assert arch.main(["classes", "remove", "edge", "e2"]) == 0
    assert (
        arch.main(["classes", "add", "edge", "core.port.Port", "shell.impl.Impl"]) == 0
    )
    assert (
        arch.main(["classes", "remove", "edge", "core.port.Port", "shell.impl.Impl"])
        == 0
    )
    assert arch.main(["classes", "remove", "edge", "--from", "x"]) == 1
    assert arch.main(["classes", "remove", "edge"]) == 1
    capsys.readouterr()


def test_arch_apply_overlay_layers_resolves_class_root_prefix(
    tmp_path: Path, monkeypatch
):
    proj = tmp_path / "proj"
    _write_tree(
        proj / "app" / "pipeline",
        {
            "__init__.py": "",
            "mod/comp.py": (
                "from app.pipeline.mod.shell.impl import Worker\n"
                "class Composition:\n"
                "    def build(self) -> Worker:\n"
                "        return Worker()\n"
            ),
            "mod/shell/impl.py": "class Worker:\n    pass\n",
        },
    )
    sr = scan_sources([proj / "app"])
    monkeypatch.setattr(arch, "PIPELINE", proj / "app" / "pipeline")
    overlay_data = {"annotations": {"mod.comp.Composition": {"layer": "shell"}}}
    arch._apply_overlay_layers_to_scan(sr, overlay_data, roots=[proj / "app"])
    assert sr.classes["app.pipeline.mod.comp.Composition"].layer == "shell"
    assert check_class_layers(sr.classes, sr.class_edges) == []
