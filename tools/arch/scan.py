"""Unified stdlib Python AST scanner for modules, classes, re-exports, and edges.

Scans a set of source roots once, resolving:
- ``__init__.py`` re-exports (including transitive multi-level barrels) and
  direct imports inside ``__init__.py``
- ``def`` and ``async def`` methods and module-level functions
- qualified calls (``mod.Class(...)``), import aliases (``as``), and generic
  type arguments (``list[T]``, ``Optional[T]``, ``A | B``, ``dict[K, V]``)
- ``Protocol`` / ``ABC`` stereotypes and signature-compatible structural
  ``implements`` edges
- ``type_only`` (``if TYPE_CHECKING:``) and ``lazy`` (inside function body) tags
"""

from __future__ import annotations

import ast
import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .cache import default_cache_dir, file_sha256, read_entry, write_entry

SKIP_PARTS = frozenset(
    {"__pycache__", ".git", ".venv", "node_modules", "build", "dist"}
)
PROTOCOLS = frozenset({"Protocol"})
ABSTRACTS = frozenset({"ABC", "ABCMeta"})
ENUMS = frozenset({"Enum", "StrEnum", "IntEnum", "Flag", "IntFlag"})
EXCEPTIONS = frozenset(
    {"Exception", "BaseException", "RuntimeError", "ValueError", "TypeError"}
)
ANY_TYPES = frozenset({"Any", "object", "Self"})


@dataclass(frozen=True)
class MethodSig:
    """Normalized signature of a method or function for structural matching."""

    name: str
    is_async: bool
    min_pos: int
    max_pos: int | None
    has_vararg: bool
    kwonly_req: frozenset[str]
    kwonly_all: frozenset[str]
    has_kwarg: bool
    param_annotations: tuple[str | None, ...]
    return_annotation: str | None
    is_abstractmethod: bool = False
    is_property: bool = False


@dataclass
class ClassSymbol:
    """One AST-extracted class keyed by its module-qualified id."""

    id: str
    name: str
    module: str
    module_path: str
    package: str
    group: str = "root"
    stereotype: str = "concrete"
    layer_override: str | None = None
    methods: list[str] = field(default_factory=list)
    method_sigs: dict[str, MethodSig] = field(default_factory=dict)
    bases: list[str] = field(default_factory=list)
    composed: list[str] = field(default_factory=list)
    aggregated: list[str] = field(default_factory=list)
    depended: list[str] = field(default_factory=list)
    type_only_deps: set[str] = field(default_factory=set)
    lazy_deps: set[str] = field(default_factory=set)
    note: str = ""

    @property
    def layer(self) -> str:
        if self.layer_override:
            return self.layer_override
        return "shell" if "shell" in self.module_path.split("/") else "core"


@dataclass
class ModuleInfo:
    """One Python source module."""

    name: str
    rel_path: str
    package: str
    path: Path
    is_init: bool = False
    functions: list[str] = field(default_factory=list)
    ops: list[str] = field(default_factory=list)
    classes: list[str] = field(default_factory=list)
    foreign: set[str] = field(default_factory=set)
    foreign_refs: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class ModuleEdge:
    """Directed dependency edge between two modules (or to a foreign library)."""

    src: str
    dst: str
    foreign: bool = False
    type_only: bool = False
    lazy: bool = False


@dataclass(frozen=True)
class ClassEdge:
    """Directed UML relationship edge between two qualified classes."""

    src: str
    dst: str
    kind: str
    type_only: bool = False
    lazy: bool = False


@dataclass
class ScanResult:
    """Unified output of a single AST pass over source roots."""

    modules: dict[str, ModuleInfo] = field(default_factory=dict)
    classes: dict[str, ClassSymbol] = field(default_factory=dict)
    module_edges: list[ModuleEdge] = field(default_factory=list)
    class_edges: list[ClassEdge] = field(default_factory=list)
    reexports: dict[str, dict[str, str]] = field(default_factory=dict)


@dataclass
class _ParsedFile:
    mod_name: str
    rel_path: str
    package: str
    path: Path
    is_init: bool
    is_empty_init: bool
    data: dict


def _sig_to_data(sig: MethodSig) -> dict:
    return {
        "name": sig.name,
        "is_async": sig.is_async,
        "min_pos": sig.min_pos,
        "max_pos": sig.max_pos,
        "has_vararg": sig.has_vararg,
        "kwonly_req": sorted(sig.kwonly_req),
        "kwonly_all": sorted(sig.kwonly_all),
        "has_kwarg": sig.has_kwarg,
        "param_annotations": list(sig.param_annotations),
        "return_annotation": sig.return_annotation,
        "is_abstractmethod": sig.is_abstractmethod,
        "is_property": sig.is_property,
    }


def _sig_from_data(data: dict) -> MethodSig:
    return MethodSig(
        name=data["name"],
        is_async=data["is_async"],
        min_pos=data["min_pos"],
        max_pos=data["max_pos"],
        has_vararg=data["has_vararg"],
        kwonly_req=frozenset(data["kwonly_req"]),
        kwonly_all=frozenset(data["kwonly_all"]),
        has_kwarg=data["has_kwarg"],
        param_annotations=tuple(data["param_annotations"]),
        return_annotation=data["return_annotation"],
        is_abstractmethod=data["is_abstractmethod"],
        is_property=data["is_property"],
    )


def _is_empty_init_tree(tree: ast.Module) -> bool:
    for stmt in tree.body:
        if (
            isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        ):
            continue
        if isinstance(stmt, ast.ImportFrom) and stmt.module == "__future__":
            continue
        return False
    return True


def _resolve_relative(package: str, level: int, module: str | None) -> str:
    parts = package.split(".") if package else []
    keep = len(parts) - (level - 1)
    base = ".".join(parts[: max(keep, 0)])
    if module:
        return f"{base}.{module}" if base else module
    return base


def _dotted_name(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return None


def _leaf_name(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript):
        return _leaf_name(node.value)
    if isinstance(node, ast.Call):
        return _leaf_name(node.func)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _leaf_name(node.left) or _leaf_name(node.right)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.split(".")[-1].split("|")[0].strip()
    return None


def extract_type_refs(node: ast.AST | None) -> list[str]:
    """Recursively extract all dotted/simple symbol refs from a type expression."""
    if node is None:
        return []
    if isinstance(node, ast.Name):
        return [node.id]
    if isinstance(node, ast.Attribute):
        dotted = _dotted_name(node)
        return [dotted] if dotted else [node.attr]
    if isinstance(node, ast.Subscript):
        return extract_type_refs(node.value) + extract_type_refs(node.slice)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return extract_type_refs(node.left) + extract_type_refs(node.right)
    if isinstance(node, (ast.Tuple, ast.List)):
        refs: list[str] = []
        for elt in node.elts:
            refs.extend(extract_type_refs(elt))
        return refs
    if isinstance(node, ast.Call):
        refs = extract_type_refs(node.func)
        for arg in node.args:
            refs.extend(extract_type_refs(arg))
        return refs
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        text = node.value.strip()
        if not text:
            return []
        try:
            expr = ast.parse(text, mode="eval").body
            return extract_type_refs(expr)
        except SyntaxError:
            return [
                part.strip()
                for part in text.replace("|", ",").split(",")
                if part.strip()
            ]
    return []


def _decorators(
    node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
) -> set[str]:
    return {name for name in (_leaf_name(dec) for dec in node.decorator_list) if name}


def _norm_ann(node: ast.AST | None) -> str | None:
    if node is None:
        return None
    if isinstance(node, ast.Constant) and node.value is None:
        return "None"
    try:
        text = ast.unparse(node).strip()
    except (ValueError, TypeError, RecursionError):
        return _leaf_name(node)
    if (text.startswith("'") and text.endswith("'")) or (
        text.startswith('"') and text.endswith('"')
    ):
        text = text[1:-1].strip()
    if "." in text and "[" not in text and "|" not in text:
        text = text.rsplit(".", 1)[-1]
    return text or None


def extract_method_sig(node: ast.FunctionDef | ast.AsyncFunctionDef) -> MethodSig:
    """Build a normalized MethodSig from a function or async function AST node."""
    decs = _decorators(node)
    is_static = "staticmethod" in decs
    pos_args = list(node.args.posonlyargs) + list(node.args.args)
    if not is_static and pos_args and pos_args[0].arg in {"self", "cls"}:
        pos_args = pos_args[1:]
    num_defaults = len(node.args.defaults)
    min_pos = max(0, len(pos_args) - num_defaults)
    has_vararg = node.args.vararg is not None
    max_pos = None if has_vararg else len(pos_args)
    kwonly_req = frozenset(
        arg.arg
        for arg, default in zip(
            node.args.kwonlyargs, node.args.kw_defaults, strict=True
        )
        if default is None
    )
    kwonly_all = frozenset(arg.arg for arg in node.args.kwonlyargs)
    return MethodSig(
        name=node.name,
        is_async=isinstance(node, ast.AsyncFunctionDef),
        min_pos=min_pos,
        max_pos=max_pos,
        has_vararg=has_vararg,
        kwonly_req=kwonly_req,
        kwonly_all=kwonly_all,
        has_kwarg=node.args.kwarg is not None,
        param_annotations=tuple(_norm_ann(arg.annotation) for arg in pos_args),
        return_annotation=_norm_ann(node.returns),
        is_abstractmethod="abstractmethod" in decs,
        is_property="property" in decs,
    )


def _annotations_compatible(
    proto_ann: str | None,
    cand_ann: str | None,
    subclass_pairs: set[tuple[str, str]] | None = None,
) -> bool:
    if proto_ann is None or cand_ann is None:
        return True
    if proto_ann in ANY_TYPES or cand_ann in ANY_TYPES:
        return True
    if proto_ann == cand_ann:
        return True
    # Treat generic / union expressions leniently unless both are simple distinct names.
    if any(ch in proto_ann for ch in "[|") or any(ch in cand_ann for ch in "[|"):
        return True
    return bool(subclass_pairs and (cand_ann, proto_ann) in subclass_pairs)


def method_sigs_compatible(
    proto_sig: MethodSig,
    cand_sig: MethodSig,
    subclass_pairs: set[tuple[str, str]] | None = None,
) -> bool:
    """Return True if candidate method signature satisfies protocol method signature."""
    if proto_sig.is_async != cand_sig.is_async:
        return False
    if proto_sig.is_property != cand_sig.is_property:
        return False
    if not cand_sig.has_vararg:
        if cand_sig.min_pos > proto_sig.min_pos:
            return False
        if proto_sig.max_pos is None:
            if cand_sig.max_pos is not None:
                return False
        elif cand_sig.max_pos is not None and cand_sig.max_pos < proto_sig.max_pos:
            return False
    if not proto_sig.has_kwarg and not (cand_sig.kwonly_req <= proto_sig.kwonly_all):
        return False
    if not cand_sig.has_kwarg and not (proto_sig.kwonly_all <= cand_sig.kwonly_all):
        return False
    for p_ann, c_ann in zip(
        proto_sig.param_annotations, cand_sig.param_annotations, strict=False
    ):
        if not _annotations_compatible(p_ann, c_ann, subclass_pairs):
            return False
    return _annotations_compatible(
        proto_sig.return_annotation, cand_sig.return_annotation, subclass_pairs
    )


def _stereotype(node: ast.ClassDef, base_names: list[str]) -> str:
    base_set = set(base_names)
    if "dataclass" in _decorators(node):
        return "data"
    if base_set & ENUMS:
        return "enum"
    if base_set & EXCEPTIONS:
        return "exception"
    if base_set & PROTOCOLS:
        return "interface"
    if base_set & ABSTRACTS:
        return "abstract"
    for child in ast.walk(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
            "abstractmethod" in _decorators(child)
        ):
            return "abstract"
    return "concrete"


def _is_self_attr(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "self"
    )


def _is_type_checking_if(node: ast.If) -> bool:
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def _collect_ops_raw(
    body: list[ast.stmt],
) -> tuple[list[str], list[str], list[str]]:
    """Collect module-level functions, qualified ops and top-level class names."""
    funcs: list[str] = []
    ops: list[str] = []
    class_names: list[str] = []

    def walk(stmts: list[ast.stmt], prefix: str) -> None:
        for item in stmts:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                ops.append(f"{prefix}{item.name}")
                if not prefix:
                    funcs.append(item.name)
            elif isinstance(item, ast.ClassDef):
                if not prefix:
                    class_names.append(item.name)
                walk(item.body, f"{prefix}{item.name}.")

    walk(body, "")
    return funcs, ops, class_names


def _extract_context_events(tree: ast.Module) -> list[list]:
    """Capture ordered import/attribute events for _scan_module_context.

    Events are location-independent so a cached entry can be replayed against
    the caller's current module name, package and resolved path.
    """
    events: list[list] = []

    def visit_expr(node: ast.AST, in_tc: bool, in_func: bool) -> None:
        for sub in ast.walk(node):
            if isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Name):
                events.append(["attr", sub.value.id, sub.attr, in_tc, in_func])

    def visit_exprs(nodes: list[ast.expr], in_tc: bool, in_func: bool) -> None:
        for node in nodes:
            visit_expr(node, in_tc, in_func)

    def visit_stmts(stmts: list[ast.stmt], in_tc: bool, in_func: bool) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.If):
                if _is_type_checking_if(stmt):
                    visit_stmts(stmt.body, in_tc=True, in_func=in_func)
                    visit_stmts(stmt.orelse, in_tc=in_tc, in_func=in_func)
                else:
                    visit_stmts(stmt.body, in_tc=in_tc, in_func=in_func)
                    visit_stmts(stmt.orelse, in_tc=in_tc, in_func=in_func)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit_exprs(stmt.decorator_list, in_tc=in_tc, in_func=in_func)
                visit_stmts(stmt.body, in_tc=in_tc, in_func=True)
            elif isinstance(stmt, ast.ClassDef):
                visit_exprs(stmt.decorator_list, in_tc=in_tc, in_func=in_func)
                visit_exprs(stmt.bases, in_tc=in_tc, in_func=in_func)
                visit_stmts(stmt.body, in_tc=in_tc, in_func=in_func)
            elif isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    local = alias.asname or alias.name.split(".", 1)[0]
                    events.append(
                        ["import", local, alias.name, in_tc, in_func]
                    )
            elif isinstance(stmt, ast.ImportFrom):
                names = [[alias.name, alias.asname] for alias in stmt.names]
                events.append(
                    [
                        "from",
                        stmt.level,
                        stmt.module or "",
                        names,
                        in_tc,
                        in_func,
                    ]
                )
            else:
                for child in ast.iter_child_nodes(stmt):
                    if isinstance(child, ast.stmt):
                        visit_stmts([child], in_tc=in_tc, in_func=in_func)
                    elif isinstance(child, ast.expr):
                        visit_expr(child, in_tc=in_tc, in_func=in_func)

    visit_stmts(tree.body, in_tc=False, in_func=False)
    return events


def _extract_class_facts(stmt: ast.ClassDef) -> dict:
    """Extract all path-independent facts for one top-level class."""
    method_sigs: dict[str, dict] = {}
    methods: list[str] = []
    for item in stmt.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
            not item.name.startswith("_")
        ):
            methods.append(item.name)
            method_sigs[item.name] = _sig_to_data(extract_method_sig(item))
    raw_bases = [
        name
        for name in (
            _leaf_name(b.value if isinstance(b, ast.Subscript) else b)
            for b in stmt.bases
        )
        if name
    ]
    stereotype = _stereotype(stmt, raw_bases)

    base_entries: list[list] = []
    for base in stmt.bases:
        base_main = base.value if isinstance(base, ast.Subscript) else base
        base_name = _dotted_name(base_main) or _leaf_name(base_main)
        arg_refs = (
            extract_type_refs(base.slice) if isinstance(base, ast.Subscript) else []
        )
        base_entries.append([base_name, arg_refs])

    init = next(
        (
            x
            for x in stmt.body
            if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef))
            and x.name == "__init__"
        ),
        None,
    )
    params: list[list] = []
    init_events: list[list] = []
    if init is not None:
        param_types: dict[str, list[str]] = {}
        for arg in (*init.args.posonlyargs, *init.args.args, *init.args.kwonlyargs):
            param_types[arg.arg] = extract_type_refs(arg.annotation)
        params = [[name, refs] for name, refs in param_types.items()]

        def call_target(node: ast.AST | None) -> str | None:
            if not isinstance(node, ast.Call):
                return None
            return _dotted_name(node.func) or _leaf_name(node.func)

        for node in ast.walk(init):
            targets: list[ast.AST] = []
            value: ast.AST | None = None
            if isinstance(node, ast.Assign):
                targets, value = list(node.targets), node.value
            elif isinstance(node, ast.AnnAssign):
                targets, value = [node.target], node.value
            if value is None:
                continue
            for target in targets:
                if not _is_self_attr(target):
                    continue
                if isinstance(value, ast.IfExp):
                    injected_name = _leaf_name(value.body)
                    if injected_name and injected_name in param_types:
                        init_events.append(["agg_injected", injected_name])
                    else:
                        target_ref = call_target(value.orelse)
                        if target_ref:
                            init_events.append(["compose", target_ref])
                    continue
                target_ref = call_target(value)
                if target_ref:
                    init_events.append(["compose", target_ref])
                    continue
                if isinstance(value, ast.Name) and value.id in param_types:
                    init_events.append(["agg_param", value.id])

    refs = [[ref, bool(is_ann)] for ref, is_ann in _walk_expr_refs(stmt)]
    return {
        "name": stmt.name,
        "stereotype": stereotype,
        "methods": methods,
        "method_sigs": method_sigs,
        "bases": base_entries,
        "params": params,
        "init_events": init_events,
        "refs": refs,
    }


def _extract_file_facts(tree: ast.Module) -> dict:
    """Extract every path-independent, cross-file-resolvable fact from *tree*."""
    defs: set[str] = set()
    all_list: list[str] | None = None
    export_events: list[list] = []
    for stmt in tree.body:
        if isinstance(stmt, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            defs.add(stmt.name)
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    defs.add(target.id)
                    if target.id == "__all__" and isinstance(
                        stmt.value, (ast.List, ast.Tuple)
                    ):
                        all_list = [
                            elt.value
                            for elt in stmt.value.elts
                            if isinstance(elt, ast.Constant)
                            and isinstance(elt.value, str)
                        ]
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            defs.add(stmt.target.id)
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                local = alias.asname or alias.name.split(".", 1)[0]
                export_events.append(["import", local, alias.name])
        elif isinstance(stmt, ast.ImportFrom):
            if stmt.module == "__future__":
                continue
            for alias in stmt.names:
                export_events.append(
                    [
                        "from",
                        stmt.level,
                        stmt.module or "",
                        alias.name,
                        alias.asname,
                    ]
                )

    funcs, ops, class_names = _collect_ops_raw(tree.body)
    return {
        "is_empty_tree": _is_empty_init_tree(tree),
        "defs": sorted(defs),
        "all_list": all_list,
        "export_events": export_events,
        "context_events": _extract_context_events(tree),
        "classes": [
            _extract_class_facts(stmt)
            for stmt in tree.body
            if isinstance(stmt, ast.ClassDef)
        ],
        "functions": funcs,
        "ops": ops,
        "class_names": class_names,
    }


_FACT_KEYS = (
    "is_empty_tree",
    "defs",
    "all_list",
    "export_events",
    "context_events",
    "classes",
    "functions",
    "ops",
    "class_names",
)


def _valid_file_facts(data: object) -> bool:
    if not isinstance(data, dict):
        return False
    if not all(key in data for key in _FACT_KEYS):
        return False
    if not isinstance(data.get("is_empty_tree"), bool):
        return False
    for key in (
        "defs",
        "export_events",
        "context_events",
        "classes",
        "functions",
        "ops",
        "class_names",
    ):
        if not isinstance(data.get(key), list):
            return False
    return data.get("all_list") is None or isinstance(data.get("all_list"), list)


def _discover_files(
    roots: Sequence[Path],
    *,
    use_cache: bool = True,
    cache_dir: Path | None = None,
) -> tuple[list[_ParsedFile], dict[str, str]]:
    """Parse every Python file under roots once and build package->__init__ map."""
    parsed: list[_ParsedFile] = []
    pkg_to_init: dict[str, str] = {}
    seen_paths: set[Path] = set()
    cache_root = cache_dir if cache_dir is not None else default_cache_dir()

    for raw_root in roots:
        root = raw_root.resolve()
        if not root.exists():
            continue
        prefix_parts = [] if root.name == "src" else [root.name]
        files = (
            [root]
            if root.is_file()
            else sorted(
                path
                for path in root.rglob("*.py")
                if not (SKIP_PARTS & set(path.parts))
            )
        )
        for path in files:
            resolved = path.resolve()
            if resolved in seen_paths:
                continue
            seen_paths.add(resolved)
            rel = resolved.relative_to(root) if root.is_dir() else Path(resolved.name)
            parts = list(rel.with_suffix("").parts)
            is_init = resolved.name == "__init__.py"
            if is_init:
                pkg_parts = parts[:-1]
                package = ".".join([*prefix_parts, *pkg_parts])
                mod_name = f"{package}.__init__" if package else "__init__"
                rel_path = "/".join(parts)
            else:
                mod_name = ".".join([*prefix_parts, *parts])
                package = mod_name.rsplit(".", 1)[0] if "." in mod_name else mod_name
                rel_path = "/".join(parts)

            data: dict | None = None
            digest: str | None = None
            if use_cache:
                try:
                    digest = file_sha256(resolved)
                except OSError:
                    digest = None
                if digest is not None:
                    cached = read_entry(cache_root, digest)
                    if _valid_file_facts(cached):
                        data = cached
            if data is None:
                tree = ast.parse(
                    resolved.read_text(encoding="utf-8"), filename=str(resolved)
                )
                data = _extract_file_facts(tree)
                if use_cache and digest is not None:
                    write_entry(cache_root, digest, data)
            empty_init = is_init and bool(data["is_empty_tree"])
            if is_init and package:
                pkg_to_init[package] = mod_name
            parsed.append(
                _ParsedFile(
                    mod_name=mod_name,
                    rel_path=rel_path,
                    package=package,
                    path=resolved,
                    is_init=is_init,
                    is_empty_init=empty_init,
                    data=data,
                )
            )
    return parsed, pkg_to_init


def _collect_exports(
    parsed: list[_ParsedFile],
    known_modules: set[str],
    pkg_to_init: dict[str, str],
) -> tuple[
    dict[str, set[str]],
    dict[str, dict[str, tuple[str, str | None]]],
    dict[str, list[str]],
    dict[str, list[str]],
]:
    defined_symbols: dict[str, set[str]] = {}
    raw_exports: dict[str, dict[str, tuple[str, str | None]]] = {}
    star_exports: dict[str, list[str]] = {}
    all_lists: dict[str, list[str]] = {}

    for pf in parsed:
        defs = set(pf.data["defs"])
        exports: dict[str, tuple[str, str | None]] = {}
        stars: list[str] = []
        for event in pf.data["export_events"]:
            if event[0] == "import":
                _, local, target_name = event
                exports[local] = (target_name, None)
                continue
            _, level, module, name, asname = event
            if module == "__future__":
                continue
            base = (
                _resolve_relative(pf.package, level, module)
                if level
                else module
            )
            if not base:
                continue
            if name == "*":
                stars.append(base)
                continue
            local = asname or name
            cand = f"{base}.{name}"
            if cand in known_modules or cand in pkg_to_init:
                exports[local] = (cand, None)
            else:
                exports[local] = (base, name)
        defined_symbols[pf.mod_name] = defs
        raw_exports[pf.mod_name] = exports
        star_exports[pf.mod_name] = stars
        if pf.data.get("all_list") is not None:
            all_lists[pf.mod_name] = list(pf.data["all_list"])

    return defined_symbols, raw_exports, star_exports, all_lists


class _SymbolResolver:
    """Resolve import targets and symbol references across __init__.py barrels."""

    def __init__(
        self,
        parsed: list[_ParsedFile],
        pkg_to_init: dict[str, str],
        root_packages: set[str],
    ) -> None:
        self.known_modules = {
            pf.mod_name for pf in parsed if not (pf.is_init and pf.is_empty_init)
        }
        self.all_modules_and_inits = {pf.mod_name for pf in parsed}
        self.pkg_to_init = pkg_to_init
        self.root_packages = root_packages
        self.defined_symbols, self.raw_exports, self.star_exports, self.all_lists = (
            _collect_exports(parsed, self.known_modules, pkg_to_init)
        )

    def is_internal_name(self, name: str) -> bool:
        if (
            name in self.known_modules
            or name in self.pkg_to_init
            or name in self.all_modules_and_inits
        ):
            return True
        return any(
            name == root or name.startswith(root + ".")
            for root in self.root_packages
            if root
        )

    def _canonical_module(self, target: str) -> str | None:
        if target in self.known_modules:
            return target
        if target in self.pkg_to_init:
            init_mod = self.pkg_to_init[target]
            if init_mod in self.known_modules:
                return init_mod
        return None

    def resolve_symbol(
        self,
        mod_or_pkg: str,
        sym: str | None,
        _seen: set[tuple[str, str | None]] | None = None,
    ) -> tuple[str | None, str | None]:
        """Resolve ``(mod_or_pkg, sym)`` through re-exports to ``(true_module, sym_name)``."""
        seen = _seen if _seen is not None else set()
        key = (mod_or_pkg, sym)
        if key in seen:
            return self._canonical_module(mod_or_pkg), sym
        seen.add(key)

        if sym is not None:
            submod = f"{mod_or_pkg}.{sym}"
            if submod in self.known_modules:
                return submod, None
            if submod in self.pkg_to_init:
                init_mod = self.pkg_to_init[submod]
                return (init_mod if init_mod in self.known_modules else submod), None

        holder = self.pkg_to_init.get(mod_or_pkg, mod_or_pkg)
        if sym is not None:
            if sym in self.defined_symbols.get(holder, ()):
                return (holder if holder in self.known_modules else None), sym
            exports = self.raw_exports.get(holder, {})
            if sym in exports:
                next_mod, next_sym = exports[sym]
                if self.is_internal_name(next_mod):
                    return self.resolve_symbol(next_mod, next_sym, seen)
                return None, None
            for star_base in self.star_exports.get(holder, ()):
                if self.is_internal_name(star_base):
                    res_mod, res_sym = self.resolve_symbol(star_base, sym, seen)
                    if res_mod is not None:
                        return res_mod, res_sym

        canonical = self._canonical_module(mod_or_pkg)
        if canonical is not None:
            return canonical, sym
        parent = mod_or_pkg.rsplit(".", 1)[0] if "." in mod_or_pkg else ""
        if parent:
            parent_mod = self._canonical_module(parent)
            if parent_mod is not None:
                return parent_mod, sym
        return None, None

    def expand_star(self, mod_or_pkg: str) -> list[tuple[str, str]]:
        holder = self.pkg_to_init.get(mod_or_pkg, mod_or_pkg)
        names = list(
            self.all_lists.get(holder)
            or self.raw_exports.get(holder, {}).keys()
            or self.defined_symbols.get(holder, ())
        )
        targets: list[tuple[str, str]] = []
        for sym in names:
            res_mod, _ = self.resolve_symbol(mod_or_pkg, sym)
            if res_mod and res_mod in self.known_modules:
                targets.append((sym, res_mod))
        canonical = self._canonical_module(mod_or_pkg)
        if not targets and canonical:
            targets.append(("", canonical))
        return targets


@dataclass
class _ModuleContext:
    mod_name: str
    # local symbol name -> (target_module, target_symbol_name, type_only, lazy)
    sym_map: dict[str, tuple[str, str, bool, bool]] = field(default_factory=dict)
    # local module/package alias -> dotted module/package name
    mod_aliases: dict[str, tuple[str, bool, bool]] = field(default_factory=dict)
    # (dst_mod, foreign, type_only, lazy)
    raw_edges: list[ModuleEdge] = field(default_factory=list)
    foreign: set[str] = field(default_factory=set)
    foreign_refs: set[str] = field(default_factory=set)


def _merge_flag_edges(edges: Sequence[ModuleEdge]) -> list[ModuleEdge]:
    grouped: dict[tuple[str, str, bool], list[ModuleEdge]] = {}
    for edge in edges:
        if edge.src == edge.dst and not edge.foreign:
            continue
        grouped.setdefault((edge.src, edge.dst, edge.foreign), []).append(edge)
    merged: list[ModuleEdge] = []
    for (src, dst, foreign), group in sorted(grouped.items()):
        type_only = all(item.type_only for item in group)
        runtime_items = [item for item in group if not item.type_only]
        lazy = (
            all(item.lazy for item in runtime_items)
            if runtime_items
            else all(item.lazy for item in group)
        )
        merged.append(
            ModuleEdge(
                src=src, dst=dst, foreign=foreign, type_only=type_only, lazy=lazy
            )
        )
    return merged


def _scan_module_context(pf: _ParsedFile, resolver: _SymbolResolver) -> _ModuleContext:
    ctx = _ModuleContext(mod_name=pf.mod_name)

    def record_internal(dst: str, *, type_only: bool, lazy: bool) -> None:
        if dst in resolver.known_modules and dst != pf.mod_name:
            ctx.raw_edges.append(
                ModuleEdge(
                    src=pf.mod_name,
                    dst=dst,
                    foreign=False,
                    type_only=type_only,
                    lazy=lazy,
                )
            )

    def record_foreign(name: str, *, type_only: bool, lazy: bool) -> None:
        top = name.split(".", 1)[0]
        ctx.foreign.add(top)
        ctx.foreign_refs.add(name)
        ctx.raw_edges.append(
            ModuleEdge(
                src=pf.mod_name,
                dst=name,
                foreign=True,
                type_only=type_only,
                lazy=lazy,
            )
        )

    for event in pf.data["context_events"]:
        kind = event[0]
        if kind == "import":
            _, local, target_name, in_tc, in_func = event
            if resolver.is_internal_name(target_name):
                res_mod, _ = resolver.resolve_symbol(target_name, None)
                if res_mod:
                    record_internal(res_mod, type_only=in_tc, lazy=in_func)
                ctx.mod_aliases.setdefault(local, (target_name, in_tc, in_func))
            else:
                record_foreign(target_name, type_only=in_tc, lazy=in_func)
        elif kind == "from":
            _, level, module, names, in_tc, in_func = event
            base = (
                _resolve_relative(pf.package, level, module)
                if level
                else module
            )
            if not base:
                continue
            if resolver.is_internal_name(base):
                for name, asname in names:
                    if name == "*":
                        for sym_name, target_mod in resolver.expand_star(base):
                            record_internal(
                                target_mod, type_only=in_tc, lazy=in_func
                            )
                            if sym_name:
                                ctx.sym_map.setdefault(
                                    sym_name, (target_mod, sym_name, in_tc, in_func)
                                )
                        continue
                    local = asname or name
                    res_mod, res_sym = resolver.resolve_symbol(base, name)
                    if res_mod:
                        record_internal(res_mod, type_only=in_tc, lazy=in_func)
                        if res_sym is not None:
                            _update_sym_map(
                                ctx.sym_map, local, res_mod, res_sym, in_tc, in_func
                            )
                        else:
                            pkg_target = f"{base}.{name}"
                            if (
                                pkg_target in resolver.pkg_to_init
                                or pkg_target in resolver.known_modules
                            ):
                                ctx.mod_aliases.setdefault(
                                    local, (pkg_target, in_tc, in_func)
                                )
                            else:
                                ctx.mod_aliases.setdefault(
                                    local, (res_mod, in_tc, in_func)
                                )
                    elif base in resolver.known_modules:
                        record_internal(base, type_only=in_tc, lazy=in_func)
            else:
                record_foreign(base, type_only=in_tc, lazy=in_func)
        else:
            _, alias_name, attr, in_tc, in_func = event
            alias_entry = ctx.mod_aliases.get(alias_name)
            if alias_entry is not None:
                mod_target, alias_tc, alias_lazy = alias_entry
                res_mod, _ = resolver.resolve_symbol(mod_target, attr)
                if res_mod:
                    record_internal(
                        res_mod,
                        type_only=in_tc or alias_tc,
                        lazy=in_func or alias_lazy,
                    )
    return ctx


def _update_sym_map(
    sym_map: dict[str, tuple[str, str, bool, bool]],
    local: str,
    res_mod: str,
    res_sym: str,
    type_only: bool,
    lazy: bool,
) -> None:
    prev = sym_map.get(local)
    if prev is None:
        sym_map[local] = (res_mod, res_sym, type_only, lazy)
        return
    prev_mod, prev_sym, prev_tc, prev_lazy = prev
    if prev_mod == res_mod and prev_sym == res_sym:
        merged_tc = prev_tc and type_only
        merged_lazy = prev_lazy and lazy
        sym_map[local] = (res_mod, res_sym, merged_tc, merged_lazy)


def _group_of(module_path: str, prefix: str) -> str:
    rest = module_path[len(prefix) :].lstrip("/") if prefix else module_path
    return rest.split("/")[0] if "/" in rest else "root"


def _resolve_class_ref(
    ref: str,
    ctx: _ModuleContext,
    resolver: _SymbolResolver,
    classes_by_id: dict[str, ClassSymbol],
    classes_by_name: dict[str, list[ClassSymbol]],
    preferred_ids: set[str] | None = None,
) -> tuple[str | None, bool, bool]:
    """Resolve a symbol or dotted ref to ``(class_id, type_only, lazy)``."""
    # 1. Qualified module.Class reference via import alias
    if "." in ref:
        head, tail = ref.split(".", 1)
        if head in ctx.mod_aliases:
            mod_target, a_tc, a_lazy = ctx.mod_aliases[head]
            cls_name = tail.rsplit(".", 1)[-1]
            res_mod, res_sym = resolver.resolve_symbol(mod_target, cls_name)
            if res_mod:
                cid = f"{res_mod}.{res_sym or cls_name}"
                if cid in classes_by_id:
                    return cid, a_tc, a_lazy
        # Also try tail as bare name if unambiguous (e.g. Submod.ClassName)
        ref_leaf = tail.rsplit(".", 1)[-1]
    else:
        ref_leaf = ref

    # 2. Local symbol import (with alias support)
    if ref_leaf in ctx.sym_map:
        res_mod, res_sym, s_tc, s_lazy = ctx.sym_map[ref_leaf]
        cid = f"{res_mod}.{res_sym}"
        if cid in classes_by_id:
            return cid, s_tc, s_lazy

    # 3. Same module definition
    same_mod_cid = f"{ctx.mod_name}.{ref_leaf}"
    if same_mod_cid in classes_by_id:
        return same_mod_cid, False, False

    # 4. Unambiguous fallback within preferred subset (subsystem) or full scan
    candidates = classes_by_name.get(ref_leaf, [])
    if preferred_ids is not None:
        scoped = [sym for sym in candidates if sym.id in preferred_ids]
        if len(scoped) == 1:
            return scoped[0].id, False, False
    if len(candidates) == 1:
        return candidates[0].id, False, False
    return None, False, False


def _walk_expr_refs(
    node: ast.AST,
    in_annotation: bool = False,
) -> list[tuple[str, bool]]:
    """Collect ``(ref_string, is_annotation)`` pairs from an AST subtree.

    Ignores ``ast.Store`` / ``ast.Del`` targets and parameter definition names so
    class attributes like ``Hold = "Hold"`` never trigger false self/other edges.
    """
    refs: list[tuple[str, bool]] = []

    def visit(cur: ast.AST, ann: bool) -> None:
        if isinstance(cur, ast.Name):
            if isinstance(cur.ctx, ast.Load) or ann:
                refs.append((cur.id, ann))
            return
        if isinstance(cur, ast.Attribute):
            if isinstance(cur.ctx, ast.Load) or ann:
                dotted = _dotted_name(cur)
                if dotted:
                    refs.append((dotted, ann))
            visit(cur.value, ann)
            return
        if isinstance(cur, ast.arg):
            if cur.annotation is not None:
                for ref in extract_type_refs(cur.annotation):
                    refs.append((ref, True))
            return
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in cur.decorator_list:
                visit(dec, False)
            for arg in (
                *cur.args.posonlyargs,
                *cur.args.args,
                *cur.args.kwonlyargs,
            ):
                visit(arg, True)
            if cur.args.vararg is not None:
                visit(cur.args.vararg, True)
            if cur.args.kwarg is not None:
                visit(cur.args.kwarg, True)
            for default in (*cur.args.defaults, *cur.args.kw_defaults):
                if default is not None:
                    visit(default, False)
            if cur.returns is not None:
                for ref in extract_type_refs(cur.returns):
                    refs.append((ref, True))
            for st in cur.body:
                visit(st, False)
            return
        if isinstance(cur, ast.AnnAssign):
            for ref in extract_type_refs(cur.annotation):
                refs.append((ref, True))
            if cur.value is not None:
                visit(cur.value, False)
            return
        if isinstance(cur, ast.Assign):
            visit(cur.value, False)
            return
        if isinstance(cur, ast.Constant) and ann and isinstance(cur.value, str):
            for ref in extract_type_refs(cur):
                refs.append((ref, True))
            return
        for child in ast.iter_child_nodes(cur):
            visit(child, ann)

    visit(node, in_annotation)
    return refs


def _extract_class_relations(
    fact: dict,
    sym: ClassSymbol,
    ctx: _ModuleContext,
    resolver: _SymbolResolver,
    classes_by_id: dict[str, ClassSymbol],
    classes_by_name: dict[str, list[ClassSymbol]],
    preferred_ids: set[str] | None = None,
) -> tuple[dict[str, tuple[bool, bool]], dict[str, tuple[bool, bool]]]:
    """Populate bases, composed, aggregated, depended on ClassSymbol.

    Returns ``(runtime_refs, type_only_refs)`` metadata maps for edge tagging.
    """
    ref_flags: dict[str, list[tuple[bool, bool]]] = {}

    def record_flag(cid: str, tc: bool, lz: bool) -> None:
        if cid != sym.id:
            ref_flags.setdefault(cid, []).append((tc, lz))

    # 1. Bases -> extends / implements (plus generic type arg deps on Subscript bases)
    resolved_bases: list[str] = []
    for base_name, arg_refs in fact["bases"]:
        if base_name:
            cid, _b_tc, b_lz = _resolve_class_ref(
                base_name, ctx, resolver, classes_by_id, classes_by_name, preferred_ids
            )
            if cid and cid != sym.id:
                resolved_bases.append(cid)
                record_flag(cid, False, b_lz)
        for arg_ref in arg_refs:
            cid, a_tc, a_lz = _resolve_class_ref(
                arg_ref,
                ctx,
                resolver,
                classes_by_id,
                classes_by_name,
                preferred_ids,
            )
            if cid and cid != sym.id:
                if cid not in sym.depended:
                    sym.depended.append(cid)
                record_flag(cid, a_tc, a_lz)
    sym.bases = resolved_bases

    # 2. __init__ -> composition & aggregation
    params = {name: refs for name, refs in fact["params"]}
    for event in fact["init_events"]:
        kind = event[0]
        if kind == "compose":
            built_cid, _, b_lz = _resolve_class_ref(
                event[1], ctx, resolver, classes_by_id, classes_by_name, preferred_ids
            )
            if built_cid and built_cid != sym.id:
                sym.composed.append(built_cid)
                record_flag(built_cid, False, b_lz)
        elif kind == "agg_injected":
            for type_ref in params.get(event[1], []):
                cid, _p_tc, p_lz = _resolve_class_ref(
                    type_ref,
                    ctx,
                    resolver,
                    classes_by_id,
                    classes_by_name,
                    preferred_ids,
                )
                if cid and cid != sym.id:
                    sym.aggregated.append(cid)
                    record_flag(cid, False, p_lz)
        else:
            for type_ref in params.get(event[1], []):
                cid, p_tc, p_lz = _resolve_class_ref(
                    type_ref,
                    ctx,
                    resolver,
                    classes_by_id,
                    classes_by_name,
                    preferred_ids,
                )
                if cid and cid != sym.id:
                    sym.aggregated.append(cid)
                    record_flag(cid, p_tc, p_lz)

    # 3. Remaining references inside class body -> dependency
    seen = set(sym.bases) | set(sym.composed) | set(sym.aggregated) | {sym.id}
    for ref_str, is_ann in fact["refs"]:
        cid, r_tc, r_lz = _resolve_class_ref(
            ref_str, ctx, resolver, classes_by_id, classes_by_name, preferred_ids
        )
        if cid and cid != sym.id:
            # Runtime (non-annotation) usage overrides annotation-only TYPE_CHECKING flag.
            effective_tc = r_tc and is_ann
            record_flag(cid, effective_tc, r_lz)
            if cid not in seen and cid not in sym.depended:
                sym.depended.append(cid)

    sym.composed = sorted({c for c in sym.composed if c != sym.id})
    sym.aggregated = sorted({c for c in sym.aggregated if c != sym.id})
    excluded = set(sym.bases) | set(sym.composed) | set(sym.aggregated)
    sym.depended = sorted(
        {c for c in sym.depended if c != sym.id and c not in excluded}
    )

    edge_flags: dict[str, tuple[bool, bool]] = {}
    for cid, pairs in ref_flags.items():
        all_tc = all(tc for tc, _ in pairs)
        runtime = [(tc, lz) for tc, lz in pairs if not tc]
        all_lz = all(lz for _, lz in runtime) if runtime else all(lz for _, lz in pairs)
        edge_flags[cid] = (all_tc, all_lz)
        if all_tc:
            sym.type_only_deps.add(cid)
        if all_lz:
            sym.lazy_deps.add(cid)
    return edge_flags, {}


def _build_class_edges(
    classes_by_id: dict[str, ClassSymbol],
    per_class_flags: dict[str, dict[str, tuple[bool, bool]]],
    *,
    scope_ids: set[str] | None = None,
) -> list[ClassEdge]:
    """Build directed ClassEdges including signature-checked structural implements."""
    found: dict[tuple[str, str], str] = {}
    targets = (
        [classes_by_id[cid] for cid in sorted(scope_ids) if cid in classes_by_id]
        if scope_ids is not None
        else [classes_by_id[cid] for cid in sorted(classes_by_id)]
    )

    subclass_pairs: set[tuple[str, str]] = set()
    for sym in targets:
        for base_cid in sym.bases:
            if base_cid in classes_by_id:
                subclass_pairs.add((sym.name, classes_by_id[base_cid].name))

    for sym in targets:
        for base in sym.bases:
            if base not in classes_by_id:
                continue
            kind = (
                "implements"
                if classes_by_id[base].stereotype in {"interface", "abstract"}
                else "extends"
            )
            found[(sym.id, base)] = kind
        for part in sym.composed:
            if part in classes_by_id:
                found.setdefault((sym.id, part), "composition")
        for part in sym.aggregated:
            if part in classes_by_id:
                found.setdefault((sym.id, part), "aggregation")
        for other in sym.depended:
            if other in classes_by_id:
                found.setdefault((sym.id, other), "dependency")

    # Structural Protocol matching: signature-compatible public methods on Protocol.
    def all_method_sigs(
        sym: ClassSymbol, _seen: set[str] | None = None
    ) -> dict[str, MethodSig]:
        seen = _seen if _seen is not None else set()
        if sym.id in seen:
            return {}
        seen.add(sym.id)
        merged_sigs: dict[str, MethodSig] = {}
        for base_cid in sym.bases:
            base_sym = classes_by_id.get(base_cid)
            if base_sym is not None:
                merged_sigs.update(all_method_sigs(base_sym, seen))
        merged_sigs.update(sym.method_sigs)
        return merged_sigs

    for proto in targets:
        if proto.stereotype != "interface" or not proto.method_sigs:
            continue
        for cand in targets:
            if cand.id == proto.id or cand.stereotype in {"interface", "abstract"}:
                continue
            if (cand.id, proto.id) in found:
                continue
            cand_sigs = all_method_sigs(cand)
            if all(
                mname in cand_sigs
                and method_sigs_compatible(psig, cand_sigs[mname], subclass_pairs)
                for mname, psig in proto.method_sigs.items()
            ):
                found[(cand.id, proto.id)] = "implements"

    edges: list[ClassEdge] = []
    for (src, dst), kind in sorted(found.items()):
        tc, lz = per_class_flags.get(src, {}).get(dst, (False, False))
        # Inheritance and structural implements are never type_only.
        if kind in {"extends", "implements", "composition"}:
            tc = False
        edges.append(ClassEdge(src=src, dst=dst, kind=kind, type_only=tc, lazy=lz))
    return edges


def _extract_classes_from_files(
    parsed: list[_ParsedFile],
    resolver: _SymbolResolver,
    *,
    id_mode: str = "dotted",
    layer_override: str | None = None,
    group_prefix: str = "",
) -> tuple[
    dict[str, ClassSymbol],
    dict[str, _ModuleContext],
    dict[str, list[ClassSymbol]],
    dict[str, dict],
]:
    classes_by_id: dict[str, ClassSymbol] = {}
    classes_by_name: dict[str, list[ClassSymbol]] = {}
    contexts: dict[str, _ModuleContext] = {}
    class_facts: dict[str, dict] = {}

    for pf in parsed:
        ctx = _scan_module_context(pf, resolver)
        contexts[pf.mod_name] = ctx
        for fact in pf.data["classes"]:
            stmt_name = fact["name"]
            mod_prefix = (
                pf.rel_path.replace("/", ".") if id_mode == "rel" else pf.mod_name
            )
            cid = f"{mod_prefix}.{stmt_name}" if mod_prefix else stmt_name
            method_sigs = {
                name: _sig_from_data(sig_data)
                for name, sig_data in fact["method_sigs"].items()
            }
            sym = ClassSymbol(
                id=cid,
                name=stmt_name,
                module=pf.mod_name,
                module_path=pf.rel_path,
                package=pf.package,
                group=_group_of(pf.rel_path, group_prefix),
                stereotype=fact["stereotype"],
                layer_override=layer_override,
                methods=list(fact["methods"]),
                method_sigs=method_sigs,
            )
            classes_by_id[cid] = sym
            classes_by_name.setdefault(stmt_name, []).append(sym)
            class_facts[cid] = fact
    return classes_by_id, contexts, classes_by_name, class_facts


def _collect_module_ops(
    body: list[ast.stmt], mod_name: str
) -> tuple[list[str], list[str], list[str]]:
    funcs, ops, class_names = _collect_ops_raw(body)
    mod_classes = [f"{mod_name}.{name}" for name in class_names]
    return funcs, ops, mod_classes


def _resolve_cache_options(
    use_cache: bool | None, cache_dir: Path | None
) -> tuple[bool, Path]:
    if use_cache is None:
        use_cache = os.environ.get("SWARM_ARCH_CACHE", "1").strip() != "0"
    resolved_dir = cache_dir if cache_dir is not None else default_cache_dir()
    return bool(use_cache), resolved_dir


def scan_sources(
    roots: Sequence[Path] | Path,
    use_cache: bool | None = None,
    cache_dir: Path | None = None,
) -> ScanResult:
    """Scan one or more Python source roots into a unified ScanResult."""
    root_list = [roots] if isinstance(roots, Path) else list(roots)
    root_packages = {
        r.resolve().name
        for r in root_list
        if r.resolve().exists() and r.resolve().name != "src"
    }
    cache_enabled, resolved_cache_dir = _resolve_cache_options(use_cache, cache_dir)
    parsed, pkg_to_init = _discover_files(
        root_list, use_cache=cache_enabled, cache_dir=resolved_cache_dir
    )
    if not parsed:
        return ScanResult()

    resolver = _SymbolResolver(parsed, pkg_to_init, root_packages)
    classes_by_id, contexts, classes_by_name, class_facts = (
        _extract_classes_from_files(parsed, resolver, id_mode="dotted")
    )

    # Also build class_id index keyed by dotted module name so _resolve_class_ref matches.
    per_class_flags: dict[str, dict[str, tuple[bool, bool]]] = {}
    for cid, class_fact in class_facts.items():
        sym = classes_by_id[cid]
        ctx = contexts[sym.module]
        flags, _ = _extract_class_relations(
            class_fact, sym, ctx, resolver, classes_by_id, classes_by_name
        )
        per_class_flags[cid] = flags

    modules: dict[str, ModuleInfo] = {}
    all_mod_edges: list[ModuleEdge] = []
    for pf in parsed:
        if pf.is_init and pf.is_empty_init:
            continue
        ctx = contexts[pf.mod_name]
        all_mod_edges.extend(ctx.raw_edges)
        funcs = list(pf.data["functions"])
        ops = list(pf.data["ops"])
        mod_classes = [f"{pf.mod_name}.{name}" for name in pf.data["class_names"]]
        modules[pf.mod_name] = ModuleInfo(
            name=pf.mod_name,
            rel_path=pf.rel_path,
            package=pf.package,
            path=pf.path,
            is_init=pf.is_init,
            functions=funcs,
            ops=ops,
            classes=mod_classes,
            foreign=set(ctx.foreign),
            foreign_refs=set(ctx.foreign_refs),
        )

    # Resolved re-export map per package/module
    reexport_map: dict[str, dict[str, str]] = {}
    for pf in parsed:
        if not pf.is_init or pf.is_empty_init:
            continue
        resolved_pkg: dict[str, str] = {}
        for local, (target, orig) in resolver.raw_exports.get(pf.mod_name, {}).items():
            res_mod, _ = resolver.resolve_symbol(target, orig)
            if res_mod:
                resolved_pkg[local] = res_mod
        if resolved_pkg:
            reexport_map[pf.package] = resolved_pkg

    return ScanResult(
        modules=modules,
        classes=classes_by_id,
        module_edges=_merge_flag_edges(all_mod_edges),
        class_edges=_build_class_edges(classes_by_id, per_class_flags),
        reexports=reexport_map,
    )


def prepare_tree(
    root: Path,
    use_cache: bool | None = None,
    cache_dir: Path | None = None,
) -> tuple[list[_ParsedFile], dict[str, str], _SymbolResolver]:
    """Parse all Python files under *root* once for reuse across subsystem scans."""
    resolved = root.resolve()
    cache_enabled, resolved_cache_dir = _resolve_cache_options(use_cache, cache_dir)
    parsed, pkg_to_init = _discover_files(
        [resolved], use_cache=cache_enabled, cache_dir=resolved_cache_dir
    )
    root_packages = {resolved.name} if resolved.name != "src" else set()
    resolver = _SymbolResolver(parsed, pkg_to_init, root_packages)
    return parsed, pkg_to_init, resolver


def scan_class_packages(
    root: Path,
    packages: Sequence[str],
    *,
    layer: str | None = None,
    prepared: tuple[list[_ParsedFile], dict[str, str], _SymbolResolver] | None = None,
    use_cache: bool | None = None,
    cache_dir: Path | None = None,
) -> tuple[dict[str, ClassSymbol], list[ClassEdge]]:
    """Scan specific subsystem packages under *root*, resolving __init__ re-exports.

    Keys classes by ``rel_path.replace('/', '.') + '.' + ClassName`` to match
    ``tools/design/class_model.py`` class IDs.
    """
    root = root.resolve()
    prefix = packages[0].split("/")[0] if packages else ""
    if prepared is None:
        parsed, _pkg_to_init, resolver = prepare_tree(
            root, use_cache=use_cache, cache_dir=cache_dir
        )
    else:
        parsed, _pkg_to_init, resolver = prepared
    if not parsed:
        return {}, []

    # Determine which files belong to the requested packages.
    selected_paths: set[Path] = set()
    for package in packages:
        target = (root / package).resolve()
        if target.is_file():
            selected_paths.add(target)
        elif target.is_dir():
            for path in sorted(target.rglob("*.py")):
                if not (SKIP_PARTS & set(path.parts)):
                    selected_paths.add(path.resolve())

    if not selected_paths:
        return {}, []

    classes_by_id, contexts, classes_by_name, class_facts = (
        _extract_classes_from_files(
            parsed,
            resolver,
            id_mode="rel",
            layer_override=layer,
            group_prefix=prefix,
        )
    )

    # Note: _resolve_class_ref joins mod_name + sym_name, whereas id_mode="rel" omits root.name.
    # Register a lookup alias so both mod_name.Class and rel_dotted.Class resolve cleanly.
    alias_to_cid: dict[str, ClassSymbol] = dict(classes_by_id)
    for _cid, sym in list(classes_by_id.items()):
        alias_to_cid.setdefault(f"{sym.module}.{sym.name}", sym)

    selected_cids = {
        cid
        for cid, sym in classes_by_id.items()
        if any(pf.mod_name == sym.module and pf.path in selected_paths for pf in parsed)
    }

    per_class_flags: dict[str, dict[str, tuple[bool, bool]]] = {}
    for cid in sorted(selected_cids):
        sym = classes_by_id[cid]
        ctx = contexts[sym.module]
        flags, _ = _extract_class_relations(
            class_facts[cid],
            sym,
            ctx,
            resolver,
            alias_to_cid,
            classes_by_name,
            preferred_ids=selected_cids,
        )

        # Normalize returned flag/list IDs back to sym.id (rel_path dotted IDs)
        def norm_cid(raw_id: str) -> str:
            target = alias_to_cid.get(raw_id)
            return target.id if target is not None else raw_id

        sym.bases = [norm_cid(x) for x in sym.bases]
        sym.composed = sorted(
            {norm_cid(x) for x in sym.composed if norm_cid(x) != sym.id}
        )
        sym.aggregated = sorted(
            {norm_cid(x) for x in sym.aggregated if norm_cid(x) != sym.id}
        )
        excluded = set(sym.bases) | set(sym.composed) | set(sym.aggregated)
        sym.depended = sorted(
            {
                norm_cid(x)
                for x in sym.depended
                if norm_cid(x) != sym.id and norm_cid(x) not in excluded
            }
        )
        sym.type_only_deps = {norm_cid(x) for x in sym.type_only_deps}
        sym.lazy_deps = {norm_cid(x) for x in sym.lazy_deps}
        per_class_flags[cid] = {norm_cid(k): v for k, v in flags.items()}

    scoped_classes = {cid: classes_by_id[cid] for cid in sorted(selected_cids)}
    edges = _build_class_edges(classes_by_id, per_class_flags, scope_ids=selected_cids)
    return scoped_classes, edges
