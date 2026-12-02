"""Robert C. Martin package & module coupling metrics (Ca, Ce, I, A, D, Zones, SDP).

Computes authentic Clean Architecture / Agile Software Development metrics:
- Ca: Afferent coupling (external internal-modules depending on this package)
- Ce: Efferent coupling (external internal-modules this package depends on)
- I:  Instability = Ce / (Ca + Ce) (0.0 when Ca + Ce == 0)
- A:  Abstractness = Na / Nc (Protocol + ABC classes / total classes, 0.0 if Nc == 0)
- D:  Distance from Main Sequence = |A + I - 1.0|
- Zones: Zone of Pain (A < 0.3 and I < 0.3 and Nc > 0),
         Zone of Uselessness (A > 0.7 and I > 0.7 and Nc > 0)
- SDP: Stable Dependencies Principle violations where I(src) + eps < I(dst)
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from .scan import ModuleInfo, ScanResult

ABSTRACT_STEREOTYPES = frozenset({"interface", "abstract"})


def strip_prefix(name: str, prefix: str) -> str:
    """Strip a dotted namespace prefix cleanly when present."""
    if not prefix:
        return name
    if name == f"{prefix}.__init__":
        return name
    if name.startswith(prefix + "."):
        return name[len(prefix) + 1 :]
    return name


def _group_name(
    mod: ModuleInfo,
    *,
    prefix: str,
    group_by: str,
    subsystem_map: Mapping[str, str] | None = None,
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
        return "shell" if "shell" in mod.rel_path.split("/") else "core"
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


def _zone(abstractness: float, instability: float, nc: int) -> str:
    if nc <= 0:
        return "normal"
    if abstractness < 0.3 and instability < 0.3:
        return "pain"
    if abstractness > 0.7 and instability > 0.7:
        return "uselessness"
    return "normal"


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
        instability = round(ce / (ca + ce), 4) if (ca + ce) > 0 else 0.0
        na = sum(na_by_mod.get(m, 0) for m in members)
        nc = sum(nc_by_mod.get(m, 0) for m in members)
        abstractness = round(na / nc, 4) if nc > 0 else 0.0
        distance = round(abs(abstractness + instability - 1.0), 4)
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
    for (sg, dg), edge_pairs in sorted(group_edges.items()):
        i_src = packages[sg]["instability"]
        i_dst = packages[dg]["instability"]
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

    distances = [pkg["distance"] for pkg in packages.values()]
    pain_count = sum(1 for pkg in packages.values() if pkg["zone"] == "pain")
    useless_count = sum(1 for pkg in packages.values() if pkg["zone"] == "uselessness")
    return {
        "group_by": group_by,
        "packages": packages,
        "sdp_violations": sdp_violations,
        "summary": {
            "package_count": len(packages),
            "mean_distance": round(sum(distances) / len(distances), 4)
            if distances
            else 0.0,
            "max_distance": max(distances) if distances else 0.0,
            "pain_count": pain_count,
            "uselessness_count": useless_count,
            "sdp_violation_count": len(sdp_violations),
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
) -> dict[str, Any]:
    """Compute Robert C. Martin Ca/Ce/I/A/D metrics grouped by package/subsystem/layer."""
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
) -> dict[str, Any]:
    """Compute Robert C. Martin Ca/Ce/I/A/D metrics at single-module granularity."""
    return package_metrics(
        scan_result,
        prefix=prefix,
        group_by="module",
        ignore_type_only=ignore_type_only,
        sdp_eps=sdp_eps,
    )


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
            f"{pkg['instability']:>5.2f}  {pkg['na']:>3}  {pkg['nc']:>3}  "
            f"{pkg['abstractness']:>5.2f}  {pkg['distance']:>5.2f}  {pkg['zone']}"
        )
    summary = report.get("summary", {})
    lines.append(
        f"\nsummary: {summary.get('package_count', 0)} packages, "
        f"mean_D={summary.get('mean_distance', 0.0):.2f}, "
        f"max_D={summary.get('max_distance', 0.0):.2f}, "
        f"pain={summary.get('pain_count', 0)}, "
        f"uselessness={summary.get('uselessness_count', 0)}, "
        f"sdp_violations={summary.get('sdp_violation_count', 0)}"
    )
    for viol in report.get("sdp_violations", []):
        lines.append(
            f"  SDP: {viol['from']} (I={viol['from_i']:.2f}) -> "
            f"{viol['to']} (I={viol['to_i']:.2f})"
        )
    return "\n".join(lines)
