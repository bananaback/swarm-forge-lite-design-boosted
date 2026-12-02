"""Command line for the generated diagram.

Every command is one surgical operation. An agent never has to read the model
or the HTML to change the diagram.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[2]
for _path in (str(PACK / "tools" / "shared"), str(PACK)):
    if _path not in sys.path:
        sys.path.append(_path)

import init as init_module
import ir as ir_module
import metrics as metrics_module
import packaged as packaged_module
import packconfig  # noqa: E402
import policy as policy_module
import render as render_module
import scan as scan_module
from model import Document, Model, grade, validate_model
from policy import Policy
from tools.arch.metrics import (  # noqa: E402
    format_metrics_table,
    package_metrics,
    strip_prefix,
)
from tools.arch.scan import scan_sources  # noqa: E402
from tools.arch.validate import (  # noqa: E402
    check_forbid_foreign,
    check_unranked,
    find_cycles,
    format_cycle,
)


def _config(args) -> dict:
    """Load the config the same way every other tool does."""
    try:
        return packconfig.load(PACK, override=getattr(args, "config", "") or None)
    except packconfig.ConfigError as error:
        raise SystemExit(f"umlview: {error}") from None


def _project(config: dict) -> dict:
    """Select the project exactly as tools/design/paths.py does."""
    try:
        name, _ = packconfig.select(config)
    except packconfig.ConfigError as error:
        raise SystemExit(f"umlview: {error}") from None
    return config["projects"][name]


def _design_policy(project_conf: dict) -> str:
    """The policy path for a project, in the new layout or the legacy one."""
    uml = project_conf.get("umlview", {})
    if uml.get("policy"):
        return uml["policy"]
    design_root = project_conf.get("design_root")
    return f"{design_root}/policy.json" if design_root else "umlview.json"


def _resolve(args) -> tuple[Path, Path, Path, Policy | None]:
    config = _config(args)
    project_conf = _project(config)
    project = (PACK / project_conf["project_root"]).resolve()
    uml = project_conf.get("umlview", {})
    policy_path = (project / _design_policy(project_conf)).resolve()
    out_dir = (
        project / uml.get("out", project_conf.get("artifacts_root", "tmp") + "/uml")
    ).resolve()
    policy = policy_module.Policy.read(policy_path) if policy_path.is_file() else None
    return project, out_dir, policy_path, policy


def _levels_for(policy: Policy | None, name: str) -> list[list[str]]:
    if not name:
        return policy.levels if policy is not None else []
    if policy is not None:
        for proposal in policy.proposals:
            if proposal.get("name") == name:
                return [
                    list(layer.get("nses", [])) for layer in proposal.get("layers", [])
                ]
    raise SystemExit(f"umlview: no proposal {name!r} in the policy")


def _model_path(out_dir: Path) -> Path:
    return out_dir / "model.json"


def _load_document(out_dir: Path) -> Document:
    path = _model_path(out_dir)
    if not path.is_file():
        raise SystemExit(f"umlview: no model at {path}; run `scan` first")
    return Document.read(path)


def _load_model(out_dir: Path) -> Model:
    document = _load_document(out_dir)
    if not document.diagrams:
        raise SystemExit("umlview: the document holds no diagrams")
    return document.diagrams[0]


def _write_policy(args) -> Policy:
    """Derive and write a policy from the code. Never called over an existing one."""
    project, _, policy_path, _ = _resolve(args)
    config = _config(args)
    root_rel = (
        getattr(args, "root", "") or _project(config).get("source_roots", ["."])[0]
    )
    root = (project / root_rel).resolve()
    title = getattr(args, "title", "") or root.name
    probe = Policy(title=title, root=root_rel, prefix=getattr(args, "prefix", "") or "")
    model = scan_module.scan(root, probe)
    prefix = getattr(args, "prefix", "") or init_module.derive_prefix(
        [node.ns for node in model.nodes]
    )
    if prefix != probe.prefix:
        probe.prefix = prefix
        model = scan_module.scan(root, probe)
    levels = init_module.derive_levels(model.nodes, model.edges)
    segments = sorted({node.id.split(".")[0] for node in model.nodes})
    order = [name for level in levels for name in level]
    order += sorted(set(segments) - set(order))
    policy = Policy(
        title=title,
        root=root_rel,
        prefix=prefix,
        order=order,
        levels=levels,
        foreign=model.foreign,
    )
    policy.write(policy_path)
    print(
        f"policy {policy_path.name}: prefix {prefix or '(none)'}  "
        f"segments {len(segments)}  levels {len(levels)}  foreign {len(model.foreign)}"
    )
    for at, level in enumerate(levels):
        print(f"  level {at}: {' '.join(level)}")
    return policy


def cmd_init(args) -> int:
    """Write the first policy from the code, the way the companion agent does."""
    _write_policy(args)
    return 0


def _attach_arch_metrics(
    model: Model, raw, prefix: str, *, ignore_type_only: bool = False
) -> None:
    report = package_metrics(raw, prefix=prefix, ignore_type_only=ignore_type_only)
    mod_edges = [
        (strip_prefix(edge.src, prefix), strip_prefix(edge.dst, prefix))
        for edge in raw.module_edges
        if not edge.foreign and (not ignore_type_only or not edge.type_only)
    ]
    mod_nodes = [strip_prefix(mod, prefix) for mod in raw.modules]
    pkg_edges = {
        (src.split(".", 1)[0], dst.split(".", 1)[0])
        for src, dst in mod_edges
        if src.split(".", 1)[0] != dst.split(".", 1)[0]
    }
    pkg_nodes = {m.split(".", 1)[0] for m in mod_nodes}
    model.arch_metrics = {
        **report,
        "module_cycles": [
            format_cycle(c) for c in find_cycles(mod_edges, nodes=mod_nodes)
        ],
        "package_cycles": [
            format_cycle(c) for c in find_cycles(sorted(pkg_edges), nodes=pkg_nodes)
        ],
        "class_cycles": [
            format_cycle(c)
            for c in find_cycles(
                raw.class_edges, nodes=raw.classes, ignore_type_only=True
            )
        ],
    }


def cmd_scan(args) -> int:
    project, out_dir, _, policy = _resolve(args)
    if policy is None:
        policy = _write_policy(args)
    root = (project / policy.root).resolve()
    model, raw = scan_module.scan_with_raw(root, policy)
    policy_module.apply_edge_kinds(model.edges, policy.edge_kinds)
    violations = policy_module.validate(
        model.nodes, model.edges, policy.levels, all_kinds=True
    )
    matched = metrics_module.attach(model, project / args.metrics, root.name)
    artifacts = (project / args.metrics).parent
    metrics_module.attach_mutation(model, artifacts / "mutate", root.name)
    _attach_arch_metrics(model, raw, policy.prefix)
    if policy.is_hierarchical:
        document = Document(title=model.title, diagrams=[model])
    else:
        document = packaged_module.build(policy, model)
    errors = [
        error for diagram in document.diagrams for error in validate_model(diagram)
    ]
    if errors:
        for error in errors:
            print(f"INVALID {error}")
        return 1
    document.to_path(_model_path(out_dir))
    print(
        f"diagrams {len(document.diagrams)}  nodes {len(model.nodes)}  "
        f"edges {len(model.edges)}  violations {len(violations)}  graded ops {matched}"
    )
    for edge in violations:
        print(f"VIOLATION {edge.src} -> {edge.dst}")
    return 0


def cmd_validate(args) -> int:
    project, out_dir, policy_path, policy = _resolve(args)
    raw = None
    if getattr(args, "cached", False):
        model = _load_model(out_dir)
    else:
        if policy is None:
            raise SystemExit(
                f"umlview: no policy at {policy_path}; run `init` or pass `--cached`"
            )
        root = (project / policy.root).resolve()
        model, raw = scan_module.scan_with_raw(root, policy)
        policy_module.apply_edge_kinds(model.edges, policy.edge_kinds)

    levels = _levels_for(policy, getattr(args, "proposal", "")) or model.levels
    violations = policy_module.validate(
        model.nodes, model.edges, levels, all_kinds=True
    )
    messages = [f"VIOLATION {edge.src} -> {edge.dst}" for edge in violations]

    strict = bool(getattr(args, "strict", False))
    strict_unranked = bool(
        strict
        or getattr(args, "strict_unranked", False)
        or (policy and policy.strict_unranked)
    )
    check_cycles = bool(
        strict
        or getattr(args, "policy_cycles", False)
        or (policy and policy.check_cycles)
    )
    sdp_check = bool(strict or (policy and policy.sdp_check))
    ignore_tc = bool(getattr(args, "ignore_type_only", False))
    prefix = policy.prefix if policy else model.prefix

    if strict_unranked and levels:
        for mod_id in check_unranked([node.id for node in model.nodes], levels):
            messages.append(f"VIOLATION unranked {mod_id}")

    if policy and policy.forbid_foreign_in:
        if raw is not None:
            for msg in check_forbid_foreign(
                raw,
                policy.forbid_foreign_in,
                prefix=prefix,
                ignore_type_only=ignore_tc,
            ):
                messages.append(f"VIOLATION {msg}")
        else:
            foreign_set = set(model.foreign)
            for edge in model.edges:
                if edge.dst not in foreign_set:
                    continue
                if ignore_tc and edge.type_only:
                    continue
                for scope, libs in policy.forbid_foreign_in.items():
                    if edge.src == scope or edge.src.startswith(scope + "."):
                        for lib in libs:
                            if edge.dst == lib or edge.dst.startswith(lib + "."):
                                messages.append(
                                    f"VIOLATION forbidden foreign import in {edge.src}: {edge.dst} (rule: {scope})"
                                )

    if check_cycles:
        internal_ids = {node.id for node in model.nodes}
        mod_edges = [
            (edge.src, edge.dst)
            for edge in model.edges
            if edge.src in internal_ids
            and edge.dst in internal_ids
            and (not ignore_tc or not edge.type_only)
        ]
        for cycle in find_cycles(mod_edges, nodes=internal_ids):
            messages.append(f"VIOLATION module cycle: {format_cycle(cycle)}")
        pkg_edges = {
            (src.split(".", 1)[0], dst.split(".", 1)[0])
            for src, dst in mod_edges
            if src.split(".", 1)[0] != dst.split(".", 1)[0]
        }
        pkg_nodes = {mid.split(".", 1)[0] for mid in internal_ids}
        for cycle in find_cycles(sorted(pkg_edges), nodes=pkg_nodes):
            messages.append(f"VIOLATION package cycle: {format_cycle(cycle)}")
        if raw is not None:
            for cycle in find_cycles(
                raw.class_edges, nodes=raw.classes, ignore_type_only=True
            ):
                messages.append(f"VIOLATION class cycle: {format_cycle(cycle)}")

    if sdp_check and raw is not None:
        report = package_metrics(raw, prefix=prefix, ignore_type_only=ignore_tc)
        for viol in report["sdp_violations"]:
            messages.append(
                f"VIOLATION sdp: {viol['from']} (I={viol['from_i']:.2f}) -> "
                f"{viol['to']} (I={viol['to_i']:.2f})"
            )

    for message in sorted(set(messages)):
        print(message)
    if not messages:
        print(f"ok  nodes {len(model.nodes)}  edges {len(model.edges)}")
    return 1 if messages else 0


def cmd_metrics(args) -> int:
    project, out_dir, _policy_path, policy = _resolve(args)
    if getattr(args, "cached", False):
        model = _load_model(out_dir)
        report = dict(model.arch_metrics)
        if not report:
            raise SystemExit("umlview: cached model has no arch_metrics; run `scan`")
    else:
        config = _config(args)
        root_rel = (
            policy.root
            if policy is not None
            else _project(config).get("source_roots", ["."])[0]
        )
        root = (project / root_rel).resolve()
        prefix = policy.prefix if policy is not None else ""
        raw = scan_sources(root)
        report = package_metrics(
            raw,
            prefix=prefix,
            group_by=args.group_by,
            ignore_type_only=args.ignore_type_only,
        )
        mod_edges = [
            (strip_prefix(edge.src, prefix), strip_prefix(edge.dst, prefix))
            for edge in raw.module_edges
            if not edge.foreign and (not args.ignore_type_only or not edge.type_only)
        ]
        mod_nodes = [strip_prefix(mod, prefix) for mod in raw.modules]
        pkg_edges = {
            (src.split(".", 1)[0], dst.split(".", 1)[0])
            for src, dst in mod_edges
            if src.split(".", 1)[0] != dst.split(".", 1)[0]
        }
        pkg_nodes = {m.split(".", 1)[0] for m in mod_nodes}
        report["module_cycles"] = [
            format_cycle(c) for c in find_cycles(mod_edges, nodes=mod_nodes)
        ]
        report["package_cycles"] = [
            format_cycle(c) for c in find_cycles(sorted(pkg_edges), nodes=pkg_nodes)
        ]
        report["class_cycles"] = [
            format_cycle(c)
            for c in find_cycles(
                raw.class_edges,
                nodes=raw.classes,
                ignore_type_only=args.ignore_type_only,
            )
        ]

    if args.json:
        print(json.dumps(report, indent=2))
        return 0
    print(format_metrics_table(report))
    for label, key in (
        ("module cycles", "module_cycles"),
        ("package cycles", "package_cycles"),
        ("class cycles", "class_cycles"),
    ):
        cycles = report.get(key) or []
        if cycles:
            print(f"\n{label}:")
            for cycle in cycles:
                print(f"  {cycle}")
    return 0


def cmd_load(args) -> int:
    """Read a hand-authored EDN or JSON IR into model.json."""
    _, out_dir, _, _ = _resolve(args)
    document = ir_module.load_document(Path(args.path).expanduser().resolve())
    errors = [
        error for diagram in document.diagrams for error in validate_model(diagram)
    ]
    if errors:
        for error in errors:
            print(f"INVALID {error}")
        return 1
    document.to_path(_model_path(out_dir))
    first = document.diagrams[0]
    print(
        f"loaded {args.path}: diagrams {len(document.diagrams)}  mode {first.mode}  "
        f"packages {len(first.packages)}  "
        f"classes {sum(len(package.classes) for package in first.packages)}  "
        f"edges {len(first.edges)}"
    )
    return 0


def cmd_render(args) -> int:
    _, out_dir, _, policy = _resolve(args)
    document = _load_document(out_dir)
    proposals = policy.proposals if policy is not None else []
    target = render_module.render(document, out_dir / "viewer.html", proposals)
    print(f"wrote {target}  ({target.stat().st_size // 1024} KiB)")
    return 0


def _children(model: Model, prefix: str) -> dict[str, list[str]]:
    children: dict[str, list[str]] = {}
    for node in model.nodes:
        if prefix and not node.id.startswith(prefix + "."):
            continue
        rest = node.id[len(prefix) + 1 :] if prefix else node.id
        head = rest.split(".", 1)[0]
        children.setdefault(head, []).append(node.id)
    return children


def _order_key(model: Model, name: str):
    position = model.order.index(name) if name in model.order else len(model.order)
    return position, name


def cmd_ls(args) -> int:
    _, out_dir, _, _ = _resolve(args)
    model = _load_model(out_dir)
    if args.violations:
        _, _, _, policy = _resolve(args)
        levels = _levels_for(policy, getattr(args, "proposal", "")) or model.levels
        violations = policy_module.validate(
            model.nodes, model.edges, levels, all_kinds=True
        )
        for edge in violations:
            print(f"{edge.src} -> {edge.dst}")
        return 1 if violations else 0
    children = _children(model, args.at or "")
    for name in sorted(children, key=lambda value: _order_key(model, value)):
        ids = children[name]
        full = f"{args.at}.{name}" if args.at else name
        leaf = ids == [full]
        count = len(ids)
        suffix = "" if leaf else f"/  ({count} module{'s' if count != 1 else ''})"
        print(f"{name}{suffix}")
    return 0


def cmd_show(args) -> int:
    _, out_dir, _, _ = _resolve(args)
    model = _load_model(out_dir)
    node = model.index().get(args.id)
    if node is None:
        raise SystemExit(f"umlview: no module {args.id}")
    print(f"{node.id}  ns {node.ns}")
    print(
        f"cc {node.cc}  coverage {node.coverage}  crap {node.crap}  grade {grade(node.crap)}"
    )
    for op in node.ops:
        print(f"  {op.name}  cc {op.cc}  cov {op.coverage}  crap {op.crap}")
    return 0


def cmd_policy(args) -> int:
    _, _, policy_path, policy = _resolve(args)
    if policy is None:
        raise SystemExit("umlview: no policy file; write one at the configured path")
    action = args.action
    if action == "order":
        policy.order = list(args.values)
    elif action == "level":
        while len(policy.levels) < args.rank:
            policy.levels.append([])
        level = policy.levels[args.rank - 1]
        for value in args.values:
            if value not in level:
                level.append(value)
    elif action == "foreign":
        for value in args.values:
            if value not in policy.foreign:
                policy.foreign.append(value)
    elif action == "omit":
        for value in args.values:
            if value not in policy.omit:
                policy.omit.append(value)
    elif action == "propose":
        if len(args.values) < 2:
            raise SystemExit("usage: policy propose NAME 'Label=a,b' ['Label=c'...]")
        name = args.values[0]
        layers = []
        for spec in args.values[1:]:
            label, _, members = spec.partition("=")
            if not members:
                members = label
            layers.append(
                {
                    "id": label.strip().lower().replace(" ", "-")
                    or f"layer-{len(layers)}",
                    "label": label.strip(),
                    "nses": [value for value in members.split(",") if value],
                }
            )
        policy.proposals = [p for p in policy.proposals if p.get("name") != name]
        policy.proposals.append({"name": name, "layers": layers, "omit": []})
    elif action == "edge-kind":
        if len(args.values) != 3:
            raise SystemExit("usage: policy edge-kind FROM TO KIND")
        policy.edge_kinds[f"{args.values[0]}->{args.values[1]}"] = args.values[2]
    else:
        print(json.dumps(policy.__dict__, indent=2))
        return 0
    policy.write(policy_path)
    print(f"policy {action}: {' '.join(args.values)}")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="umlview", description=__doc__)
    parser.add_argument(
        "--config",
        default="",
        help="config file; default: SWARM_CONFIG, pack.local.json, then pack.json",
    )
    parser.add_argument(
        "--metrics", default="", help="crap.edn relative to the project root"
    )
    commands = parser.add_subparsers(dest="command", required=True)

    initial = commands.add_parser("init", help="write the first policy from the code")
    initial.add_argument(
        "--root", default="", help="source tree, relative to the project"
    )
    initial.add_argument("--prefix", default="", help="namespace prefix to strip")
    initial.add_argument("--title", default="")
    loading = commands.add_parser(
        "load", help="authored IR (EDN or JSON) -> model.json"
    )
    loading.add_argument("path")
    commands.add_parser("scan", help="source + policy -> model.json")
    validating = commands.add_parser(
        "validate", help="dependency rule and policy checks; exit 1 on a violation"
    )
    validating.add_argument("--proposal", default="")
    validating.add_argument(
        "--cached",
        action="store_true",
        help="validate cached model.json instead of scanning source live",
    )
    validating.add_argument(
        "--strict",
        action="store_true",
        help="enable strict_unranked, cycle detection, and SDP checks",
    )
    validating.add_argument(
        "--policy-cycles",
        action="store_true",
        help="enable Tarjan SCC cycle detection on module/package/class graphs",
    )
    validating.add_argument(
        "--strict-unranked",
        action="store_true",
        help="flag modules that have no rank in policy.levels",
    )
    validating.add_argument(
        "--ignore-type-only",
        action="store_true",
        help="ignore edges originating inside `if TYPE_CHECKING:`",
    )
    metrics_cmd = commands.add_parser(
        "metrics", help="Robert C. Martin Ca/Ce/I/A/D metrics and cycles"
    )
    metrics_cmd.add_argument(
        "--group-by",
        default="segment",
        choices=("segment", "package", "layer"),
    )
    metrics_cmd.add_argument("--json", action="store_true")
    metrics_cmd.add_argument("--ignore-type-only", action="store_true")
    metrics_cmd.add_argument("--cached", action="store_true")
    commands.add_parser("render", help="model.json -> viewer.html")
    listing = commands.add_parser("ls", help="list children at a level")
    listing.add_argument("--at", default="")
    listing.add_argument("--violations", action="store_true")
    listing.add_argument("--proposal", default="")
    show = commands.add_parser("show", help="one module and its functions")
    show.add_argument("id")
    policy_parser = commands.add_parser("policy", help="edit the policy")
    policy_parser.add_argument(
        "action",
        choices=["show", "order", "level", "foreign", "omit", "edge-kind", "propose"],
    )
    policy_parser.add_argument("values", nargs="*")
    policy_parser.add_argument("--rank", type=int, default=0)

    args = parser.parse_args(argv)
    if not args.metrics:
        artifacts = _project(_config(args)).get("artifacts_root", "tmp")
        args.metrics = str(artifacts).rstrip("/") + "/.metrics/crap.edn"
    return {
        "init": cmd_init,
        "load": cmd_load,
        "scan": cmd_scan,
        "validate": cmd_validate,
        "metrics": cmd_metrics,
        "render": cmd_render,
        "ls": cmd_ls,
        "show": cmd_show,
        "policy": cmd_policy,
    }[args.command](args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
