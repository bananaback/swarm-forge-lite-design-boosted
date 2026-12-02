"""Render the generated model as one self-contained HTML page.

No server, no framework, no network. The model is embedded as JSON and the
viewer is vanilla SVG driven by a few hundred lines of JavaScript.
"""

from __future__ import annotations

import json
from pathlib import Path

from model import (
    Document,
    Edge,
    Model,
    Node,
    combined_grade,
    crap_grade,
    mutation_grade,
    mutation_ratio,
)

TEMPLATE = Path(__file__).resolve().parent / "viewer.html"
ABSTRACT_MARKERS = {"abstract", "interface", "protocol", "abc"}


def _safe_json(data: object) -> str:
    """Serialize JSON safely for embedding inside an HTML <script> tag."""
    return (
        json.dumps(data, separators=(",", ":"))
        .replace("</", "<\\/")
        .replace("<script", "\\u003cscript")
        .replace("<!--", "<\\!--")
    )


def _internal_nodes(model: Model) -> list[Node]:
    """Return deduplicated project-internal nodes from nodes and packages."""
    foreign_ids = {node.id for node in model.foreign_classes} | set(model.foreign)
    seen: set[str] = set()
    result: list[Node] = []
    for node in [*model.nodes, *(cls for pkg in model.packages for cls in pkg.classes)]:
        if node.foreign or node.id in foreign_ids or node.id in seen:
            continue
        seen.add(node.id)
        result.append(node)
    return result


def _is_abstract_node(node: Node, implements_targets: set[str]) -> bool:
    """Detect whether a node represents an abstract class, Protocol, or interface."""
    if getattr(node, "abstract", False) or getattr(node, "is_abstract", False):
        return True
    stereotype = str(getattr(node, "stereotype", "") or "").lower()
    kind = str(getattr(node, "kind", "") or "").lower()
    if stereotype in ABSTRACT_MARKERS or kind in ABSTRACT_MARKERS:
        return True
    if node.id in implements_targets:
        return True
    for op in node.ops:
        if "." not in op.name:
            continue
        cls_name = op.name.split(".", 1)[0]
        if (
            cls_name == "ABC"
            or cls_name.startswith("Abstract")
            or cls_name.endswith(("Protocol", "Interface"))
        ):
            return True
    return False


def _tarjan_scc(node_ids: list[str], edges: list[Edge]) -> list[list[str]]:
    """Compute strongly connected components (cycles) using iterative Tarjan SCC."""
    id_set = set(node_ids)
    adj: dict[str, list[str]] = {nid: [] for nid in node_ids}
    self_loops: set[str] = set()
    for edge in edges:
        if edge.src not in id_set or edge.dst not in id_set:
            continue
        if edge.src == edge.dst:
            self_loops.add(edge.src)
        else:
            adj[edge.src].append(edge.dst)
    for nid, neighbors in adj.items():
        adj[nid] = sorted(set(neighbors))

    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    sccs: list[list[str]] = []

    for root in sorted(node_ids):
        if root in indices:
            continue
        call_stack: list[tuple[str, int]] = [(root, 0)]
        indices[root] = lowlink[root] = index_counter
        index_counter += 1
        stack.append(root)
        on_stack.add(root)

        while call_stack:
            node, pos = call_stack[-1]
            neighbors = adj[node]
            if pos < len(neighbors):
                call_stack[-1] = (node, pos + 1)
                nxt = neighbors[pos]
                if nxt not in indices:
                    indices[nxt] = lowlink[nxt] = index_counter
                    index_counter += 1
                    stack.append(nxt)
                    on_stack.add(nxt)
                    call_stack.append((nxt, 0))
                elif nxt in on_stack:
                    lowlink[node] = min(lowlink[node], indices[nxt])
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    lowlink[parent] = min(lowlink[parent], lowlink[node])
                if lowlink[node] == indices[node]:
                    comp: list[str] = []
                    while True:
                        member = stack.pop()
                        on_stack.remove(member)
                        comp.append(member)
                        if member == node:
                            break
                    if len(comp) > 1 or (len(comp) == 1 and comp[0] in self_loops):
                        sccs.append(sorted(comp))

    sccs.sort(key=lambda item: (len(item), item))
    return sccs


def _group_metrics(
    group_id: str,
    label: str,
    member_ids: set[str],
    internal_ids: set[str],
    edges: list[Edge],
    class_counts: dict[str, tuple[int, int]],
) -> dict:
    """Compute Uncle Bob Ca, Ce, I, A, D metrics for one package/namespace group."""
    afferent: set[str] = set()
    efferent: set[str] = set()
    for edge in edges:
        if (
            edge.src not in internal_ids
            or edge.dst not in internal_ids
            or edge.src == edge.dst
        ):
            continue
        if edge.src not in member_ids and edge.dst in member_ids:
            afferent.add(edge.src)
        elif edge.src in member_ids and edge.dst not in member_ids:
            efferent.add(edge.dst)
    ca = len(afferent)
    ce = len(efferent)
    nc = sum(class_counts[nid][0] for nid in member_ids if nid in class_counts)
    na = sum(class_counts[nid][1] for nid in member_ids if nid in class_counts)
    instability = round(ce / (ca + ce), 3) if (ca + ce) > 0 else 0.0
    abstractness = round(na / nc, 3) if nc > 0 else 0.0
    distance = round(abs(abstractness + instability - 1.0), 3)
    return {
        "id": group_id,
        "label": label,
        "ca": ca,
        "ce": ce,
        "instability": instability,
        "abstractness": abstractness,
        "distance": distance,
        "na": na,
        "nc": nc,
    }


def _compute_package_metrics(
    model: Model, internal_nodes: list[Node], abstract_map: dict[str, bool]
) -> dict[str, dict]:
    """Compute Uncle Bob package metrics across packages and namespace prefixes."""
    precomputed = getattr(model, "package_metrics", None)
    if isinstance(precomputed, dict) and precomputed:
        return dict(precomputed)

    internal_ids = {node.id for node in internal_nodes}
    class_counts: dict[str, tuple[int, int]] = {}
    for node in internal_nodes:
        total = int(getattr(node, "total_classes", 0) or 1)
        abst = int(
            getattr(node, "abstract_classes", 0)
            or (1 if abstract_map.get(node.id) else 0)
        )
        class_counts[node.id] = (total, min(abst, total))

    metrics: dict[str, dict] = {}
    for pkg in model.packages:
        members = {cls.id for cls in pkg.classes if cls.id in internal_ids}
        if members:
            metrics[pkg.id] = _group_metrics(
                pkg.id,
                pkg.label or pkg.id,
                members,
                internal_ids,
                model.edges,
                class_counts,
            )

    prefixes: dict[str, set[str]] = {}
    for node in internal_nodes:
        parts = node.id.split(".")
        for depth in range(1, len(parts) + 1):
            pref = ".".join(parts[:depth])
            prefixes.setdefault(pref, set()).add(node.id)
    for pref, members in sorted(prefixes.items()):
        if pref not in metrics:
            metrics[pref] = _group_metrics(
                pref,
                pref.rsplit(".", 1)[-1],
                members,
                internal_ids,
                model.edges,
                class_counts,
            )
    return metrics


def _node_dict(node: Node, mutation_present: bool, abstract: bool) -> dict:
    grade = (
        combined_grade(crap_grade(node.crap), mutation_grade(mutation_ratio(node)))
        if mutation_present
        else crap_grade(node.crap)
    )
    entry = {
        "id": node.id,
        "ns": node.ns,
        "name": node.name,
        "cc": node.cc,
        "coverage": node.coverage,
        "crap": node.crap,
        "grade": grade,
        "summary": node.summary.as_json() if node.summary else None,
        "killed": node.killed,
        "survived": node.survived,
        "gap": node.mut_gap,
        "fields": list(node.fields),
        "abstract": abstract,
        "ops": [
            {
                "name": op.name,
                "cc": op.cc,
                "coverage": op.coverage,
                "crap": op.crap,
            }
            for op in node.ops
        ],
    }
    stereotype = getattr(node, "stereotype", None)
    if stereotype:
        entry["stereotype"] = stereotype
    return entry


def payload(model: Model, proposals: list | None = None) -> dict:
    """Build JSON-serializable diagram payload enriched with Uncle Bob metrics and cycles."""
    internal_nodes = _internal_nodes(model)
    impl_targets = {edge.dst for edge in model.edges if edge.kind == "implements"}
    abstract_map = {
        node.id: _is_abstract_node(node, impl_targets) for node in internal_nodes
    }

    raw_cycles = getattr(model, "cycles", None)
    if raw_cycles:
        cycles = [
            sorted(str(item) for item in comp) for comp in raw_cycles if len(comp) >= 1
        ]
    else:
        cycles = _tarjan_scc([node.id for node in internal_nodes], model.edges)

    package_metrics = _compute_package_metrics(model, internal_nodes, abstract_map)

    packages_json = []
    for package in model.packages:
        pkg_data = package.as_json()
        for cls in pkg_data.get("classes", []):
            cls["abstract"] = abstract_map.get(cls["id"], False)
        packages_json.append(pkg_data)

    return {
        "title": model.title,
        "prefix": model.prefix,
        "order": model.order,
        "levels": model.levels,
        "proposals": proposals or [],
        "foreign": model.foreign,
        "mode": model.mode,
        "mutation_present": model.mutation_present,
        "packages": packages_json,
        "foreign_classes": [node.as_json() for node in model.foreign_classes],
        "nodes": [
            _node_dict(node, model.mutation_present, abstract_map.get(node.id, False))
            for node in model.nodes
        ],
        "edges": [
            {
                "from": edge.src,
                "to": edge.dst,
                "kind": edge.kind,
                "violating": edge.violating,
            }
            for edge in model.edges
        ],
        "cycles": cycles,
        "package_metrics": package_metrics,
    }


def document_payload(document: Document, proposals: list | None = None) -> dict:
    """Build JSON-serializable document payload across all diagrams."""
    return {
        "title": document.title,
        "diagrams": [
            payload(diagram, proposals if at == 0 else [])
            for at, diagram in enumerate(document.diagrams)
        ],
    }


def render_html(document: Document | Model, proposals: list | None = None) -> str:
    """Render a Document or Model into a self-contained HTML string."""
    doc = (
        Document(title=document.title, diagrams=[document])
        if isinstance(document, Model)
        else document
    )
    template = TEMPLATE.read_text(encoding="utf-8")
    data = _safe_json(document_payload(doc, proposals))
    return template.replace("/*__MODEL__*/", data)


def render(
    document: Document | Model, target: Path, proposals: list | None = None
) -> Path:
    """Write the self-contained viewer HTML to target and return its Path."""
    html = render_html(document, proposals)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(html, encoding="utf-8")
    return target
