"""Robert C. Martin package & module coupling metrics (Ca, Ce, I, A, D, Zones, SDP).

Computes authentic Clean Architecture / Agile Software Development metrics:
- Ca: Afferent coupling (external internal-modules depending on this package)
- Ce: Efferent coupling (external internal-modules this package depends on)
- I:  Instability = Ce / (Ca + Ce); ``None`` when Ca + Ce == 0, because a group
      with no coupling in either direction has no measurable instability. It is
      *not* "maximally stable": nothing depends on it and it depends on nothing.
- A:  Abstractness = Na / Nc (Protocol + ABC classes / total classes, 0.0 if Nc == 0)
- D:  Distance from Main Sequence = |A + I - 1.0|; ``None`` when ``I`` is None
- Zones: Zone of Pain (A < 0.3 and I < 0.3 and Nc > 0),
         Zone of Uselessness (A > 0.7 and I > 0.7 and Nc > 0). A group with an
         undefined ``I`` is ``"normal"``: its position is unknown, not bad.
- SDP: Stable Dependencies Principle violations where I(src) + eps < I(dst);
       compared only between groups that both have a defined instability.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from .scan import ModuleInfo, ScanResult

ABSTRACT_STEREOTYPES = frozenset({"interface", "abstract"})

#: Answer for a path that matches neither configured list. Documented, stable,
#: and deliberately *not* "core": silently calling an unlisted path core is how
#: the old hardcoded detector hid misclassification.
UNCLASSIFIED_LAYER = "unclassified"

#: Layer label used when no ``layer_rules`` are configured (legacy behaviour).
LEGACY_LAYER_RULES: Mapping[str, tuple[str, ...]] = {
    "core_paths": (),
    "shell_paths": ("shell",),
}


def strip_prefix(name: str, prefix: str) -> str:
    """Strip a dotted namespace prefix cleanly when present."""
    if not prefix:
        return name
    if name == f"{prefix}.__init__":
        return name
    if name.startswith(prefix + "."):
        return name[len(prefix) + 1 :]
    return name


def _path_segments(value: str) -> tuple[str, ...]:
    """Normalize a slash/dotted path rule into comparable path segments."""
    text = str(value).strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = text.strip("/")
    if not text:
        return ()
    text = text.removesuffix(".py")
    if "/" not in text and "." in text:
        text = text.replace(".", "/")
    return tuple(part for part in text.split("/") if part)


def _rule_matches(rel_parts: tuple[str, ...], rule: str) -> bool:
    """True when *rule*'s segments appear contiguously in *rel_parts*."""
    wanted = _path_segments(rule)
    if not wanted or len(wanted) > len(rel_parts):
        return False
    width = len(wanted)
    return any(
        rel_parts[start : start + width] == wanted
        for start in range(len(rel_parts) - width + 1)
    )


def _normalized_layer_rules(
    layer_rules: Mapping[str, Any] | None,
) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    """Return ``(shell_rules, core_rules)`` or ``None`` for legacy behaviour."""
    if not layer_rules:
        return None
    core = tuple(str(rule) for rule in layer_rules.get("core_paths") or ())
    shell = tuple(str(rule) for rule in layer_rules.get("shell_paths") or ())
    if not core and not shell:
        return None
    return shell, core


def layer_of_path(
    rel_path: str,
    layer_rules: Mapping[str, Any] | None = None,
    *,
    fallback: str = UNCLASSIFIED_LAYER,
) -> str:
    """Classify one relative source path as ``"shell"``, ``"core"`` or *fallback*.

    With no ``layer_rules`` the legacy rule applies: a path segment named
    ``shell`` is shell, everything else is core. With rules, ``shell_paths`` is
    matched before ``core_paths`` so a path matching both (``shell/domain``) is
    shell — the conservative answer for the Dependency Rule — and a path that
    matches neither list is *fallback* (``"unclassified"`` by default) rather
    than being silently claimed as core.
    """
    rel_parts = _path_segments(rel_path)
    rules = _normalized_layer_rules(layer_rules)
    if rules is None:
        return "shell" if "shell" in rel_parts else "core"
    shell_rules, core_rules = rules
    if any(_rule_matches(rel_parts, rule) for rule in shell_rules):
        return "shell"
    if any(_rule_matches(rel_parts, rule) for rule in core_rules):
        return "core"
    return fallback


def _group_name(
    mod: ModuleInfo,
    *,
    prefix: str,
    group_by: str,
    subsystem_map: Mapping[str, str] | None = None,
    layer_rules: Mapping[str, Any] | None = None,
) -> str:
    stripped = strip_prefix(mod.name, prefix)
    if group_by == "subsystem" and subsystem_map:
        for pkg_prefix, label in subsystem_map.items():
            if mod.rel_path == pkg_prefix or mod.rel_path.startswith(pkg_prefix + "/"):
                return label
            dotted = pkg_prefix.replace("/", ".").removesuffix(".py")
            if stripped == dotted or stripped.startswith(dotted + "."):
                return label
    if group_by == "layer":
        return layer_of_path(mod.rel_path, layer_rules)
    if group_by == "package":
        if mod.is_init:
            pkg = strip_prefix(mod.package, prefix)
        else:
            pkg = strip_prefix(mod.package, prefix)
        return pkg or stripped.split(".", 1)[0]
    if group_by == "module":
        return stripped
    # Default: "segment" (top-level component under prefix)
    return stripped.split(".", 1)[0]


def _zone(abstractness: float, instability: float | None, nc: int) -> str:
    if nc <= 0 or instability is None:
        return "normal"
    if abstractness < 0.3 and instability < 0.3:
        return "pain"
    if abstractness > 0.7 and instability > 0.7:
        return "uselessness"
    return "normal"


def _mean(values: Sequence[float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 4)


def _compute_groups(
    scan_result: ScanResult,
    group_members: dict[str, list[str]],
    *,
    ignore_type_only: bool = False,
    sdp_eps: float = 1e-6,
    group_by: str = "segment",
) -> dict[str, Any]:
    internal_edges = [
        edge
        for edge in scan_result.module_edges
        if not edge.foreign
        and edge.src in scan_result.modules
        and edge.dst in scan_result.modules
        and (not ignore_type_only or not edge.type_only)
    ]

    mod_to_group: dict[str, str] = {}
    for gname, mods in group_members.items():
        for mod_name in mods:
            mod_to_group[mod_name] = gname

    # Count Na and Nc per module.
    na_by_mod: dict[str, int] = {}
    nc_by_mod: dict[str, int] = {}
    for cls in scan_result.classes.values():
        nc_by_mod[cls.module] = nc_by_mod.get(cls.module, 0) + 1
        if cls.stereotype in ABSTRACT_STEREOTYPES:
            na_by_mod[cls.module] = na_by_mod.get(cls.module, 0) + 1

    packages: dict[str, dict[str, Any]] = {}
    for gname in sorted(group_members):
        members = sorted(group_members[gname])
        member_set = set(members)
        afferent = {
            edge.src
            for edge in internal_edges
            if edge.src not in member_set and edge.dst in member_set
        }
        efferent = {
            edge.dst
            for edge in internal_edges
            if edge.src in member_set and edge.dst not in member_set
        }
        ca = len(afferent)
        ce = len(efferent)
        # No coupling in either direction means instability is undefined, not zero.
        instability: float | None = round(ce / (ca + ce), 4) if (ca + ce) > 0 else None
        na = sum(na_by_mod.get(m, 0) for m in members)
        nc = sum(nc_by_mod.get(m, 0) for m in members)
        abstractness = round(na / nc, 4) if nc > 0 else 0.0
        distance: float | None = (
            None
            if instability is None
            else round(abs(abstractness + instability - 1.0), 4)
        )
        packages[gname] = {
            "name": gname,
            "modules": members,
            "ca": ca,
            "ce": ce,
            "instability": instability,
            "na": na,
            "nc": nc,
            "abstractness": abstractness,
            "distance": distance,
            "zone": _zone(abstractness, instability, nc),
        }

    # SDP check across distinct groups
    group_edges: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for edge in internal_edges:
        sg = mod_to_group.get(edge.src)
        dg = mod_to_group.get(edge.dst)
        if sg and dg and sg != dg:
            group_edges.setdefault((sg, dg), []).append((edge.src, edge.dst))

    sdp_violations: list[dict[str, Any]] = []
    sdp_unrated: list[dict[str, Any]] = []
    for (sg, dg), edge_pairs in sorted(group_edges.items()):
        i_src = packages[sg]["instability"]
        i_dst = packages[dg]["instability"]
        if i_src is None or i_dst is None:
            # A group with no coupling has no instability to compare: an
            # undefined value is not a stability ordering, so it is not a
            # violation. It is reported separately for auditing.
            sdp_unrated.append(
                {
                    "from": sg,
                    "to": dg,
                    "edges": [f"{s} -> {d}" for s, d in sorted(set(edge_pairs))],
                }
            )
            continue
        if i_src + sdp_eps < i_dst:
            sdp_violations.append(
                {
                    "from": sg,
                    "to": dg,
                    "from_i": i_src,
                    "to_i": i_dst,
                    "delta": round(i_dst - i_src, 4),
                    "edges": [f"{s} -> {d}" for s, d in sorted(set(edge_pairs))],
                }
            )

    distances = [
        pkg["distance"] for pkg in packages.values() if pkg["distance"] is not None
    ]
    pain_count = sum(1 for pkg in packages.values() if pkg["zone"] == "pain")
    useless_count = sum(1 for pkg in packages.values() if pkg["zone"] == "uselessness")
    return {
        "group_by": group_by,
        "packages": packages,
        "sdp_violations": sdp_violations,
        "sdp_unrated": sdp_unrated,
        "summary": {
            "package_count": len(packages),
            "mean_distance": _mean(distances),
            "max_distance": max(distances) if distances else None,
            "scored_package_count": len(distances),
            "undefined_distance_count": len(packages) - len(distances),
            "pain_count": pain_count,
            "uselessness_count": useless_count,
            "sdp_violation_count": len(sdp_violations),
            "sdp_unrated_count": len(sdp_unrated),
        },
    }


def package_metrics(
    scan_result: ScanResult,
    *,
    prefix: str = "",
    group_by: str = "segment",
    groups: Mapping[str, Iterable[str]] | None = None,
    subsystems: Sequence[Mapping[str, Any] | tuple] | None = None,
    ignore_type_only: bool = False,
    sdp_eps: float = 1e-6,
    layer_rules: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute Robert C. Martin Ca/Ce/I/A/D metrics grouped by package/subsystem/layer.

    ``layer_rules`` (``{"core_paths": [...], "shell_paths": [...]}``) applies to
    ``group_by="layer"`` only; omitting it keeps the legacy core/shell split.
    """
    if groups is not None:
        group_members: dict[str, list[str]] = {
            name: sorted(m for m in members if m in scan_result.modules)
            for name, members in groups.items()
        }
    else:
        subsystem_map: dict[str, str] = {}
        if subsystems:
            for entry in subsystems:
                if isinstance(entry, dict):
                    label = str(entry.get("label", ""))
                    pkgs = entry.get("packages", ())
                else:
                    label = str(entry[1])
                    pkgs = entry[2]
                for pkg in pkgs:
                    subsystem_map[str(pkg)] = label

        group_members = {}
        for mod_name, mod in scan_result.modules.items():
            gname = _group_name(
                mod,
                prefix=prefix,
                group_by=group_by,
                subsystem_map=subsystem_map,
                layer_rules=layer_rules,
            )
            group_members.setdefault(gname, []).append(mod_name)

    return _compute_groups(
        scan_result,
        group_members,
        ignore_type_only=ignore_type_only,
        sdp_eps=sdp_eps,
        group_by=group_by,
    )


def module_metrics(
    scan_result: ScanResult,
    *,
    prefix: str = "",
    ignore_type_only: bool = False,
    sdp_eps: float = 1e-6,
    layer_rules: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute Robert C. Martin Ca/Ce/I/A/D metrics at single-module granularity."""
    return package_metrics(
        scan_result,
        prefix=prefix,
        group_by="module",
        ignore_type_only=ignore_type_only,
        sdp_eps=sdp_eps,
        layer_rules=layer_rules,
    )


def _fmt_metric(value: float | None, width: int, places: int = 2) -> str:
    """Right-align a metric, rendering ``N/A`` when the value is undefined."""
    if value is None:
        return f"{'N/A':>{width}}"
    return f"{value:>{width}.{places}f}"


def _fmt_summary(value: float | None) -> str:
    """Format a summary aggregate for ``key=value`` prose (no padding)."""
    return "N/A" if value is None else f"{value:.2f}"


def format_metrics_table(report: Mapping[str, Any]) -> str:
    """Format package metrics and SDP violations as a compact aligned table."""
    packages: Mapping[str, Mapping[str, Any]] = report.get("packages", {})
    if not packages:
        return "(no packages)"
    name_w = max([16, *(len(name) for name in packages)])
    header = (
        f"{'Package':<{name_w}}  {'Ca':>3}  {'Ce':>3}  {'I':>5}  "
        f"{'Na':>3}  {'Nc':>3}  {'A':>5}  {'D':>5}  Zone"
    )
    sep = "-" * len(header)
    lines = [header, sep]
    for name in sorted(packages):
        pkg = packages[name]
        lines.append(
            f"{name:<{name_w}}  {pkg['ca']:>3}  {pkg['ce']:>3}  "
            f"{_fmt_metric(pkg['instability'], 5)}  "
            f"{pkg['na']:>3}  {pkg['nc']:>3}  "
            f"{_fmt_metric(pkg['abstractness'], 5)}  "
            f"{_fmt_metric(pkg['distance'], 5)}  {pkg['zone']}"
        )
    summary = report.get("summary", {})
    mean_d = _fmt_summary(summary.get("mean_distance"))
    max_d = _fmt_summary(summary.get("max_distance"))
    undefined = summary.get("undefined_distance_count", 0)
    lines.append(
        f"\nsummary: {summary.get('package_count', 0)} packages, "
        f"mean_D={mean_d}, "
        f"max_D={max_d}, "
        f"pain={summary.get('pain_count', 0)}, "
        f"uselessness={summary.get('uselessness_count', 0)}, "
        f"sdp_violations={summary.get('sdp_violation_count', 0)}"
        + (f", unscored={undefined}" if undefined else "")
    )
    unrated = report.get("sdp_unrated", [])
    for viol in report.get("sdp_violations", []):
        lines.append(
            f"  SDP: {viol['from']} (I={viol['from_i']:.2f}) -> "
            f"{viol['to']} (I={viol['to_i']:.2f})"
        )
    for skip in unrated:
        lines.append(
            f"  SDP skipped (undefined instability): {skip['from']} -> {skip['to']}"
        )
    return "\n".join(lines)


__all__ = [
    "ABSTRACT_STEREOTYPES",
    "LEGACY_LAYER_RULES",
    "UNCLASSIFIED_LAYER",
    "format_metrics_table",
    "layer_of_path",
    "module_metrics",
    "package_metrics",
    "strip_prefix",
]
