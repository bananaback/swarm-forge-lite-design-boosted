#!/usr/bin/env python3
"""Render one UML class diagram per subsystem into a single page.

The model is extracted from the AST, so it cannot drift from the code:

- ``extends``      a class lists another class as a base
- ``implements``   a Protocol/ABC base, or a class carrying every method of a
                   protocol whose name it ends with (Python is structural)
- ``composition``  ``__init__`` constructs the collaborator itself
- ``aggregation``  ``__init__`` receives the collaborator as a parameter
- ``dependency``   any other reference to a class of the same subsystem

The page draws with Cytoscape + ELK (vendored), so the layout is a real layered
graph rather than a hand-packed grid. Output: ``<PROJECT>/<docs_root>/diagrams.html``.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

_PACK = Path(__file__).resolve().parents[2]
if str(_PACK) not in sys.path:
    sys.path.append(str(_PACK))

from tools.arch.scan import (  # noqa: E402
    ClassEdge,
    ClassSymbol,
    MethodSig,
    method_sigs_compatible,
    prepare_tree,
    scan_class_packages,
)

DIAGRAMS = (
    ("01 · 02", "detector", ("detector",)),
    ("04", "safety_rule_engine", ("safety_rule_engine",)),
    ("05", "detection_extraction", ("detection_extraction",)),
    ("06", "rule_check_osd", ("rule_check_osd",)),
    ("07", "audio / alerts", ("audio/alert", "audio/catalog", "audio/gate")),
    ("08", "audio / output", ("audio/output", "audio/playback")),
    ("09", "message_publish", ("message_publish",)),
    ("10", "latency_monitoring", ("latency_monitoring",)),
    ("03", "privacy_record", ("privacy_record",)),
)

STEREOTYPES = {
    "interface": ("«interface»", "#e8f0fb", "#4a7bd0"),
    "abstract": ("«abstract»", "#f3ecfb", "#8b5cf6"),
    "enum": ("«enum»", "#fdf6e3", "#b78a2f"),
    "data": ("«data»", "#eef7ec", "#4f9d5d"),
    "exception": ("«exception»", "#fdecec", "#c05a5a"),
    "concrete": ("", "#ffffff", "#64748b"),
    "class": ("", "#ffffff", "#64748b"),
}

PROTOCOLS = {"Protocol"}
ABSTRACTS = {"ABC", "ABCMeta"}
ENUMS = {"Enum", "StrEnum", "IntEnum", "Flag", "IntFlag"}
EXCEPTIONS = {"Exception", "BaseException", "RuntimeError", "ValueError", "TypeError"}


@dataclass
class ClassInfo:
    name: str
    module: str
    group: str
    methods: list[str] = field(default_factory=list)
    bases: list[str] = field(default_factory=list)
    stereotype: str = "concrete"
    composed: list[str] = field(default_factory=list)
    aggregated: list[str] = field(default_factory=list)
    depended: list[str] = field(default_factory=list)
    note: str = ""
    layer_override: str | None = None
    method_sigs: dict[str, MethodSig] = field(default_factory=dict)
    type_only_deps: set[str] = field(default_factory=set)
    lazy_deps: set[str] = field(default_factory=set)

    @property
    def layer(self) -> str:
        if self.layer_override:
            return self.layer_override
        return "shell" if "shell" in self.module.split("/") else "core"


def _group_of(module: str, prefix: str) -> str:
    rest = module[len(prefix) :].lstrip("/") if prefix else module
    return rest.split("/")[0] if "/" in rest else "root"


def _from_symbol(sym: ClassSymbol) -> ClassInfo:
    return ClassInfo(
        name=sym.name,
        module=sym.module_path,
        group=sym.group,
        methods=list(sym.methods),
        bases=list(sym.bases),
        stereotype=sym.stereotype,
        composed=list(sym.composed),
        aggregated=list(sym.aggregated),
        depended=list(sym.depended),
        note=sym.note,
        layer_override=sym.layer_override,
        method_sigs=dict(sym.method_sigs),
        type_only_deps=set(sym.type_only_deps),
        lazy_deps=set(sym.lazy_deps),
    )


def _remap_info_refs(info: ClassInfo, id_to_key: dict[str, str]) -> ClassInfo:
    def map_list(items: list[str]) -> list[str]:
        return [id_to_key.get(item, item) for item in items]

    return ClassInfo(
        name=info.name,
        module=info.module,
        group=info.group,
        methods=list(info.methods),
        bases=map_list(info.bases),
        stereotype=info.stereotype,
        composed=map_list(info.composed),
        aggregated=map_list(info.aggregated),
        depended=map_list(info.depended),
        note=info.note,
        layer_override=info.layer_override,
        method_sigs=dict(info.method_sigs),
        type_only_deps={id_to_key.get(x, x) for x in info.type_only_deps},
        lazy_deps={id_to_key.get(x, x) for x in info.lazy_deps},
    )


def scan_qualified(
    root: Path,
    packages: tuple[str, ...],
    layer: str | None = None,
    *,
    prepared=None,
) -> dict[str, ClassInfo]:
    """Scan *packages* under *root*, always keying classes by full module-qualified ID."""
    symbols, _ = scan_class_packages(root, packages, layer=layer, prepared=prepared)
    return {cid: _from_symbol(sym) for cid, sym in symbols.items()}


def scan(
    root: Path,
    packages: tuple[str, ...],
    layer: str | None = None,
    *,
    prepared=None,
) -> dict[str, ClassInfo]:
    """Scan *packages* under *root*; keys by bare name when unique, else full ID."""
    qualified = scan_qualified(root, packages, layer, prepared=prepared)
    name_counts: dict[str, int] = {}
    for info in qualified.values():
        name_counts[info.name] = name_counts.get(info.name, 0) + 1
    id_to_key = {
        cid: (info.name if name_counts[info.name] == 1 else cid)
        for cid, info in qualified.items()
    }
    return {
        id_to_key[cid]: _remap_info_refs(info, id_to_key)
        for cid, info in qualified.items()
    }


def relations_with_flags(classes: dict[str, ClassInfo]) -> list[ClassEdge]:
    """Compute UML relation edges (preserving ``type_only``/``lazy`` flags)."""
    found: dict[tuple[str, str], str] = {}
    subclass_pairs: set[tuple[str, str]] = set()
    for _key, info in classes.items():
        for base in info.bases:
            if base in classes:
                subclass_pairs.add((info.name, classes[base].name))

    for key, info in classes.items():
        for base in info.bases:
            if base not in classes:
                continue
            kind = (
                "implements"
                if classes[base].stereotype in {"interface", "abstract"}
                else "extends"
            )
            found[(key, base)] = kind
        for part in info.composed:
            if part in classes:
                found[(key, part)] = "composition"
        for part in info.aggregated:
            if part in classes:
                found.setdefault((key, part), "aggregation")
        for other in info.depended:
            if other in classes:
                found.setdefault((key, other), "dependency")

    # Structural Protocol matching: signature-compatible public methods on Protocol.
    def all_sigs(key: str, _seen: set[str] | None = None) -> dict[str, MethodSig]:
        seen = _seen if _seen is not None else set()
        if key in seen or key not in classes:
            return {}
        seen.add(key)
        merged_sigs: dict[str, MethodSig] = {}
        for base_key in classes[key].bases:
            merged_sigs.update(all_sigs(base_key, seen))
        merged_sigs.update(classes[key].method_sigs)
        return merged_sigs

    for proto_key, proto in classes.items():
        if proto.stereotype != "interface" or not proto.methods:
            continue
        for cand_key, cand in classes.items():
            if cand_key == proto_key or cand.stereotype in {"interface", "abstract"}:
                continue
            if (cand_key, proto_key) in found:
                continue
            if proto.method_sigs and cand.method_sigs:
                cand_sigs = all_sigs(cand_key)
                if all(
                    mname in cand_sigs
                    and method_sigs_compatible(psig, cand_sigs[mname], subclass_pairs)
                    for mname, psig in proto.method_sigs.items()
                ):
                    found[(cand_key, proto_key)] = "implements"
            elif set(proto.methods) <= set(cand.methods) and cand.name.endswith(
                proto.name
            ):
                found[(cand_key, proto_key)] = "implements"

    edges: list[ClassEdge] = []
    for (src, dst), kind in sorted(found.items()):
        src_info = classes[src]
        tc = dst in src_info.type_only_deps and kind in {"dependency", "aggregation"}
        lz = dst in src_info.lazy_deps
        edges.append(ClassEdge(src=src, dst=dst, kind=kind, type_only=tc, lazy=lz))
    return edges


def relations(classes: dict[str, ClassInfo]) -> list[tuple[str, str, str]]:
    return [(edge.src, edge.dst, edge.kind) for edge in relations_with_flags(classes)]


def _elements(
    classes: dict[str, ClassInfo], edges: list[tuple[str, str, str]]
) -> list[dict]:
    elements: list[dict] = []
    for key, info in classes.items():
        stereo = (
            "" if info.stereotype == "concrete" else STEREOTYPES[info.stereotype][0]
        )
        methods = ", ".join(info.methods[:3]) + ("…" if len(info.methods) > 3 else "")
        label = "\n".join(x for x in (info.name, stereo, methods) if x)
        elements.append(
            {
                "data": {
                    "id": key,
                    "label": label,
                    "name": info.name,
                    "stereotype": info.stereotype,
                    "layer": info.layer,
                    "group": info.group,
                    "module": info.module,
                    "methods": ", ".join(info.methods) or "—",
                    "note": info.note,
                }
            }
        )
    for index, (src, dst, kind) in enumerate(edges):
        elements.append(
            {
                "data": {
                    "id": f"e{index}",
                    "source": src,
                    "target": dst,
                    "kind": kind,
                    "detail": {
                        "extends": "extends",
                        "implements": "implements",
                        "composition": "composition",
                        "aggregation": "aggregation",
                        "dependency": "dependency",
                    }[kind],
                }
            }
        )
    return elements


VENDOR = ("cytoscape.min.js", "elk.bundled.js", "cytoscape-elk.js")


def _vendor_scripts() -> str:
    folder = Path(__file__).resolve().parent / "vendor"
    blocks = []
    for name in VENDOR:
        text = (folder / name).read_text(encoding="utf-8")
        blocks.append(f"<script>{text.replace('</script>', '<\\/script>')}</script>")
    return "\n".join(blocks)


def _merge_subsystem(
    root: Path,
    packages: tuple[str, ...],
    label: str,
    layer: str | None,
    overlays: dict,
    *,
    qualified: bool,
    prepared=None,
) -> tuple[dict[str, ClassInfo], list[ClassEdge]]:
    import overlay as overlay_module

    classes = (
        scan_qualified(root, packages, layer, prepared=prepared)
        if qualified
        else scan(root, packages, layer, prepared=prepared)
    )
    class_edges = relations_with_flags(classes)
    raw_edges = [(e.src, e.dst, e.kind) for e in class_edges]
    prefix = packages[0].split("/")[0] if packages else ""
    if overlays["nodes"] or overlays["edges"] or overlays["annotations"]:
        before_count = len(raw_edges)
        overlay_module.merge(
            classes,
            raw_edges,
            overlays,
            label,
            lambda node, name: ClassInfo(
                name=name,
                module=node.get("module")
                or node["id"].rsplit(".", 1)[0].replace(".", "/"),
                group=_group_of(node.get("module") or "", prefix),
                stereotype=node.get("stereotype", "class"),
                note=node.get("note", ""),
                layer_override=node.get("layer"),
            ),
        )
        for src, dst, kind in raw_edges[before_count:]:
            class_edges.append(ClassEdge(src=src, dst=dst, kind=kind))
    return classes, class_edges


def merged_qualified(
    root: Path, data: dict | None = None, diagrams: tuple | None = None
) -> dict[str, tuple[str, dict[str, ClassInfo], list[ClassEdge]]]:
    """Per subsystem: number, qualified classes, and ClassEdge objects."""
    overlays = (
        data if data is not None else {"nodes": [], "edges": [], "annotations": {}}
    )
    result: dict[str, tuple[str, dict[str, ClassInfo], list[ClassEdge]]] = {}
    prepared = prepare_tree(root) if root.is_dir() else None
    for entry in DIAGRAMS if diagrams is None else diagrams:
        number, label, packages = entry[0], entry[1], entry[2]
        layer = entry[3] if len(entry) > 3 else None
        classes, class_edges = _merge_subsystem(
            root, packages, label, layer, overlays, qualified=True, prepared=prepared
        )
        result[label] = (number, classes, class_edges)
    return result


def merged(
    root: Path, data: dict | None = None, diagrams: tuple | None = None
) -> dict[str, tuple[str, dict[str, ClassInfo], list]]:
    """Per subsystem: number, classes and edges, with the design overlay folded in."""
    overlays = (
        data if data is not None else {"nodes": [], "edges": [], "annotations": {}}
    )
    result: dict[str, tuple[str, dict[str, ClassInfo], list]] = {}
    prepared = prepare_tree(root) if root.is_dir() else None
    for entry in DIAGRAMS if diagrams is None else diagrams:
        number, label, packages = entry[0], entry[1], entry[2]
        layer = entry[3] if len(entry) > 3 else None
        classes, class_edges = _merge_subsystem(
            root, packages, label, layer, overlays, qualified=False, prepared=prepared
        )
        result[label] = (number, classes, [(e.src, e.dst, e.kind) for e in class_edges])
    return result


def class_id(info: ClassInfo) -> str:
    return info.module.replace("/", ".") + "." + info.name


def all_classes(
    root: Path, data: dict | None = None, diagrams: tuple | None = None
) -> dict[str, tuple[str, ClassInfo]]:
    """Flatten the model: full class id -> (subsystem, ClassInfo)."""
    flat: dict[str, tuple[str, ClassInfo]] = {}
    for label, (_number, classes, _edges) in merged(root, data, diagrams).items():
        for info in classes.values():
            flat[class_id(info)] = (label, info)
    return flat


def render(
    root: Path,
    out: Path,
    data: dict | None = None,
    diagrams: tuple | None = None,
    project: str = "project",
) -> None:
    panels, buttons, datasets = [], [], []
    for index, (label, (number, classes, edges)) in enumerate(
        merged(root, data, diagrams).items()
    ):
        datasets.append(_elements(classes, edges))
        active = " active" if index == 0 else ""
        buttons.append(
            f'<button class="tab{active}" data-index="{index}">{number} · {label}</button>'
        )
        panels.append(
            f'<section class="panel{active}" id="panel-{index}">'
            f'<div class="cy" id="cy-{index}"></div></section>'
        )

    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>{project} — class diagrams</title>
<style>
  :root {{ color-scheme: light; }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; padding: 20px 24px 32px; font: 14px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; color: #1e293b; background: #fff; }}
  h1 {{ font-size: 20px; margin: 0 0 2px; }}
  p.lede {{ margin: 0 0 14px; color: #475569; max-width: 1100px; }}
  nav {{ display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 8px; }}
  button.tab {{ border: 1px solid #cbd5e1; background: #fff; color: #475569; border-radius: 999px; padding: 5px 12px; font: inherit; font-size: 12.5px; cursor: pointer; }}
  button.tab.active {{ background: #1e293b; border-color: #1e293b; color: #fff; }}
  button.ctl {{ border: 1px solid #cbd5e1; background: #fff; color: #334155; border-radius: 6px; width: 30px; height: 26px; font: inherit; cursor: pointer; }}
  button.ctl.wide {{ width: auto; padding: 0 10px; }}
  .bar {{ display: flex; align-items: center; gap: 18px; margin: 4px 0 10px; color: #475569; font-size: 12.5px; }}
  .bar label {{ display: inline-flex; align-items: center; gap: 6px; }}
  .panel {{ display: none; }}
  .panel.active {{ display: block; }}
  .cy {{ width: 100%; height: calc(100vh - 300px); min-height: 420px; border: 1px solid #e2e8f0; border-radius: 10px; background: #fcfdff; }}
  #info {{ margin-top: 8px; font-size: 12.5px; color: #475569; min-height: 20px; }}
  #info b {{ color: #1e293b; }}
  .legend {{ display: flex; flex-wrap: wrap; gap: 14px 20px; margin-top: 10px; font-size: 12px; color: #475569; }}
  .legend span {{ display: inline-flex; align-items: center; gap: 6px; }}
  .dot {{ width: 11px; height: 11px; border-radius: 3px; border: 1.3px solid; display: inline-block; }}
  .stroke {{ width: 26px; height: 0; border-top: 2px solid #475569; display: inline-block; }}
  .stroke.dash {{ border-top: 2px dashed #4a7bd0; }}
  .stroke.dep {{ border-top: 2px dashed #94a3b8; }}
  code {{ font-size: 12px; background: #f1f5f9; padding: 1px 5px; border-radius: 4px; }}
  .zoom {{ margin-left: auto; color: #64748b; font-variant-numeric: tabular-nums; }}
  #fail {{ display: none; color: #b91c1c; }}
</style></head><body>
<h1>{project} — class diagrams</h1>
<p class="lede">One subsystem per tab. Boxes are real classes with their UML stereotype; arrows are real references. Click a box or an arrow for details. The note says why a subsystem is shaped this way.</p>
<nav>{"".join(buttons)}</nav>
<div class="bar">
  <label><input type="checkbox" id="deps"> show dependency edges</label>
  <button class="ctl" id="zin">+</button>
  <button class="ctl" id="zout">−</button>
  <button class="ctl" id="zfit">fit</button>
  <span>drag to pan · scroll to zoom · click a class to isolate it</span>
  <span id="zoom" class="zoom">100%</span>
</div>
{"".join(panels)}
<div id="info"></div>
<div class="legend">
  <span><i class="dot" style="background:#e8f0fb;border-color:#4a7bd0"></i>«interface»</span>
  <span><i class="dot" style="background:#f3ecfb;border-color:#8b5cf6"></i>«abstract»</span>
  <span><i class="dot" style="background:#eef7ec;border-color:#4f9d5d"></i>«data»</span>
  <span><i class="dot" style="background:#fdf6e3;border-color:#b78a2f"></i>«enum»</span>
  <span><i class="dot" style="background:#fdecec;border-color:#c05a5a"></i>«exception»</span>
  <span><i class="stroke"></i> extends / composition / aggregation</span>
  <span><i class="stroke dash"></i> implements</span>
  <span><i class="stroke dep"></i> dependency</span>
</div>
<p class="lede" style="margin-top:10px">ELK places dependencies above dependents; shell classes carry a dashed border. Regenerate with <code>arch render classes</code>.</p>
<p id="fail">The bundled graph renderer failed to start.</p>
{_vendor_scripts()}
<script>
const DATA = {json.dumps(datasets)};
const STYLE = [
  {{ selector: 'node', style: {{
      'shape': 'round-rectangle', 'width': 240, 'height': 92,
      'background-color': '#ffffff', 'border-color': '#64748b', 'border-width': 1.4,
      'label': 'data(label)', 'text-wrap': 'wrap', 'text-max-width': 220,
      'font-size': 13, 'text-valign': 'center', 'text-halign': 'center',
      'color': '#1e293b', 'text-outline-width': 0 }} }},
  {{ selector: 'node[stereotype = "interface"]', style: {{ 'background-color': '#e8f0fb', 'border-color': '#4a7bd0', 'border-width': 1.8 }} }},
  {{ selector: 'node[stereotype = "abstract"]', style: {{ 'background-color': '#f3ecfb', 'border-color': '#8b5cf6', 'border-width': 1.8 }} }},
  {{ selector: 'node[stereotype = "data"]', style: {{ 'background-color': '#eef7ec', 'border-color': '#4f9d5d' }} }},
  {{ selector: 'node[stereotype = "enum"]', style: {{ 'background-color': '#fdf6e3', 'border-color': '#b78a2f' }} }},
  {{ selector: 'node[stereotype = "exception"]', style: {{ 'background-color': '#fdecec', 'border-color': '#c05a5a' }} }},
  {{ selector: 'node[layer = "shell"]', style: {{ 'border-style': 'dashed', 'border-width': 1.8 }} }},
  {{ selector: 'edge', style: {{ 'width': 1.5, 'curve-style': 'bezier', 'line-color': '#475569',
      'target-arrow-shape': 'triangle', 'target-arrow-fill': 'hollow', 'target-arrow-color': '#475569',
      'arrow-scale': 1.6 }} }},
  {{ selector: 'edge[kind = "implements"]', style: {{ 'line-style': 'dashed', 'line-color': '#4a7bd0',
      'target-arrow-color': '#4a7bd0' }} }},
  {{ selector: 'edge[kind = "composition"]', style: {{ 'target-arrow-shape': 'none',
      'source-arrow-shape': 'diamond', 'source-arrow-fill': 'filled', 'source-arrow-color': '#475569' }} }},
  {{ selector: 'edge[kind = "aggregation"]', style: {{ 'target-arrow-shape': 'none',
      'source-arrow-shape': 'diamond', 'source-arrow-fill': 'hollow', 'source-arrow-color': '#475569' }} }},
  {{ selector: 'edge[kind = "dependency"]', style: {{ 'line-style': 'dashed', 'line-color': '#94a3b8',
      'target-arrow-shape': 'vee', 'target-arrow-color': '#94a3b8', 'opacity': 0.65 }} }},
  {{ selector: '.dimmed', style: {{ 'opacity': 0.08 }} }}
];
const LAYOUT = {{ name: 'elk', animate: false, elk: {{
  'elk.algorithm': 'layered', 'elk.direction': 'DOWN', 'elk.edgeRouting': 'ORTHOGONAL',
  'elk.layered.nodePlacement.strategy': 'NETWORK_SIMPLEX', 'elk.aspectRatio': '1.7',
  'elk.layered.spacing.nodeNodeBetweenLayers': '55', 'elk.spacing.nodeNode': '24',
  'elk.spacing.edgeNode': '18', 'elk.spacing.edgeEdge': '10' }} }};
if (typeof cytoscape === 'undefined') {{ document.getElementById('fail').style.display = 'block'; }}
else {{
  cytoscape.use(cytoscapeElk);
  const instances = {{}};
  window.__cys = instances;
  const panels = [...document.querySelectorAll('.panel')];
  const tabs = [...document.querySelectorAll('button.tab')];
  const info = document.getElementById('info');
  function build(index) {{
    if (instances[index]) return instances[index];
    const el = document.getElementById('cy-' + index);
    const cy = cytoscape({{ container: el, elements: DATA[index], style: STYLE, layout: {{ name: 'preset' }} }});
    function focus(elements) {{
      cy.elements().addClass('dimmed');
      elements.removeClass('dimmed');
    }}
    function clearFocus() {{ cy.elements().removeClass('dimmed'); }}
    cy.on('tap', 'node', ev => {{
      const d = ev.target.data();
      focus(ev.target.closedNeighborhood());
      info.innerHTML = `<b>${{d.name}}</b> · ${{d.stereotype}} · ${{d.module}}<br>methods: ${{d.methods}}`;
    }});
    cy.on('tap', 'edge', ev => {{
      const d = ev.target.data();
      focus(ev.target.connectedNodes().union(ev.target));
      info.innerHTML = `<b>${{d.source}}</b> → <b>${{d.target}}</b> · ${{d.detail}}`;
    }});
    cy.on('tap', ev => {{ if (ev.target === cy) {{ clearFocus(); info.innerHTML = ''; }} }});
    if (!document.getElementById('deps').checked) cy.edges('[kind="dependency"]').style('display', 'none');
    instances[index] = cy;
    // ELK lays out asynchronously; frame the view only once positions exist.
    cy.on('zoom', () => {{ const z = document.getElementById('zoom'); if (z) z.textContent = Math.round(cy.zoom() * 100) + '%'; }});
    cy.one('layoutstop', () => {{ frame(cy, el); cy.__framed = true; }});
    cy.layout(LAYOUT).run();
    return cy;
  }}
  let current = 0;
  function frame(cy, el) {{
    const bb = cy.elements().boundingBox();
    const fit = Math.min(el.clientWidth / (bb.w + 40), el.clientHeight / (bb.h + 40));
    cy.zoom(Math.min(1.15, fit));
    cy.center();
  }}
  function show(index) {{
    current = index;
    panels.forEach((p, i) => p.classList.toggle('active', i === index));
    tabs.forEach((t, i) => t.classList.toggle('active', i === index));
    const cy = build(index);
    cy.resize();
    if (cy.__framed) cy.resize();
  }}
  document.getElementById('zin').onclick = () => instances[current] && instances[current].zoom({{ level: instances[current].zoom() * 1.2, renderedPosition: {{ x: 400, y: 300 }} }});
  document.getElementById('zout').onclick = () => instances[current] && instances[current].zoom({{ level: instances[current].zoom() / 1.2, renderedPosition: {{ x: 400, y: 300 }} }});
  document.getElementById('zfit').onclick = () => {{ const cy = instances[current]; if (cy) {{ cy.fit(undefined, 20); }} }};
  tabs.forEach(t => t.addEventListener('click', () => show(Number(t.dataset.index))));
  document.getElementById('deps').addEventListener('change', ev => {{
    Object.values(instances).forEach(cy => cy.edges('[kind="dependency"]').style('display', ev.target.checked ? 'element' : 'none'));
  }});
  show(0);
}}
</script>
</body></html>
"""
    out.write_text(page, encoding="utf-8")
    print(f"wrote {out} ({len(page)} bytes, {len(diagrams or DIAGRAMS)} diagrams)")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(__import__("paths").PIPELINE), type=Path)
    parser.add_argument(
        "--out", default=str(__import__("paths").DOCS / "diagrams.html"), type=Path
    )
    args = parser.parse_args()
    render(args.root.resolve(), args.out.resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
