"""Uncle Bob architectural validators: Dependency Rule, ADP (Tarjan SCC), SDP, and policy rules.

One single-pass engine produces a structured report
(:func:`report_architecture`); :func:`validate_architecture` renders the same
findings as the flat ``"<category>: <detail>"`` strings the older CLIs print, so
both views can never disagree.

``TYPE_CHECKING`` handling is one decision, not three: module, package and class
cycles all honor the same ``ignore_type_only`` flag (``True`` — the default —
skips ``if TYPE_CHECKING:`` edges, because a forward-reference import cannot
create a runtime dependency cycle).
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from .metrics import layer_of_path, package_metrics, strip_prefix
from .scan import ClassEdge, ClassSymbol, ModuleEdge, ScanResult

ERROR = "error"
WARNING = "warning"

#: Canonical category -> the legacy flat label older CLIs printed. A category
#: with an empty label contributes its detail verbatim (the detail already
#: spells the rule). Keeping both makes the structured report and the legacy
#: ``validate_architecture`` strings two views of one pass.
LEGACY_LABELS: Mapping[str, str] = {
    "dependency_rule": "dependency rule",
    "unranked_module": "unranked module",
    "forbidden_foreign": "",
    "core_to_shell": "",
    "module_cycle": "module cycle",
    "package_cycle": "package cycle",
    "class_cycle": "class cycle",
    "sdp_violation": "sdp violation",
}


def _render(category: str, detail: str) -> str:
    """Render one finding the way the legacy flat problem strings read."""
    label = LEGACY_LABELS.get(category, category)
    return f"{label}: {detail}" if label else detail


def ranks(levels: Sequence[Sequence[str]]) -> dict[str, int]:
    """Map each namespace segment to its rank (smaller = inner)."""
    table: dict[str, int] = {}
    for rank_idx, group in enumerate(levels):
        for name in group:
            table[name] = rank_idx
    return table


def rank_of(node_id: str, table: Mapping[str, int]) -> int | None:
    """Resolve rank by exact id, else longest dotted prefix."""
    parts = node_id.split(".")
    for depth in range(len(parts), 0, -1):
        found = table.get(".".join(parts[:depth]))
        if found is not None:
            return found
    return None


def tarjan_scc(
    nodes: Iterable[str],
    edges: Iterable[tuple[str, str]],
) -> list[list[str]]:
    """Find non-trivial strongly connected components using iterative Tarjan's algorithm."""
    adj: dict[str, list[str]] = {node: [] for node in nodes}
    self_loops: set[str] = set()
    edge_sets: dict[str, set[str]] = {node: set() for node in adj}
    for src, dst in edges:
        if src not in edge_sets:
            edge_sets[src] = set()
            adj[src] = []
        if dst not in edge_sets:
            edge_sets[dst] = set()
            adj[dst] = []
        if src == dst:
            self_loops.add(src)
        else:
            edge_sets[src].add(dst)
    for node, targets in edge_sets.items():
        adj[node] = sorted(targets)

    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    on_stack: set[str] = set()
    scc_stack: list[str] = []
    sccs: list[list[str]] = []

    for start in sorted(adj):
        if start in indices:
            continue
        call_stack: list[tuple[str, int]] = [(start, 0)]
        indices[start] = lowlink[start] = index_counter
        index_counter += 1
        scc_stack.append(start)
        on_stack.add(start)

        while call_stack:
            node, pos = call_stack[-1]
            neighbors = adj[node]
            if pos < len(neighbors):
                call_stack[-1] = (node, pos + 1)
                nxt = neighbors[pos]
                if nxt not in indices:
                    indices[nxt] = lowlink[nxt] = index_counter
                    index_counter += 1
                    scc_stack.append(nxt)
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
                        member = scc_stack.pop()
                        on_stack.discard(member)
                        comp.append(member)
                        if member == node:
                            break
                    if len(comp) > 1 or comp[0] in self_loops:
                        sccs.append(sorted(comp))

    sccs.sort(key=lambda comp: (comp[0], len(comp)))
    return sccs


def _minimal_cycle(scc: list[str], adj: Mapping[str, set[str]]) -> list[str]:
    """Return the shortest simple cycle inside *scc* starting at ``scc[0]``."""
    if len(scc) == 1:
        return [scc[0], scc[0]]
    member_set = set(scc)
    start = scc[0]
    queue: deque[list[str]] = deque([[start]])
    visited: set[str] = set()
    while queue:
        path = queue.popleft()
        cur = path[-1]
        for nxt in sorted(adj.get(cur, ())):
            if nxt not in member_set:
                continue
            if nxt == start:
                return [*path, start]
            if nxt not in visited:
                visited.add(nxt)
                queue.append([*path, nxt])
    return [*scc, start]


def find_cycles(
    edges: Sequence[Any],
    *,
    nodes: Iterable[str] | None = None,
    ignore_type_only: bool = False,
    include_dependency: bool = True,
) -> list[list[str]]:
    """Run Tarjan SCC and return one minimal cycle path per cyclic SCC."""
    pairs: list[tuple[str, str]] = []
    node_set: set[str] = set(nodes) if nodes is not None else set()
    adj: dict[str, set[str]] = {}

    for edge in edges:
        if isinstance(edge, (ModuleEdge, ClassEdge)):
            if getattr(edge, "foreign", False):
                continue
            if ignore_type_only and edge.type_only:
                continue
            if (
                isinstance(edge, ClassEdge)
                and not include_dependency
                and edge.kind == "dependency"
            ):
                continue
            src, dst = edge.src, edge.dst
        elif isinstance(edge, tuple):
            if len(edge) == 2:
                src, dst = edge
            elif len(edge) >= 3:
                src, dst, kind = edge[0], edge[1], edge[2]
                if not include_dependency and kind == "dependency":
                    continue
            else:
                continue
        else:
            src = edge.src
            dst = edge.dst
            kind = getattr(edge, "kind", None)
            if ignore_type_only and getattr(edge, "type_only", False):
                continue
            if not include_dependency and kind == "dependency":
                continue
        node_set.add(src)
        node_set.add(dst)
        pairs.append((src, dst))
        adj.setdefault(src, set()).add(dst)

    sccs = tarjan_scc(node_set, pairs)
    return [_minimal_cycle(scc, adj) for scc in sccs]


def format_cycle(cycle: Sequence[str]) -> str:
    return " -> ".join(cycle)


def check_dependency_rule(
    edges: Sequence[Any],
    levels: Sequence[Sequence[str]],
    *,
    prefix: str = "",
    ignore_type_only: bool = False,
) -> list[tuple[str, str, str]]:
    """Validate the Dependency Rule across ALL edge kinds (no dependency exemption).

    Returns sorted list of ``(src_id, dst_id, kind)`` violating tuples where
    ``rank_of(src) < rank_of(dst)``.
    """
    table = ranks(levels)
    violations: list[tuple[str, str, str]] = []
    for edge in edges:
        if isinstance(edge, ModuleEdge):
            if edge.foreign or (ignore_type_only and edge.type_only):
                continue
            src = strip_prefix(edge.src, prefix)
            dst = strip_prefix(edge.dst, prefix)
            kind = "dependency"
        elif isinstance(edge, tuple):
            src = strip_prefix(edge[0], prefix)
            dst = strip_prefix(edge[1], prefix)
            kind = str(edge[2]) if len(edge) > 2 else "dependency"
        else:
            if getattr(edge, "foreign", False):
                continue
            if ignore_type_only and getattr(edge, "type_only", False):
                continue
            src = strip_prefix(edge.src, prefix)
            dst = strip_prefix(edge.dst, prefix)
            kind = str(getattr(edge, "kind", "dependency"))
        src_rank = rank_of(src, table)
        dst_rank = rank_of(dst, table)
        if src_rank is None or dst_rank is None:
            continue
        if src_rank < dst_rank:
            violations.append((src, dst, kind))
    violations.sort()
    return violations


def check_unranked(
    module_ids: Iterable[str],
    levels: Sequence[Sequence[str]],
    *,
    prefix: str = "",
) -> list[str]:
    """Return sorted module ids that have no rank in *levels*."""
    table = ranks(levels)
    unranked: list[str] = []
    for mod_id in module_ids:
        stripped = strip_prefix(mod_id, prefix)
        if rank_of(stripped, table) is None:
            unranked.append(stripped)
    return sorted(set(unranked))


def _scope_matches(stripped_id: str, rel_path: str, scope: str) -> bool:
    if stripped_id == scope or stripped_id.startswith(scope + "."):
        return True
    if scope in rel_path.split("/"):
        return True
    dotted_scope = scope.replace("/", ".").removesuffix(".py")
    return stripped_id == dotted_scope or stripped_id.startswith(dotted_scope + ".")


def check_forbid_foreign(
    scan_result: ScanResult,
    forbid_foreign_in: Mapping[str, Sequence[str]],
    *,
    prefix: str = "",
    ignore_type_only: bool = False,
) -> list[str]:
    """Check ``forbid_foreign_in`` policy rules against foreign imports."""
    if not forbid_foreign_in:
        return []
    problems: list[str] = []
    for edge in scan_result.module_edges:
        if not edge.foreign:
            continue
        if ignore_type_only and edge.type_only:
            continue
        mod = scan_result.modules.get(edge.src)
        if mod is None:
            continue
        stripped = strip_prefix(mod.name, prefix)
        for scope, libs in forbid_foreign_in.items():
            if not _scope_matches(stripped, mod.rel_path, scope):
                continue
            for lib in libs:
                if edge.dst == lib or edge.dst.startswith(lib + "."):
                    problems.append(
                        f"forbidden foreign import in {stripped}: {edge.dst} (rule: {scope})"
                    )
    return sorted(set(problems))


def check_class_layers(
    classes: Mapping[str, ClassSymbol],
    edges: Sequence[ClassEdge | tuple[str, str, str]],
    *,
    ignore_type_only: bool = False,
    layer_rules: Mapping[str, Any] | None = None,
) -> list[str]:
    """Check core -> shell Dependency Rule across ALL class edge kinds.

    ``layer_rules`` re-derives every class layer from its module path with the
    same rules ``metrics.layer_of_path`` uses; without it the scanner's own
    ``ClassSymbol.layer`` (``"shell"`` path segment, else core, plus any overlay
    override) decides.
    """

    def _layer(sym: ClassSymbol) -> str:
        if layer_rules:
            return layer_of_path(sym.module_path, layer_rules, fallback=sym.layer)
        return sym.layer

    problems: list[str] = []
    for edge in edges:
        if isinstance(edge, ClassEdge):
            if ignore_type_only and edge.type_only:
                continue
            src, dst, kind = edge.src, edge.dst, edge.kind
        else:
            src, dst, kind = edge[0], edge[1], edge[2]
        src_cls = classes.get(src)
        dst_cls = classes.get(dst)
        if src_cls is None or dst_cls is None:
            continue
        if _layer(src_cls) == "core" and _layer(dst_cls) == "shell":
            problems.append(f"core depends on shell: {src} -> {dst} ({kind})")
    return sorted(set(problems))


def find_package_cycles(
    scan_result: ScanResult,
    *,
    prefix: str = "",
    ignore_type_only: bool = True,
) -> list[list[str]]:
    """Tarjan SCC over top-level packages of the scanned modules."""
    mod_edges = [
        (strip_prefix(edge.src, prefix), strip_prefix(edge.dst, prefix))
        for edge in scan_result.module_edges
        if not edge.foreign
        and edge.src in scan_result.modules
        and edge.dst in scan_result.modules
        and (not ignore_type_only or not edge.type_only)
    ]
    pkg_edges = {
        (src.split(".", 1)[0], dst.split(".", 1)[0])
        for src, dst in mod_edges
        if src.split(".", 1)[0] != dst.split(".", 1)[0]
    }
    pkg_nodes = {m.split(".", 1)[0] for m in scan_result.modules}
    return find_cycles(sorted(pkg_edges), nodes=pkg_nodes)


def find_module_cycles(
    scan_result: ScanResult,
    *,
    prefix: str = "",
    ignore_type_only: bool = True,
) -> list[list[str]]:
    """Tarjan SCC over scanned modules (internal edges only)."""
    mod_edges = [
        (strip_prefix(edge.src, prefix), strip_prefix(edge.dst, prefix))
        for edge in scan_result.module_edges
        if not edge.foreign
        and edge.src in scan_result.modules
        and edge.dst in scan_result.modules
        and (not ignore_type_only or not edge.type_only)
    ]
    mod_nodes = [strip_prefix(m, prefix) for m in scan_result.modules]
    return find_cycles(mod_edges, nodes=mod_nodes)


def find_class_cycles(
    scan_result: ScanResult,
    *,
    ignore_type_only: bool = True,
) -> list[list[str]]:
    """Tarjan SCC over scanned classes, ``dependency`` edges included."""
    return find_cycles(
        scan_result.class_edges,
        nodes=scan_result.classes,
        ignore_type_only=ignore_type_only,
        include_dependency=True,
    )


def report_architecture(
    scan_result: ScanResult,
    *,
    levels: Sequence[Sequence[str]] = (),
    prefix: str = "",
    strict_unranked: bool = False,
    forbid_foreign_in: Mapping[str, Sequence[str]] | None = None,
    check_cycles: bool = True,
    sdp_check: bool = True,
    ignore_type_only: bool = True,
    layer_rules: Mapping[str, Any] | None = None,
    class_edges: Sequence[Any] | None = None,
    classes: Mapping[str, ClassSymbol] | None = None,
) -> dict[str, Any]:
    """Run every deterministic Uncle Bob rule once and return one report.

    This is the single pass behind ``sf arch check``: one ``ScanResult`` in, one
    structured report out. Callers that already hold a scan must never re-scan
    for a second rule.

    Categories are stable strings a consumer may key on:
    ``dependency_rule``, ``unranked_module``, ``forbidden_foreign``,
    ``module_cycle``, ``package_cycle``, ``class_cycle``, ``core_to_shell``,
    ``sdp_violation``.
    """
    findings: list[dict[str, str]] = []

    def add(category: str, detail: str, *, severity: str = ERROR) -> None:
        findings.append(
            {"category": category, "severity": severity, "detail": detail}
        )

    if levels:
        for src, dst, kind in check_dependency_rule(
            scan_result.module_edges,
            levels,
            prefix=prefix,
            ignore_type_only=ignore_type_only,
        ):
            add("dependency_rule", f"{src} -> {dst} ({kind})")

    if strict_unranked and levels:
        for mod_id in check_unranked(scan_result.modules, levels, prefix=prefix):
            add("unranked_module", mod_id)

    if forbid_foreign_in:
        for problem in check_forbid_foreign(
            scan_result,
            forbid_foreign_in,
            prefix=prefix,
            ignore_type_only=ignore_type_only,
        ):
            add("forbidden_foreign", problem)

    if class_edges is None:
        class_edges = scan_result.class_edges
    if classes is None:
        classes = scan_result.classes
    for problem in check_class_layers(
        classes,
        class_edges,
        ignore_type_only=ignore_type_only,
        layer_rules=layer_rules,
    ):
        add("core_to_shell", problem)

    if check_cycles:
        for cycle in find_module_cycles(
            scan_result, prefix=prefix, ignore_type_only=ignore_type_only
        ):
            add("module_cycle", format_cycle(cycle))
        for cycle in find_package_cycles(
            scan_result, prefix=prefix, ignore_type_only=ignore_type_only
        ):
            add("package_cycle", format_cycle(cycle))
        for cycle in find_class_cycles(
            scan_result, ignore_type_only=ignore_type_only
        ):
            add("class_cycle", format_cycle(cycle))

    metrics_report: dict[str, Any] | None = None
    if sdp_check:
        metrics_report = package_metrics(
            scan_result,
            prefix=prefix,
            ignore_type_only=ignore_type_only,
            layer_rules=layer_rules,
        )
        for viol in metrics_report["sdp_violations"]:
            add(
                "sdp_violation",
                f"{viol['from']} (I={viol['from_i']:.2f}) -> "
                f"{viol['to']} (I={viol['to_i']:.2f})",
            )

    findings.sort(key=lambda item: (item["category"], item["detail"]))
    return {
        "ok": not any(item["severity"] == ERROR for item in findings),
        "findings": findings,
        "problems": [
            _render(item["category"], item["detail"])
            for item in findings
            if item["severity"] == ERROR
        ],
        "warnings": [
            _render(item["category"], item["detail"])
            for item in findings
            if item["severity"] != ERROR
        ],
        "metrics": metrics_report,
        "summary": {
            "modules": len(scan_result.modules),
            "classes": len(scan_result.classes),
            "module_edges": len(scan_result.module_edges),
            "class_edges": len(scan_result.class_edges),
            "finding_count": len(findings),
            "error_count": sum(
                1 for item in findings if item["severity"] == ERROR
            ),
            "warning_count": sum(
                1 for item in findings if item["severity"] != ERROR
            ),
        },
    }


def validate_architecture(
    scan_result: ScanResult,
    *,
    levels: Sequence[Sequence[str]] = (),
    prefix: str = "",
    strict_unranked: bool = False,
    forbid_foreign_in: Mapping[str, Sequence[str]] | None = None,
    check_cycles: bool = False,
    sdp_check: bool = False,
    ignore_type_only: bool = False,
    layer_rules: Mapping[str, Any] | None = None,
) -> list[str]:
    """Run all requested Uncle Bob validations and return sorted problem strings.

    ``ignore_type_only`` defaults to ``False`` here for backwards compatibility
    with existing callers; the consolidated :func:`report_architecture` (and
    therefore ``sf arch check``) defaults to ``True``.
    """
    report = report_architecture(
        scan_result,
        levels=levels,
        prefix=prefix,
        strict_unranked=strict_unranked,
        forbid_foreign_in=forbid_foreign_in,
        check_cycles=check_cycles,
        sdp_check=sdp_check,
        ignore_type_only=ignore_type_only,
        layer_rules=layer_rules,
    )
    return sorted(set(report["problems"]))
