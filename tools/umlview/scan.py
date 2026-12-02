"""Scan Python source into the generated model.

One node per module; functions and methods become ops; project imports become
dependency edges; anything else becomes a foreign library.
"""

from __future__ import annotations

import sys
from pathlib import Path

_PACK = Path(__file__).resolve().parents[2]
if str(_PACK) not in sys.path:
    sys.path.append(str(_PACK))

from model import KIND_RANK, Edge, Model, Node, Op
from policy import Policy, omitted
from tools.arch.metrics import strip_prefix
from tools.arch.scan import SKIP_PARTS, ScanResult, scan_sources


def _module_name(package: str, relative: Path) -> str:
    parts = list(relative.parts)
    parts[-1] = parts[-1][:-3]
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join([package, *parts]) if parts else package


def _resolve_relative(current_package: str, level: int, module: str | None) -> str:
    parts = current_package.split(".")
    keep = len(parts) - (level - 1)
    base = ".".join(parts[: max(keep, 0)])
    if module:
        return f"{base}.{module}" if base else module
    return base


def _collapse(names: set[str], prefixes: list[str]) -> list[str]:
    """Keep the longest listed foreign prefix under each import, as collapse-id does."""
    if not prefixes:
        return sorted(names)
    collapsed: set[str] = set()
    for name in names:
        matches = [
            prefix
            for prefix in prefixes
            if name == prefix or name.startswith(prefix + ".")
        ]
        if matches:
            collapsed.add(max(matches, key=len))
    return sorted(collapsed)


def _merge_edges(edges: list[Edge]) -> list[Edge]:
    """Keep the strongest kind per endpoint pair; preserve existing flags."""
    merged: dict[tuple[str, str], Edge] = {}
    for edge in edges:
        key = (edge.src, edge.dst)
        kept = merged.get(key)
        if kept is None:
            merged[key] = Edge(
                src=edge.src,
                dst=edge.dst,
                kind=edge.kind,
                violating=edge.violating,
                type_only=edge.type_only,
                lazy=edge.lazy,
            )
            continue
        violating = bool(kept.violating or edge.violating)
        type_only = bool(kept.type_only and edge.type_only)
        lazy = bool(kept.lazy and edge.lazy)
        kind = (
            edge.kind
            if KIND_RANK.get(edge.kind, 0) > KIND_RANK.get(kept.kind, 0)
            else kept.kind
        )
        merged[key] = Edge(
            src=edge.src,
            dst=edge.dst,
            kind=kind,
            violating=violating,
            type_only=type_only,
            lazy=lazy,
        )
    return [merged[key] for key in sorted(merged)]


def scan_with_raw(root: Path, policy: Policy) -> tuple[Model, ScanResult]:
    """Scan *root* once via ``tools.arch.scan`` and return ``(Model, ScanResult)``."""
    resolved = root.resolve()
    if not resolved.exists() or not any(
        not (SKIP_PARTS & set(p.parts)) for p in resolved.rglob("*.py")
    ):
        raise FileNotFoundError(f"no Python modules under {root}")

    raw = scan_sources(resolved)
    if not raw.modules:
        raise FileNotFoundError(f"no Python modules under {root}")

    package = resolved.name

    def strip(name: str) -> str:
        return strip_prefix(name, policy.prefix)

    kept_mods = [
        mod for mod in raw.modules.values() if not omitted(strip(mod.name), policy.omit)
    ]
    ids = {mod.name: strip(mod.name) for mod in kept_mods}

    nodes = [
        Node(
            id=ids[mod.name],
            ns=mod.name,
            name=ids[mod.name].rsplit(".", 1)[-1],
            ops=[Op(name=op_name) for op_name in mod.ops],
        )
        for mod in sorted(kept_mods, key=lambda m: ids[m.name])
        if ids[mod.name]
    ]

    edges: list[Edge] = []
    foreign_top: set[str] = set()
    foreign_links: list[tuple[str, str, bool, bool]] = []

    for mod_edge in raw.module_edges:
        source = ids.get(mod_edge.src)
        if not source:
            continue
        if not mod_edge.foreign:
            destination = ids.get(mod_edge.dst)
            if not destination or destination == source:
                continue
            edges.append(
                Edge(
                    src=source,
                    dst=destination,
                    type_only=mod_edge.type_only,
                    lazy=mod_edge.lazy,
                )
            )
            continue

        top_name = mod_edge.dst.split(".", 1)[0]
        foreign_top.add(top_name)
        if not policy.foreign:
            foreign_links.append((source, top_name, mod_edge.type_only, mod_edge.lazy))
        else:
            matches = [
                prefix
                for prefix in policy.foreign
                if mod_edge.dst == prefix
                or mod_edge.dst.startswith(prefix + ".")
                or top_name == prefix
                or top_name.startswith(prefix + ".")
            ]
            if matches:
                foreign_links.append(
                    (source, max(matches, key=len), mod_edge.type_only, mod_edge.lazy)
                )

    collapsed = _collapse(foreign_top, policy.foreign)
    allowed = set(collapsed)
    for source, target, tc, lz in foreign_links:
        if target in allowed:
            edges.append(Edge(src=source, dst=target, type_only=tc, lazy=lz))

    foreign_nodes = [
        Node(id=name, ns=name, name=name, foreign=True) for name in collapsed
    ]
    edges = _merge_edges(edges)
    omitted_pairs = {tuple(pair) for pair in policy.omit_edges if len(pair) == 2}
    if omitted_pairs:
        edges = [edge for edge in edges if (edge.src, edge.dst) not in omitted_pairs]

    model = Model(
        title=policy.title or package,
        prefix=policy.prefix,
        nodes=nodes,
        edges=edges,
        foreign=collapsed,
        foreign_classes=foreign_nodes,
        order=list(policy.order),
        levels=[list(level) for level in policy.levels],
    )
    return model, raw


def scan(root: Path, policy: Policy) -> Model:
    """Read every module under the policy root and build the model."""
    model, _ = scan_with_raw(root, policy)
    return model
