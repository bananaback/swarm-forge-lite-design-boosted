#!/usr/bin/env python3
"""One design surface for agents: query, validate and render the two views.

There is no stored model. Every command scans the code and merges the authored
runtime model, so a query can never disagree with the source:

    arch check [--strict] [--ignore-type-only] [--json]
    arch classes ls|show|deps [--transitive]|validate|render
    arch runtime ls|show|validate|render
    arch render [classes|runtime|all]
    arch env

`arch check` is the single gate: it parses the ASTs once and runs every
deterministic Uncle Bob rule over that one scan — the Dependency Rule across all
edge kinds, Tarjan SCC (ADP) over modules/packages/classes, SDP + SAP/Main
Sequence metrics, `forbid_foreign_in` / `strict_unranked` policy, and the
runtime + docs validations. `arch audit` is the same engine with the legacy
aggregate defaults.

The project is chosen by the `PACK_PROJECT` environment variable, or by the
config's `default_project` when it is unset; `arch env` prints the resolution.
When `SWARM_WORKDIR` names an active worktree the source roots and class root
are re-anchored inside it, so a worktree check never reads the main checkout.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PACK = HERE.parents[1]
for _path in (str(HERE), str(PACK)):
    if _path not in sys.path:
        sys.path.append(_path)

import class_model as class_map  # noqa: E402
import overlay  # noqa: E402

_PATHS_ERROR: str | None = None
try:
    import paths  # noqa: E402
except SystemExit as _err:
    paths = None  # type: ignore[assignment]
    _PATHS_ERROR = str(_err)

import runtime_view  # noqa: E402
from tools.arch.metrics import (  # noqa: E402
    format_metrics_table,
    package_metrics,
)
from tools.arch.scan import ScanResult, scan_sources  # noqa: E402
from tools.arch.validate import (  # noqa: E402
    check_class_layers,
    find_class_cycles,
    find_module_cycles,
    find_package_cycles,
    find_cycles,
    format_cycle,
    report_architecture,
)

if paths is not None:
    if paths.SUBSYSTEMS:
        class_map.DIAGRAMS = paths.SUBSYSTEMS
    PIPELINE = paths.PIPELINE
    DOCS = paths.DOCS
    RUNTIME = paths.RUNTIME
    SPEC_DIR = paths.DOCS / "specs"
    SPECS = paths.SPECS
else:
    PIPELINE = Path()
    DOCS = Path()
    RUNTIME = Path()
    SPEC_DIR = Path()
    SPECS = {}
SECTIONS = (
    "Responsibility",
    "Structure",
    "Classes",
    "Flow",
    "Design rules",
    "Rejected",
)


def _overlay() -> dict:
    return overlay.load(paths.DESIGN)


def _workdir_root() -> Path | None:
    """Return the active worktree root from ``SWARM_WORKDIR``, when one is live.

    Workbench-owned gates export ``SWARM_WORKDIR`` to the ephemeral git
    worktree. A check must then read that tree and never the main checkout, or
    an agent verifies someone else's code.
    """
    raw = os.environ.get("SWARM_WORKDIR", "").strip()
    if not raw:
        return None
    candidate = Path(raw).expanduser()
    return candidate.resolve() if candidate.is_dir() else None


def _reanchor(path: Path, workdir: Path | None) -> Path:
    """Move *path* inside *workdir* when it lives under the main project root."""
    if workdir is None:
        return path
    try:
        project = paths.PROJECT.resolve()
    except (AttributeError, OSError):
        return path
    resolved = path.resolve()
    if resolved == project or resolved.is_relative_to(project):
        try:
            return (workdir / resolved.relative_to(project)).resolve()
        except ValueError:  # pragma: no cover - defensive; is_relative_to guards it
            return path
    return path


def _source_roots() -> list[Path]:
    """Source roots for a check, re-anchored into the active worktree."""
    workdir = _workdir_root()
    configured = [Path(root) for root in getattr(paths, "SOURCE_ROOTS", ())]
    roots = [_reanchor(root, workdir) for root in configured]
    if not roots:
        roots = [_reanchor(Path(paths.APP), workdir)]
    return [root for root in roots if root.exists()]


def _pipeline_root() -> Path:
    """Class tree root for a check, re-anchored into the active worktree."""
    return _reanchor(Path(PIPELINE), _workdir_root())


def _policy_path() -> Path:
    """Resolve the declarative policy: configured ``policy_file`` else design root.

    ``paths.POLICY`` already encodes the precedence (configured ``policy_file``,
    then ``<design_root>/policy.json``); the fallback here keeps a worktree check
    reading the worktree's own authored policy.
    """
    workdir = _workdir_root()
    configured = _reanchor(Path(paths.POLICY), workdir)
    if configured.is_file():
        return configured
    design_dir = _reanchor(Path(paths.DESIGN_DIR), workdir)
    return design_dir / "policy.json"


def _layer_rules() -> dict:
    """Per-project ``layer_rules`` (``core_paths`` / ``shell_paths``), or ``{}``.

    Read from the resolved project config when it exposes the v3 keys, else from
    the policy file, so both authored homes work. ``paths.py`` is owned by
    another task; this reads ``paths.CFG`` when present and tolerates its
    absence entirely.
    """
    cfg = getattr(paths, "CFG", None)
    if isinstance(cfg, dict):
        rules = cfg.get("layer_rules")
        if isinstance(rules, dict) and rules:
            return dict(rules)
    rules = getattr(paths, "LAYER_RULES", None)
    if isinstance(rules, dict) and rules:
        return dict(rules)
    policy_rules = _policy_data().get("layer_rules")
    return dict(policy_rules) if isinstance(policy_rules, dict) else {}


def _code_classes() -> dict[str, class_map.ClassInfo]:
    return {
        cid: info for cid, (_sub, info) in class_map.all_classes(PIPELINE, None).items()
    }


def _code_edges() -> list[tuple[str, str]]:
    edges: list[tuple[str, str]] = []
    for _label, (_number, _classes, sub_edges) in class_map.merged_qualified(
        PIPELINE, None
    ).items():
        for edge in sub_edges:
            edges.append((edge.src, edge.dst))
    return edges


def _labelled() -> dict[str, tuple[str, class_map.ClassInfo]]:
    return class_map.all_classes(PIPELINE, _overlay())


def _classes(
    labelled: dict[str, tuple[str, class_map.ClassInfo]],
) -> dict[str, class_map.ClassInfo]:
    return {cid: info for cid, (_sub, info) in labelled.items()}


def _edge_map() -> dict[str, list]:
    return {
        label: [(edge.src, edge.dst, edge.kind) for edge in edges]
        for label, (_n, _c, edges) in class_map.merged_qualified(
            PIPELINE, _overlay()
        ).items()
    }


def _cid(info: class_map.ClassInfo) -> str:
    return class_map.class_id(info)


def _lookup(classes, key: str):
    if key in classes:
        return classes[key]
    matches = [info for info in classes.values() if info.name == key]
    return matches[0] if len(matches) == 1 else None


def _edges(_classes):
    edges = []
    for sub_edges in _edge_map().values():
        edges.extend(sub_edges)
    return edges


def _require_tree() -> bool:
    """An absent tree, or one with no declared subsystems, must never look
    like a clean, empty project."""
    if not class_map.DIAGRAMS:
        print(f"no subsystems declared for project {paths.NAME!r} in config/pack.json")
        return False
    if PIPELINE.is_dir():
        return True
    print(f"no class tree for project {paths.NAME!r}: {PIPELINE}")
    return False


def cmd_classes_ls(args) -> int:
    if not _require_tree():
        return 1
    for cid, (subsystem, info) in sorted(_labelled().items()):
        if args.subsystem and subsystem != args.subsystem:
            continue
        if args.kind and info.stereotype != args.kind:
            continue
        if args.layer and info.layer != args.layer:
            continue
        if args.group and info.group != args.group:
            continue
        members = len(info.methods)
        module = info.module if info.module.endswith(".py") else info.module + ".py"
        print(
            f"{cid:58} {info.stereotype:10} {info.layer:5} {members} members  {module}"
        )
    return 0


def cmd_classes_show(args) -> int:
    labelled = _labelled()
    classes = _classes(labelled)
    info = _lookup(classes, args.id)
    if info is None:
        matches = [cid for cid, inf in classes.items() if inf.name == args.id]
        if matches:
            print(f"arch: {args.id!r} is ambiguous; use one of:", file=sys.stderr)
            for cid in sorted(matches):
                print(f"  {cid}", file=sys.stderr)
        else:
            print(f"arch: no class {args.id!r}", file=sys.stderr)
        return 1
    print(
        f"{info.name}  {class_map.STEREOTYPES[info.stereotype][0] or '«class»'}  {info.layer}  {info.module}.py"
    )
    print("  methods: " + (", ".join(info.methods) or "—"))
    cid = _cid(info)
    for src, dst, kind in _edges(classes):
        if src == cid or src == info.name:
            dst_name = classes[dst].name if dst in classes else dst.rsplit(".", 1)[-1]
            print(f"  out: {dst_name} ({kind})")
        elif dst == cid or dst == info.name:
            src_name = classes[src].name if src in classes else src.rsplit(".", 1)[-1]
            print(f"  in:  {src_name} ({kind})")
    return 0


def cmd_classes_deps(args) -> int:
    labelled = _labelled()
    classes = _classes(labelled)
    info = _lookup(classes, args.id)
    if info is None:
        matches = [cid for cid, inf in classes.items() if inf.name == args.id]
        if matches:
            print(f"arch: {args.id!r} is ambiguous; use one of:", file=sys.stderr)
            for cid in sorted(matches):
                print(f"  {cid}", file=sys.stderr)
        else:
            print(f"arch: no class {args.id!r}", file=sys.stderr)
        return 1
    cid = _cid(info)
    subsystem = labelled[cid][0]
    edges = _edge_map().get(subsystem, [])
    seen = {cid}
    frontier = [cid]
    rows = []
    while frontier:
        current = frontier.pop(0)
        for src, dst, kind in edges:
            if dst == current and src not in seen:
                seen.add(src)
                src_label = (
                    classes[src].name if src in classes else src.rsplit(".", 1)[-1]
                )
                via_label = (
                    classes[current].name
                    if current in classes
                    else current.rsplit(".", 1)[-1]
                )
                rows.append((src_label, kind, via_label))
                frontier.append(src)
        if not args.transitive:
            break
    for dependent, kind, via in rows:
        print(f"{dependent:44} {kind:12} via {via}")
    if not rows:
        print("(no dependents)")
    return 0


def layer_violations(classes, edges) -> list[str]:
    """The Dependency Rule: a core class must not name a shell class.

    Every edge is a source-code dependency — importing a shell module,
    constructing one, aggregating one, inheriting from one, implementing one — so
    the edge kind never exempts it. A class that genuinely belongs to the shell
    is declared so in the overlay; the rule itself is never narrowed.
    """
    problems = []
    for src, dst, edge_kind in edges:
        if src not in classes or dst not in classes:
            continue
        if classes[src].layer == "core" and classes[dst].layer == "shell":
            problems.append(f"core depends on shell: {src} -> {dst} ({edge_kind})")
    return problems


def _apply_overlay_layers_to_scan(
    scan_result, data: dict, roots: list[Path] | None = None
) -> None:
    annotations = data.get("annotations", {})
    if not annotations:
        return
    sub_prefixes: list[str] = []
    pipeline_resolved = PIPELINE.resolve()
    for base in roots or (paths.APP,):
        base_resolved = base.resolve()
        if pipeline_resolved != base_resolved and pipeline_resolved.is_relative_to(
            base_resolved
        ):
            sub_prefixes.append(
                pipeline_resolved.relative_to(base_resolved)
                .as_posix()
                .replace("/", ".")
            )
    for sym in scan_result.classes.values():
        rel_cid = f"{sym.module_path.replace('/', '.')}.{sym.name}"
        candidates = [sym.id, rel_cid]
        for sub_prefix in sub_prefixes:
            if rel_cid.startswith(sub_prefix + "."):
                candidates.append(rel_cid[len(sub_prefix) + 1 :])
        meta = next(
            (annotations.get(c) for c in candidates if annotations.get(c)), None
        )
        if meta and meta.get("layer"):
            sym.layer_override = meta["layer"]


def cmd_classes_validate(_args) -> int:
    if not _require_tree():
        return 1
    data = _overlay()
    problems = []
    total_classes = total_edges = 0
    _labelled_map: dict[str, class_map.ClassInfo] = {}
    for _label, (_number, classes, edges) in class_map.merged_qualified(
        PIPELINE, data
    ).items():
        _labelled_map.update(classes)
        total_classes += len(classes)
        total_edges += len(edges)
        raw_edges = [(edge.src, edge.dst, edge.kind) for edge in edges]
        for src, dst, _edge_kind in raw_edges:
            if src not in classes or dst not in classes:
                problems.append(f"dangling edge {src} -> {dst}")
        problems.extend(layer_violations(classes, raw_edges))
        for cycle in find_cycles(
            edges,
            nodes=classes,
            ignore_type_only=True,
            include_dependency=True,
        ):
            problems.append("cycle: " + format_cycle(cycle))

    # Cross-subsystem core -> shell checks across all declared subsystem classes.
    if PIPELINE.is_dir():
        full_scan = scan_sources(PIPELINE)
        _apply_overlay_layers_to_scan(full_scan, data)
        subsystem_classes = {
            cid: sym
            for cid, sym in full_scan.classes.items()
            if f"{sym.module_path.replace('/', '.')}.{sym.name}" in _labelled_map
        }
        problems.extend(
            check_class_layers(
                subsystem_classes, full_scan.class_edges, ignore_type_only=False
            )
        )

    code_ids = set(_code_classes())
    code_edges = set(_code_edges())
    for problem in overlay.validate(data, code_ids, code_edges):
        problems.append("overlay: " + problem)
    if problems:
        for problem in sorted(set(problems)):
            print("violation:", problem)
        return 1
    print(f"ok: {total_classes} classes, {total_edges} edges, 0 violations")
    return 0


def cmd_classes_render(_args) -> int:
    if not _require_tree():
        return 1
    class_map.render(PIPELINE, DOCS / "diagrams.html", _overlay(), project=paths.NAME)
    return 0


def _edge_arguments(args) -> tuple[str, str, str] | None:
    """Resolve an edge from either the flag form or the legacy positional form.

    Accepted shapes:
        classes add edge <from> <to>
        classes add edge <id> <from> <to>
        classes add edge --from <from> --to <to>
        classes add edge <id> --from <from> --to <to>
    """
    positionals = [
        value for value in (args.id, args.source, args.target) if value is not None
    ]
    if args.edge_from is not None or args.edge_to is not None:
        if args.edge_from is None or args.edge_to is None:
            print("arch: add edge needs both --from and --to", file=sys.stderr)
            return None
        if len(positionals) > 1:
            print(
                "arch: add edge takes at most one positional id with --from/--to",
                file=sys.stderr,
            )
            return None
        source, target = args.edge_from, args.edge_to
        edge_id = positionals[0] if positionals else None
    elif len(positionals) == 3:
        edge_id, source, target = positionals
    elif len(positionals) == 2:
        edge_id, source, target = None, positionals[0], positionals[1]
    else:
        print(
            "arch: add edge needs --from and --to, or <from> <to>, or <id> <from> <to>",
            file=sys.stderr,
        )
        return None
    return edge_id or f"{source}->{target}", source, target


def cmd_classes_add(args) -> int:
    data = _overlay()
    if args.what == "node":
        if not args.id:
            print("arch: add node requires an id", file=sys.stderr)
            return 1
        if args.source or args.target or args.edge_from or args.edge_to:
            print("arch: add node takes one id and no --from/--to", file=sys.stderr)
            return 1
        if args.subsystem not in {entry[1] for entry in class_map.DIAGRAMS}:
            print(f"arch: unknown subsystem {args.subsystem!r}", file=sys.stderr)
            return 1
        node = {
            "id": args.id,
            "subsystem": args.subsystem,
            "stereotype": args.stereotype,
            "layer": args.layer,
            "module": args.module or args.id.rsplit(".", 1)[0].replace(".", "/"),
            "note": args.note or "",
            "reason": args.reason or "",
            "since": overlay.today(),
        }
        overlay.add_node(data, node)
        overlay.save(paths.DESIGN, data)
        print(f"design: node recorded in {paths.DESIGN}")
    else:
        resolved = _edge_arguments(args)
        if resolved is None:
            return 1
        edge_id, source, target = resolved
        overlay.add_edge(
            data,
            {
                "id": edge_id,
                "from": source,
                "to": target,
                "kind": args.kind,
                "reason": args.reason or "",
                "since": overlay.today(),
            },
        )
        overlay.save(paths.DESIGN, data)
        print(f"design: edge {edge_id} recorded in {paths.DESIGN}")
    return 0


def cmd_classes_remove(args) -> int:
    data = _overlay()
    if args.what == "node":
        if not args.id:
            print("arch: remove node requires an id", file=sys.stderr)
            return 1
        ok = overlay.remove_node(data, args.id)
    else:
        edge_from = getattr(args, "edge_from", None)
        edge_to = getattr(args, "edge_to", None)
        if edge_from is not None or edge_to is not None:
            if edge_from is None or edge_to is None:
                print("arch: remove edge needs both --from and --to", file=sys.stderr)
                return 1
            ok = overlay.remove_edge(data, edge_from, edge_to)
        elif args.target is not None:
            ok = overlay.remove_edge(data, args.source, args.target)
        elif args.source is not None and args.id is not None:
            ok = overlay.remove_edge(data, args.id, args.source)
        elif args.id is not None:
            ok = overlay.remove_edge(data, "", None, edge_id=args.id)
        else:
            print(
                "arch: remove edge needs SRC DST, <id> SRC DST, or --from/--to",
                file=sys.stderr,
            )
            return 1
    if not ok:
        print(
            "arch: nothing removed (the overlay holds no such entry)", file=sys.stderr
        )
        return 1
    overlay.save(paths.DESIGN, data)
    print(f"design: {args.what} removed")
    return 0


def cmd_classes_annotate(args) -> int:
    data = _overlay()
    overlay.annotate(data, args.id, args.note, args.layer)
    overlay.save(paths.DESIGN, data)
    print(f"design: annotation recorded for {args.id}")
    return 0


def cmd_classes_diff(args) -> int:
    data = _overlay()
    code_ids = set(_code_classes())
    rows = overlay.diff(code_ids, set(_code_edges()), data)
    annotations = data.get("annotations", {})
    for class_id in sorted(annotations):
        if class_id not in code_ids:
            rows.append(f"stale overlay annotation: {class_id} has no class in code")
    for row in rows:
        print(row)
    if not rows:
        if annotations:
            print(f"(no design-only nodes or edges; {len(annotations)} annotations)")
        else:
            print("(overlay empty)")
    stale = any(row.startswith("stale") for row in rows)
    if args.strict and stale:
        return 1
    return 0


def _classes_in_tables(text: str) -> list[str]:
    """Class names taken from the `## Classes` tables, in any column layout.

    Specs place the class in the column whose header names it (`Class`); some
    tables lead with `Package` and put the class second. Only backticked
    CamelCase identifiers are classes: an all-caps constant written in the same
    table is not one, and is not the inverse check's business.
    """
    section = re.search(r"^## Classes\s*$(.*?)(?=^## |\Z)", text, re.M | re.S)
    if section is None:
        return []
    names: list[str] = []
    column: int | None = None
    for raw in section.group(1).splitlines():
        line = raw.strip()
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if column is None:
            column = next(
                (
                    index
                    for index, cell in enumerate(cells)
                    if re.fullmatch(r"\**\s*class\s*\**", cell, re.I)
                ),
                None,
            )
            continue
        if all(set(cell) <= set("-: ") for cell in cells):
            continue
        if column >= len(cells):
            continue
        for name in re.findall(r"`(_?[A-Z][A-Za-z0-9]*)`", cells[column]):
            if name.isupper():
                continue
            names.append(name)
    return names


def docs_problems(
    spec_dir: Path,
    labelled: dict[str, tuple[str, object]],
    declared: set[str] | None = None,
) -> list[str]:
    problems = []
    known = {info.name for _sub, info in labelled.values()} | set(declared or ())
    covered: dict[str, set[str]] = {}
    for filename, subsystem in SPECS.items():
        path = spec_dir / filename
        if not path.is_file():
            problems.append(f"{filename}: missing")
            continue
        text = path.read_text(encoding="utf-8")
        heads = re.findall(r"^## (.+)$", text, re.M)
        missing = [section for section in SECTIONS if section not in heads]
        if missing:
            problems.append(f"{filename}: missing sections {', '.join(missing)}")
        body = re.sub(r"^Behavior:.*$", "", text, flags=re.M)
        if re.search(r"tests/|\btest_[a-z]|\bAC\d|\bR\d+\b", body):
            problems.append(
                f"{filename}: mentions tests, acceptance or requirement ids"
            )
        for module_path in sorted(set(re.findall(r"`([a-z_/]+\.py)`", text))):
            # A spec that names a module which does not exist sends the next reader
            # to a file they cannot open, and the class check cannot see placement.
            # Specs write module paths relative to either their subsystem package or
            # the app root, so both spellings are accepted; only a path that exists
            # nowhere under the app root is a defect.
            wanted = module_path.split("/")
            if not any(
                found.parts[-len(wanted) :] == tuple(wanted)
                for found in paths.APP.rglob(Path(module_path).name)
            ):
                problems.append(
                    f"{filename}: names a module that does not exist: {module_path}"
                )
        for name in sorted(set(_classes_in_tables(text))):
            # The forward check proves every code class is described. This is
            # the converse: a row that names a class the code does not have and
            # the overlay does not declare sends the reader to a class that does
            # not exist either — the legend and the model disagree.
            if name not in known:
                problems.append(
                    f"{filename}: names a class that does not exist: {name}"
                )
        entry = covered.setdefault(subsystem, [set(), []])
        entry[0].update(re.findall(r"`([A-Z][A-Za-z0-9]+)`", text))
        entry[1].append(text)
    for subsystem, (_names, texts) in covered.items():
        combined = "\n".join(texts)
        expected = {
            info.name
            for _cid, (sub, info) in labelled.items()
            if sub == subsystem and not info.name.startswith("_")
        }
        absent = sorted(
            name
            for name in expected
            if not re.search(rf"\b{re.escape(name)}\b", combined)
        )
        if absent:
            problems.append(f"{subsystem}: classes not described: {', '.join(absent)}")
    return problems


def cmd_docs_validate(_args) -> int:
    if not _require_tree():
        return 1
    if not SPECS:
        print(f"no specs declared for project {paths.NAME!r} in config/pack.json")
        return 1
    if not SPEC_DIR.is_dir():
        print(f"no specs directory: {SPEC_DIR}")
        return 1
    data = _overlay()
    declared = {node["id"].rsplit(".", 1)[-1] for node in data.get("nodes", [])}
    problems = docs_problems(SPEC_DIR, class_map.all_classes(PIPELINE, data), declared)
    if problems:
        for problem in problems:
            print("violation:", problem)
        return 1
    print(f"ok: {len(SPECS)} specs, every class described, no test references")
    return 0


def _runtime():
    if not RUNTIME.is_file():
        raise SystemExit(f"no runtime model for project {paths.NAME!r}: {RUNTIME}")
    return json.loads(RUNTIME.read_text(encoding="utf-8"))


def cmd_runtime_ls(_args) -> int:
    data = _runtime()
    for node in data["nodes"]:
        print(
            f"{node['id']:18} {node['tone']:9} {node['label']:24} {node.get('sub', '')}"
        )
    return 0


def cmd_runtime_show(args) -> int:
    data = _runtime()
    node = next((n for n in data["nodes"] if n["id"] == args.id), None)
    if node is None:
        print(f"arch: no runtime node {args.id!r}", file=sys.stderr)
        return 1
    print(f"{node['label']}  {node['tone']}  {node.get('sub', '')}")
    for edge in data["edges"]:
        if edge["from"] == args.id:
            print(f"  out: {edge['to']} ({edge['kind']})")
        if edge["to"] == args.id:
            print(f"  in:  {edge['from']} ({edge['kind']})")
    return 0


def runtime_problems(data: dict, pipeline: Path) -> list[str]:
    ids = [n["id"] for n in data["nodes"]]
    problems = []
    if len(ids) != len(set(ids)):
        problems.append("duplicate runtime node id")
    known = set(ids) | {z.get("id") for z in data.get("zones", [])}
    for edge in data["edges"]:
        if edge["from"] not in known:
            problems.append(f"edge from unknown node {edge['from']}")
        if edge["to"] not in known:
            problems.append(f"edge to unknown node {edge['to']}")
    packages = {
        p.name for p in pipeline.iterdir() if p.is_dir() and not p.name.startswith("__")
    }
    boxed = {n["package"] for n in data["nodes"] if n.get("package")}
    missing = sorted(packages - boxed)
    if missing:
        problems.append("code subsystems with no box: " + ", ".join(missing))
    return problems


def cmd_runtime_validate(_args) -> int:
    data = _runtime()
    ids = [n["id"] for n in data["nodes"]]
    problems = runtime_problems(data, PIPELINE)
    if problems:
        for problem in problems:
            print("violation:", problem)
        return 1
    print(
        f"ok: {len(ids)} boxes, {len(data['edges'])} edges, every code subsystem boxed"
    )
    return 0


def cmd_runtime_render(_args) -> int:
    runtime_view.render(RUNTIME, DOCS / "ARCHITECTURE.html", project=paths.NAME)
    return 0


def cmd_render(args) -> int:
    if args.view in ("classes", "all"):
        cmd_classes_render(None)
    if args.view in ("runtime", "all"):
        cmd_runtime_render(None)
    return 0


def cmd_env(_args) -> int:
    """Print the resolved project, so a report can prove which one it ran against."""
    runtime = "present" if RUNTIME.is_file() else "missing"
    origin = paths.SOURCE
    if origin == "default_project":
        origin = f"default_project ({paths.SELECTOR_ENV} unset)"
    print(f"config:       {paths.CONFIG_PATH}")
    print(f"project:      {paths.NAME}")
    print(f"selected by:  {origin}")
    print(f"project_root: {paths.PROJECT}")
    print(f"app:          {paths.APP}")
    print(f"class_root:   {paths.PIPELINE}")
    print(f"docs:         {paths.DOCS}")
    print(f"design:       {paths.DESIGN_DIR}")
    print(f"runtime:      {paths.RUNTIME} ({runtime})")
    print(f"tmp:          {paths.ARTIFACTS}")
    print(f"specs:        {len(SPECS)} declared")
    if paths.LEGACY_DESIGN:
        print(
            "warning:      legacy design path; set design_root to move the "
            "design into the project"
        )
    return 0


def _policy_data() -> dict:
    """Read the declarative policy, preferring the active worktree's copy."""
    path = _policy_path()
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            print(f"arch: cannot read policy {path}: {error}", file=sys.stderr)
            return {}
    return {}


def _scan_once(roots: list[Path] | None = None) -> ScanResult:
    """Parse the project's ASTs exactly once, for every rule in one command."""
    return scan_sources(roots if roots is not None else _source_roots())


def _policy_defaults(policy: dict, *, strict: bool) -> dict:
    """Policy switches, with the three historically-defaulted-off gates ON.

    All three used to default to ``False`` in the retired module-grade CLI,
    which silently skipped the two rules that actually catch architectural rot.
    They are enabled here; an explicit ``false`` in the policy still wins, so a
    project can opt out deliberately.
    """
    forbid = policy.get("forbid_foreign_in")
    return {
        "check_cycles": bool(policy.get("check_cycles", True) or strict),
        "sdp_check": bool(policy.get("sdp_check", True) or strict),
        "strict_unranked": bool(policy.get("strict_unranked", False) or strict),
        "forbid_foreign_in": forbid if forbid is not None else {},
    }


def _design_findings(
    scan_result: ScanResult,
    *,
    data: dict,
    policy: dict,
    strict: bool,
    ignore_type_only: bool,
    layer_rules: dict,
    roots: list[Path] | None = None,
    include_docs: bool = True,
    include_runtime: bool = True,
) -> dict:
    """Run every deterministic rule over one scan and return the report."""
    prefix = policy.get("prefix", "")
    switches = _policy_defaults(policy, strict=strict)
    pipeline = _pipeline_root()

    _apply_overlay_layers_to_scan(scan_result, data, roots=roots)

    report = report_architecture(
        scan_result,
        levels=policy.get("levels", []),
        prefix=prefix,
        strict_unranked=switches["strict_unranked"],
        forbid_foreign_in=switches["forbid_foreign_in"],
        check_cycles=switches["check_cycles"],
        sdp_check=switches["sdp_check"],
        ignore_type_only=ignore_type_only,
        layer_rules=layer_rules or None,
    )

    findings = list(report["findings"])

    def add(category: str, detail: str) -> None:
        findings.append({"category": category, "severity": "error", "detail": detail})

    code_ids = set(_code_classes())
    code_edges = set(_code_edges())
    for problem in overlay.validate(data, code_ids, code_edges):
        add("overlay", problem)

    if include_runtime and RUNTIME.is_file():
        for problem in runtime_problems(_runtime(), pipeline):
            add("runtime", problem)

    if include_docs and SPECS and SPEC_DIR.is_dir():
        declared = {node["id"].rsplit(".", 1)[-1] for node in data.get("nodes", [])}
        for problem in docs_problems(
            SPEC_DIR, class_map.all_classes(pipeline, data), declared
        ):
            add("docs", problem)

    findings.sort(key=lambda item: (item["category"], item["detail"]))
    return {
        **report,
        "findings": findings,
        "problems": [
            _render_finding(item)
            for item in findings
            if item["severity"] == "error"
        ],
        "ok": not any(item["severity"] == "error" for item in findings),
        "policy": {
            "path": str(_policy_path()),
            "prefix": prefix,
            "levels": policy.get("levels", []),
            **switches,
        },
        "workdir": str(_workdir_root()) if _workdir_root() else None,
        "source_roots": [str(root) for root in (roots or _source_roots())],
        "class_root": str(pipeline),
        "layer_rules": layer_rules or {},
    }


def _render_finding(finding: dict) -> str:
    """Render one finding as the flat ``"<category>: <detail>"`` string."""
    category = finding["category"]
    detail = finding["detail"]
    if category in {"dependency_rule", "unranked_module"}:
        return f"{category.replace('_', ' ')}: {detail}"
    if category.endswith("_cycle"):
        return f"{category.replace('_', ' ')}: {detail}"
    if category == "sdp_violation":
        return f"sdp violation: {detail}"
    return f"{category}: {detail}"


def _add_type_only_flags(parser: argparse.ArgumentParser) -> None:
    """The TYPE_CHECKING flag pair, with one consistent meaning.

    The exemption is the default (``ignore_type_only=True``): a forward-reference
    import inside ``if TYPE_CHECKING:`` cannot create a runtime cycle. Counting
    those edges is opt-in, spelled either way because the plan and the older CLI
    disagree:

    - ``--include-type-only`` reads as "include type-only edges";
    - ``--ignore-type-only`` keeps the older ``argparse`` spelling meaning the
      same thing, so an existing script does not silently change behaviour.
    """
    parser.add_argument(
        "--include-type-only",
        "--ignore-type-only",
        dest="include_type_only",
        action="store_true",
        help=(
            "count if TYPE_CHECKING: edges as real dependencies "
            "(default: exempt them)."
        ),
    )


def cmd_check(args) -> int:
    """Single-pass gate: one scan, every deterministic Uncle Bob rule."""
    roots = _source_roots()
    if not roots:
        message = f"no source roots for project {paths.NAME!r}"
        if args.json:
            print(json.dumps({"ok": False, "error": message}, indent=2))
        else:
            print(f"arch: {message}", file=sys.stderr)
        return 2

    scan_result = _scan_once(roots)
    data = _overlay()
    policy = _policy_data()
    layer_rules = _layer_rules()
    # --ignore-type-only means "count TYPE_CHECKING edges as real", i.e. stop
    # ignoring them; the default keeps the forward-reference exemption.
    ignore_type_only = not args.include_type_only
    result = _design_findings(
        scan_result,
        data=data,
        policy=policy,
        strict=args.strict,
        ignore_type_only=ignore_type_only,
        layer_rules=layer_rules,
        roots=roots,
    )

    warnings = [item for item in result["findings"] if item["severity"] != "error"]
    errors = [item for item in result["findings"] if item["severity"] == "error"]
    metrics_report = result.get("metrics") or {}

    if args.json:
        print(
            json.dumps(
                {
                    "ok": result["ok"] and not (args.strict and warnings),
                    "workdir": result["workdir"],
                    "source_roots": result["source_roots"],
                    "class_root": result["class_root"],
                    "policy": result["policy"],
                    "layer_rules": result["layer_rules"],
                    "summary": {
                        **result["summary"],
                        "error_count": len(errors),
                        "warning_count": len(warnings),
                    },
                    "findings": result["findings"],
                    "problems": result["problems"],
                    "warnings": [_render_finding(item) for item in warnings],
                    "metrics": metrics_report,
                    "cycles": {
                        "module": [
                            format_cycle(cycle)
                            for cycle in find_module_cycles(
                                scan_result,
                                prefix=result["policy"]["prefix"],
                                ignore_type_only=ignore_type_only,
                            )
                        ],
                        "package": [
                            format_cycle(cycle)
                            for cycle in find_package_cycles(
                                scan_result,
                                prefix=result["policy"]["prefix"],
                                ignore_type_only=ignore_type_only,
                            )
                        ],
                        "class": [
                            format_cycle(cycle)
                            for cycle in find_class_cycles(
                                scan_result, ignore_type_only=ignore_type_only
                            )
                        ],
                    },
                },
                indent=2,
                default=str,
            )
        )
        return 1 if (result["problems"] or (args.strict and warnings)) else 0

    if errors:
        for problem in result["problems"]:
            print("violation:", problem)
    if warnings:
        label = "violation:" if args.strict else "warning:"
        for item in warnings:
            print(label, _render_finding(item))
    if args.show_metrics and metrics_report:
        print()
        print(format_metrics_table(metrics_report))
    if not errors and not (args.strict and warnings):
        summary = result["summary"]
        print(
            f"ok: {summary['modules']} modules, {summary['classes']} classes, "
            f"{summary['finding_count']} findings, 0 violations"
        )
    return 1 if (errors or (args.strict and warnings)) else 0


def cmd_metrics(args) -> int:
    scan_result = _scan_once()
    policy = _policy_data()
    prefix = policy.get("prefix", "")
    layer_rules = _layer_rules() if args.group_by == "layer" else None
    ignore_type_only = not args.include_type_only
    report = package_metrics(
        scan_result,
        prefix=prefix,
        group_by=args.group_by,
        subsystems=paths.SUBSYSTEMS,
        ignore_type_only=ignore_type_only,
        layer_rules=layer_rules,
    )
    mod_cycles = [
        format_cycle(c)
        for c in find_module_cycles(
            scan_result, prefix=prefix, ignore_type_only=ignore_type_only
        )
    ]
    cls_cycles = [
        format_cycle(c)
        for c in find_class_cycles(scan_result, ignore_type_only=ignore_type_only)
    ]
    if args.json:
        print(
            json.dumps(
                {
                    **report,
                    "module_cycles": mod_cycles,
                    "class_cycles": cls_cycles,
                },
                indent=2,
            )
        )
        return 0
    print(format_metrics_table(report))
    if mod_cycles:
        print("\nmodule cycles:")
        for cycle in mod_cycles:
            print(f"  {cycle}")
    if cls_cycles:
        print("\nclass cycles:")
        for cycle in cls_cycles:
            print(f"  {cycle}")
    return 0


def cmd_audit(args) -> int:
    """Legacy aggregate audit: same single-pass engine, wider defaults."""
    roots = _source_roots()
    scan_result = _scan_once(roots)
    data = _overlay()
    result = _design_findings(
        scan_result,
        data=data,
        policy=_policy_data(),
        strict=args.strict,
        ignore_type_only=not args.include_type_only,
        layer_rules=_layer_rules(),
        roots=roots,
    )
    problems = sorted(set(result["problems"]))
    if args.json:
        print(
            json.dumps(
                {"ok": not problems, "problems": problems, "policy": result["policy"]},
                indent=2,
                default=str,
            )
        )
    elif problems:
        for problem in problems:
            print("violation:", problem)
    else:
        summary = result["summary"]
        print(
            f"ok: {summary['modules']} modules, {summary['classes']} classes, "
            "0 violations"
        )
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="arch", description=__doc__)
    sub = parser.add_subparsers(dest="domain", required=True)

    classes = sub.add_parser("classes", help="class design view")
    csub = classes.add_subparsers(dest="action", required=True)
    ls = csub.add_parser("ls")
    ls.add_argument("--kind", choices=sorted(class_map.STEREOTYPES))
    ls.add_argument("--layer", choices=("core", "shell"))
    ls.add_argument("--group")
    ls.add_argument("--subsystem")
    ls.set_defaults(func=cmd_classes_ls)
    show = csub.add_parser("show")
    show.add_argument("id")
    show.set_defaults(func=cmd_classes_show)
    deps = csub.add_parser("deps")
    deps.add_argument("id")
    deps.add_argument("--transitive", action="store_true")
    deps.set_defaults(func=cmd_classes_deps)
    csub.add_parser("validate").set_defaults(func=cmd_classes_validate)
    csub.add_parser("render").set_defaults(func=cmd_classes_render)
    add = csub.add_parser(
        "add",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Record a proposed node or edge in the design overlay.",
        epilog=(
            "Edge forms:\n"
            "  classes add edge --from <class> --to <class>\n"
            "  classes add edge <from> <to>\n"
            "  classes add edge <id> <from> <to>   (legacy)\n"
            "\n"
            "The edge id is derived as '<from>-><to>' when omitted."
        ),
    )
    add.add_argument("what", choices=("node", "edge"))
    add.add_argument("id", nargs="?", help="node id; optional edge id")
    add.add_argument("source", nargs="?", help="legacy edge source positional")
    add.add_argument("target", nargs="?", help="legacy edge target positional")
    add.add_argument(
        "--from",
        dest="edge_from",
        metavar="CLASS",
        help="edge source class id (with --to; positional id becomes optional)",
    )
    add.add_argument(
        "--to",
        dest="edge_to",
        metavar="CLASS",
        help="edge target class id (with --from)",
    )
    add.add_argument("--subsystem")
    add.add_argument(
        "--stereotype",
        default="class",
        choices=sorted(set(class_map.STEREOTYPES) | {"class"}),
    )
    add.add_argument(
        "--layer",
        default="core",
        choices=("core", "shell"),
        help="node layer stored on the node (default: core)",
    )
    add.add_argument("--module")
    add.add_argument("--kind", default="dependency", choices=overlay.VALID_KINDS)
    add.add_argument("--note")
    add.add_argument("--reason")
    add.set_defaults(func=cmd_classes_add)
    remove = csub.add_parser("remove")
    remove.add_argument("what", choices=("node", "edge"))
    remove.add_argument("id", nargs="?")
    remove.add_argument("source", nargs="?")
    remove.add_argument("target", nargs="?")
    remove.add_argument("--from", dest="edge_from", metavar="CLASS")
    remove.add_argument("--to", dest="edge_to", metavar="CLASS")
    remove.set_defaults(func=cmd_classes_remove)
    annotate = csub.add_parser("annotate")
    annotate.add_argument("id")
    annotate.add_argument("--note")
    annotate.add_argument("--layer", choices=("core", "shell"))
    annotate.set_defaults(func=cmd_classes_annotate)
    diff = csub.add_parser("diff")
    diff.add_argument("--strict", action="store_true")
    diff.set_defaults(func=cmd_classes_diff)

    runtime = sub.add_parser("runtime", help="runtime architecture view")
    rsub = runtime.add_subparsers(dest="action", required=True)
    rsub.add_parser("ls").set_defaults(func=cmd_runtime_ls)
    rshow = rsub.add_parser("show")
    rshow.add_argument("id")
    rshow.set_defaults(func=cmd_runtime_show)
    rsub.add_parser("validate").set_defaults(func=cmd_runtime_validate)
    rsub.add_parser("render").set_defaults(func=cmd_runtime_render)

    docs = sub.add_parser("docs", help="specs vs the class model")
    dsub = docs.add_subparsers(dest="action", required=True)
    dsub.add_parser("validate").set_defaults(func=cmd_docs_validate)

    sub.add_parser("env", help="resolved project and its paths").set_defaults(
        func=cmd_env
    )

    render = sub.add_parser("render")
    render.add_argument(
        "view", nargs="?", default="all", choices=("classes", "runtime", "all")
    )
    render.set_defaults(func=cmd_render)

    metrics_p = sub.add_parser(
        "metrics", help="Robert C. Martin Ca/Ce/I/A/D package metrics"
    )
    metrics_p.add_argument(
        "--group-by",
        default="segment",
        choices=("segment", "package", "subsystem", "layer"),
    )
    metrics_p.add_argument("--json", action="store_true")
    _add_type_only_flags(metrics_p)
    metrics_p.set_defaults(func=cmd_metrics)

    check_p = sub.add_parser(
        "check",
        help="single-pass Uncle Bob gate: one AST scan, every deterministic rule",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Parse the project's ASTs once, then run every deterministic rule over "
            "that one scan: the Dependency Rule across all edge kinds "
            "(dependency, composition, aggregation, extends, implements) against "
            "the policy levels plus the core->shell class rule; Tarjan SCC (ADP) "
            "over modules, packages and classes; SDP instability and the "
            "SAP/Main-Sequence metrics (Ca, Ce, I, A, D); forbid_foreign_in and "
            "strict_unranked policy; runtime validate; docs validate."
        ),
        epilog=(
            "Policy is read from the project's configured policy_file, else "
            "<design_root>/policy.json. check_cycles, sdp_check and "
            "forbid_foreign_in are ON by default (an explicit false opts out).\n"
            "\n"
            "When SWARM_WORKDIR names an active git worktree, source roots and "
            "the class root are re-anchored inside it, so a worktree check never "
            "reads the main checkout.\n"
            "\n"
            "Exit codes: 0 clean, 1 violations (or warnings under --strict), "
            "2 no source roots for the selected project."
        ),
    )
    check_p.add_argument(
        "--strict",
        action="store_true",
        help="promote warnings to errors and turn on every policy gate.",
    )
    _add_type_only_flags(check_p)
    check_p.add_argument("--json", action="store_true", help="Emit a JSON report.")
    check_p.add_argument(
        "--metrics",
        dest="show_metrics",
        action="store_true",
        help="Also print the Ca/Ce/I/A/D table in the human-readable output.",
    )
    check_p.set_defaults(func=cmd_check)

    audit_p = sub.add_parser("audit", help="full Uncle Bob architecture audit")
    audit_p.add_argument("--strict", action="store_true")
    audit_p.add_argument("--json", action="store_true")
    _add_type_only_flags(audit_p)
    audit_p.set_defaults(func=cmd_audit)

    args = parser.parse_args(argv)
    if paths is None and _PATHS_ERROR is not None:
        raise SystemExit(_PATHS_ERROR)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
