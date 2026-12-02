"""Attach crapper's CRAP metrics to the generated model."""

from __future__ import annotations

import json
from pathlib import Path

from edn import loads
from model import CRAP_RED, Model, Node, Summary, crap_risk, summarize


def _entries(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    document = loads(path.read_text(encoding="utf-8"))
    entries = document.get("entries") if isinstance(document, dict) else None
    return list(entries or [])


def _split_class_tail(parts: list[str]) -> tuple[list[str], str | None]:
    """Split module parts from optional class / nested class suffix."""
    class_idx = next(
        (idx for idx, part in enumerate(parts) if part and part[:1].isupper()),
        None,
    )
    if class_idx is None:
        return parts, None
    return parts[:class_idx], ".".join(parts[class_idx:])


def _module_of(namespace: str, package: str, prefix: str) -> tuple[str, str | None]:
    """Resolve both legacy (``...app.a.b.Cls``) and relative (``app.a.b.Cls``) namespaces."""
    ns = namespace.lstrip(".")
    relative: str | None = None
    marker = f".{package}."
    if marker in namespace:
        position = namespace.rfind(marker)
        relative = namespace[position + len(marker) :]
    elif ns == package:
        relative = ""
    elif ns.startswith(package + "."):
        relative = ns[len(package) + 1 :]
    elif package == "src" and ns:
        relative = ns
    else:
        return "", None

    parts = [p for p in relative.split(".") if p]
    module_parts, class_name = _split_class_tail(parts)
    if package == "src":
        module = ".".join(module_parts)
    else:
        module = ".".join([package, *module_parts]) if module_parts else package
    if prefix and module.startswith(prefix + "."):
        module = module[len(prefix) + 1 :]
    return module, class_name


def _lookup_node(
    index: dict[str, Node], module: str, namespace: str, package: str, prefix: str
) -> tuple[Node | None, str | None]:
    if module in index:
        return index[module], module
    init_id = f"{module}.__init__" if module else "__init__"
    if init_id in index:
        return index[init_id], init_id
    # Fallback: match relative namespace directly (e.g. when source_root is "src")
    parts = [p for p in namespace.lstrip(".").split(".") if p]
    mod_parts, _class_name = _split_class_tail(parts)
    direct = ".".join(mod_parts)
    if prefix and direct.startswith(prefix + "."):
        direct = direct[len(prefix) + 1 :]
    for cand in (direct, f"{direct}.__init__", f"{package}.{direct}"):
        if cand in index:
            return index[cand], cand
    return None, None


def attach(model: Model, metrics_path: Path, package: str) -> int:
    """Fill op and node metrics in place. Returns the number of matched entries."""
    index = model.index()
    matched = 0
    for entry in _entries(metrics_path):
        namespace = str(entry.get("namespace", ""))
        name = str(entry.get("name", ""))
        module, class_name = _module_of(namespace, package, model.prefix)
        node, _ = _lookup_node(index, module, namespace, package, model.prefix)
        if node is None:
            continue
        qualified = f"{class_name}.{name}" if class_name else name
        coverage = entry.get("coverage")
        if coverage is not None and coverage > 1.0:
            coverage = coverage / 100.0
        for at, op in enumerate(node.ops):
            if op.name == qualified:
                node.ops[at] = type(op)(
                    name=qualified,
                    cc=entry.get("complexity")
                    if entry.get("complexity") is not None
                    else entry.get("cc"),
                    coverage=coverage,
                    crap=entry.get("crap"),
                )
                matched += 1
                break
    _roll_up(model)
    return matched


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _function_weight(node: Node) -> int:
    """Functions listed on a module, or one when it lists none."""
    return len(node.ops) if node.ops else 1


def _red(n: int) -> Summary:
    """No CRAP data: the red threshold, once per function."""
    return Summary(n=n, mu=CRAP_RED, sigma=0.0, max=CRAP_RED)


def _roll_up(model: Model) -> None:
    for node in model.nodes:
        scores = [op.crap for op in node.ops if op.crap is not None]
        node.cc = sum(op.cc for op in node.ops if op.cc is not None) or None
        node.coverage = _mean(
            [op.coverage for op in node.ops if op.coverage is not None]
        )
        node.summary = summarize(scores) or _red(_function_weight(node))
        node.crap = crap_risk(node.summary)


def attach_mutation(model: Model, mutate_dir: Path, package: str) -> int:
    """Join ``.metrics/mutate`` snapshots by namespace, as the overlay does."""
    if not mutate_dir.is_dir():
        model.mutation_present = False
        return 0
    files = sorted(mutate_dir.glob("*.edn")) + sorted(mutate_dir.glob("*.json"))
    if not files:
        model.mutation_present = False
        return 0
    index = model.index()
    seen: set[str] = set()
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
            document = json.loads(text) if path.suffix == ".json" else loads(text)
        except (OSError, ValueError):
            continue
        if not isinstance(document, dict):
            continue
        namespace = str(document.get("namespace", ""))
        module, _ = _module_of(namespace, package, model.prefix)
        node, matched_id = _lookup_node(index, module, namespace, package, model.prefix)
        if node is None or matched_id is None:
            continue
        seen.add(matched_id)
        forms = {
            str(form.get("id", "")).split("/", 1)[-1]: form
            for form in document.get("forms") or []
            if isinstance(form, dict)
        }
        scored = 0
        for op in node.ops:
            form = forms.get(op.name) or forms.get(op.name.split(".")[-1])
            if form is None:
                continue
            scored += 1
            node.killed += int(form.get("killed") or 0)
            node.survived += int(form.get("survived") or 0)
            node.uncovered = (node.uncovered or 0) + int(form.get("uncovered") or 0)
            node.sites += int(form.get("sites") or 0)
        node.mut_gap += max(len(node.ops) - scored, 0)
    for node in model.nodes:
        if node.id not in seen:
            node.mut_gap = max(len(node.ops), 1)
    model.mutation_present = bool(seen)
    return len(seen)
