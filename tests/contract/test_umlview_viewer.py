"""Contract tests for tools/umlview/render.py, viewer.html, and smoke.js."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[2]
UMLVIEW_DIR = PACK / "tools" / "umlview"
if str(UMLVIEW_DIR) not in sys.path:
    sys.path.insert(0, str(UMLVIEW_DIR))

import render as render_module
from model import Document, Edge, Model, Node, Op, Package, Summary


def _find_node() -> str | None:
    found = shutil.which("node")
    if found:
        return found
    nvm_dir = Path.home() / ".nvm" / "versions" / "node"
    if nvm_dir.is_dir():
        candidates = sorted(nvm_dir.glob("*/bin/node"), reverse=True)
        if candidates:
            return str(candidates[0])
    return None


def _sample_hierarchy_document() -> tuple[Document, list[dict]]:
    nodes = [
        Node(
            id="domain.ports",
            ns="app.domain.ports",
            name="ports",
            crap=4.0,
            summary=Summary(n=2, mu=3.0, sigma=1.0, max=4.0),
            ops=[Op(name="PortProtocol.send", cc=1, coverage=1.0, crap=1.0)],
        ),
        Node(
            id="domain.core",
            ns="app.domain.core",
            name="core",
            crap=6.0,
            summary=Summary(n=2, mu=5.0, sigma=1.0, max=6.0),
            ops=[Op(name="Engine.run", cc=2, coverage=1.0, crap=2.0)],
        ),
        Node(
            id="adapters.mqtt",
            ns="app.adapters.mqtt",
            name="mqtt",
            crap=7.0,
            summary=Summary(n=2, mu=6.0, sigma=1.0, max=7.0),
            ops=[Op(name="MqttAdapter.send", cc=2, coverage=0.9, crap=2.2)],
        ),
        Node(
            id="adapters.cache",
            ns="app.adapters.cache",
            name="cache",
            crap=5.0,
            summary=Summary(n=1, mu=5.0, sigma=0.0, max=5.0),
            ops=[Op(name="Cache.get", cc=1, coverage=1.0, crap=1.0)],
        ),
        Node(
            id="main",
            ns="app.main",
            name="main",
            crap=5.0,
            summary=Summary(n=1, mu=5.0, sigma=0.0, max=5.0),
            ops=[Op(name="main", cc=1, coverage=1.0, crap=1.0)],
        ),
    ]
    edges = [
        Edge(src="main", dst="adapters.mqtt", kind="dependency", violating=False),
        Edge(src="main", dst="domain.core", kind="dependency", violating=False),
        Edge(
            src="adapters.mqtt", dst="domain.ports", kind="implements", violating=False
        ),
        Edge(
            src="adapters.mqtt",
            dst="adapters.cache",
            kind="association",
            violating=False,
        ),
        Edge(
            src="adapters.cache",
            dst="adapters.mqtt",
            kind="dependency",
            violating=False,
        ),
        # Deliberate Clean Architecture violation: inner domain -> outer adapters
        Edge(src="domain.core", dst="adapters.mqtt", kind="dependency", violating=True),
        Edge(src="main", dst="os", kind="dependency", violating=False),
    ]
    foreign = [Node(id="os", ns="os", name="os", foreign=True)]
    model = Model(
        title="Sample App",
        prefix="app",
        nodes=nodes,
        edges=edges,
        foreign=["os"],
        foreign_classes=foreign,
        order=["domain", "adapters", "main"],
        levels=[["domain"], ["adapters"], ["main"]],
    )
    proposals = [
        {
            "name": "split-layers",
            "layers": [
                {"id": "core-layer", "label": "Core", "nses": ["domain"]},
                {"id": "shell-layer", "label": "Shell", "nses": ["adapters", "main"]},
            ],
            "omit": [],
        }
    ]
    return Document(title="Sample App", diagrams=[model]), proposals


def test_script_injection_is_escaped(tmp_path):
    evil = '</script><script>alert("xss")</script><!--comment-->'
    model = Model(
        title=evil,
        prefix="p",
        nodes=[
            Node(
                id="a.one",
                ns=evil,
                name="one",
                ops=[Op(name=evil, cc=1, coverage=1.0, crap=1.0)],
            )
        ],
    )
    out = render_module.render(
        Document(title=evil, diagrams=[model]), tmp_path / "viewer.html"
    )
    html = out.read_text(encoding="utf-8")

    assert html.count("<script>") == 1
    assert html.count("</script>") == 1
    assert "</script><script>" not in html
    assert "<\\/script>" in html
    assert "<\\!--comment-->" in html


def test_payload_computes_uncle_bob_metrics_and_tarjan_cycles():
    doc, proposals = _sample_hierarchy_document()
    data = render_module.document_payload(doc, proposals)
    diag = data["diagrams"][0]

    assert diag["cycles"] == [["adapters.cache", "adapters.mqtt"]]

    pkg_metrics = diag["package_metrics"]
    domain_m = pkg_metrics["domain"]
    assert domain_m["nc"] == 2
    assert domain_m["na"] == 1  # domain.ports has implements target + Protocol op
    assert domain_m["abstractness"] == 0.5
    assert domain_m["ca"] == 2  # main and adapters.mqtt depend on domain.*
    assert domain_m["ce"] == 1  # domain.core -> adapters.mqtt
    assert abs(domain_m["instability"] - (1 / 3)) < 0.01
    expected_d = abs(domain_m["abstractness"] + domain_m["instability"] - 1.0)
    assert abs(domain_m["distance"] - expected_d) < 0.01

    main_m = pkg_metrics["main"]
    assert main_m["ca"] == 0
    assert (
        main_m["ce"] == 2
    )  # main -> adapters.mqtt, domain.core (foreign 'os' excluded)
    assert main_m["instability"] == 1.0


def test_render_html_accepts_model_and_packaged_mode(tmp_path):
    c1 = Node(
        id="dom.book",
        ns="dom.book",
        name="Book",
        crap=4.0,
        summary=Summary(n=2, mu=3.0, sigma=1.0, max=4.0),
    )
    c2 = Node(
        id="infra.repo",
        ns="infra.repo",
        name="Repo",
        crap=6.0,
        summary=Summary(n=2, mu=5.0, sigma=1.0, max=6.0),
    )
    model = Model(
        title="Packaged",
        prefix="",
        mode="packages",
        packages=[
            Package(id="pkg-core", label="Core Package", classes=[c1]),
            Package(id="pkg-infra", label="Infra Package", classes=[c2]),
        ],
        edges=[
            Edge(src="infra.repo", dst="dom.book", kind="composition", violating=False)
        ],
    )
    html = render_module.render_html(model)
    assert "Core Package" in html
    out = render_module.render(model, tmp_path / "pkg.html")
    assert out.is_file()


def test_smoke_js_runs_on_hierarchy_and_packaged_viewers(tmp_path):
    node_bin = _find_node()
    if node_bin is None:
        pytest.skip("node binary not installed")

    doc, proposals = _sample_hierarchy_document()
    html_path = render_module.render(doc, tmp_path / "hierarchy.html", proposals)
    res = subprocess.run(
        [node_bin, str(UMLVIEW_DIR / "smoke.js"), str(html_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "smoke: ok" in res.stdout

    # Also exercise packages mode
    pkg_model = Model(
        title="Packages View",
        prefix="",
        mode="packages",
        packages=[
            Package(
                id="pkg-core",
                label="Core",
                classes=[
                    Node(
                        id="core.entity",
                        ns="core.entity",
                        name="Entity",
                        crap=4.0,
                        summary=Summary(n=2, mu=3.0, sigma=1.0, max=4.0),
                    )
                ],
            ),
            Package(
                id="pkg-shell",
                label="Shell",
                classes=[
                    Node(
                        id="shell.cli",
                        ns="shell.cli",
                        name="CLI",
                        crap=5.0,
                        summary=Summary(n=1, mu=5.0, sigma=0.0, max=5.0),
                    )
                ],
            ),
        ],
        edges=[
            Edge(
                src="shell.cli", dst="core.entity", kind="aggregation", violating=False
            )
        ],
    )
    pkg_html = render_module.render(pkg_model, tmp_path / "packages.html")
    pkg_res = subprocess.run(
        [node_bin, str(UMLVIEW_DIR / "smoke.js"), str(pkg_html)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert pkg_res.returncode == 0, pkg_res.stdout + pkg_res.stderr


def test_viewer_fixes_proposal_drilldown_and_grade_pooling(tmp_path):
    node_bin = _find_node()
    if node_bin is None:
        pytest.skip("node binary not installed")

    doc, proposals = _sample_hierarchy_document()
    html_path = render_module.render(doc, tmp_path / "check.html", proposals)

    # Also test packages-mode grade pooling (> 1.0)
    pkg_model = Model(
        title="Packages Pool Check",
        prefix="",
        mode="packages",
        packages=[
            Package(
                id="pkg-core",
                label="Core",
                classes=[
                    Node(
                        id="core.entity",
                        ns="core.entity",
                        name="Entity",
                        crap=4.0,
                        summary=Summary(n=2, mu=3.0, sigma=1.0, max=4.0),
                    )
                ],
            )
        ],
    )
    pkg_html = render_module.render(pkg_model, tmp_path / "pkg_check.html")

    verify_js = tmp_path / "verify.js"
    verify_js.write_text(
        f"""
const fs = require('fs');
const vm = require('vm');
const smokeSrc = fs.readFileSync({json.dumps(str(UMLVIEW_DIR / "smoke.js"))}, 'utf8');

function runWithProbe(htmlPath) {{
  let captured = null;
  const makeProbe = smokeSrc
    .replace("console.log(", "globalThis.__PROBE_CTX__ = context; globalThis.__PROBE_DOM__ = {{ byId, rootBody }}; console.log(")
    .replace(/vm\\.runInNewContext\\(match\\[1\\], context[^)]*\\);/,
      `vm.runInNewContext(match[1] + "; this.__CTRL__ = controllers[0];", context, {{ timeout: 5000 }});`);
  const fn = new Function('require', 'process', 'console', makeProbe);
  const origArgv = process.argv;
  process.argv = [process.argv[0], 'smoke.js', htmlPath];
  fn(require, process, console);
  process.argv = origArgv;
  captured = {{ ctx: globalThis.__PROBE_CTX__, dom: globalThis.__PROBE_DOM__ }};
  return captured;
}}

// 1. Verify proposal layer grade pooling & drilldown inside proposal layer
const hProbe = runWithProbe({json.dumps(str(html_path))});
const ctxSelect = hProbe.dom.rootBody.querySelector('.context');
ctxSelect.value = 'split-layers';
ctxSelect.dispatchEvent({{ type: 'change' }});
const vp = hProbe.dom.rootBody.querySelector('.viewport');
const coreLayerBox = vp.querySelectorAll('.box').find(b => b.dataset.name === 'core-layer');
if (!coreLayerBox) throw new Error('missing core-layer box');
if (!vp.innerHTML.includes('grade 10.0')) {{
  throw new Error('proposal layer failed to pool grade 10.0: ' + vp.innerHTML);
}}
hProbe.dom.rootBody.querySelector('.canvas').dispatchEvent({{ type: 'click', target: coreLayerBox }});
const children = vp.querySelectorAll('.box').map(b => b.dataset.name);
if (!children.includes('domain')) {{
  throw new Error('proposal drilldown missing domain child: ' + JSON.stringify(children));
}}

// 2. Verify packages-mode grade pooling (> 1.0, not false red 1.0)
const pProbe = runWithProbe({json.dumps(str(pkg_html))});
const pkgVp = pProbe.dom.rootBody.querySelector('.viewport');
if (!pkgVp.innerHTML.includes('grade 10.0')) {{
  throw new Error('package box failed to pool grade 10.0: ' + pkgVp.innerHTML);
}}
""",
        encoding="utf-8",
    )
    vres = subprocess.run(
        [node_bin, str(verify_js)], capture_output=True, text=True, check=False
    )
    assert vres.returncode == 0, vres.stdout + vres.stderr
