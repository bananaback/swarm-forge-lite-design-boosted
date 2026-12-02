"""The policy: what the diagram is allowed to say, and the dependency rule."""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

_PACK = Path(__file__).resolve().parents[2]
if str(_PACK) not in sys.path:
    sys.path.append(str(_PACK))

from model import KIND_DEPENDENCY, Edge, Node
from tools.arch.validate import rank_of, ranks


class PolicyError(RuntimeError):
    """The policy is missing or malformed."""


@dataclass
class Policy:
    """Namespaces only. The diagram is generated; the policy only orders it."""

    title: str = ""
    root: str = "."
    prefix: str = ""
    order: list[str] = field(default_factory=list)
    levels: list[list[str]] = field(default_factory=list)
    foreign: list[str] = field(default_factory=list)
    edge_kinds: dict[str, str] = field(default_factory=dict)
    omit: list[str] = field(default_factory=list)
    omit_edges: list[list[str]] = field(default_factory=list)
    proposals: list[dict] = field(default_factory=list)
    packages: list[dict] = field(default_factory=list)
    diagrams: list[dict] = field(default_factory=list)
    hierarchical: bool = False
    strict_unranked: bool = False
    forbid_foreign_in: dict[str, list[str]] = field(default_factory=dict)
    check_cycles: bool = False
    sdp_check: bool = False

    @property
    def is_hierarchical(self) -> bool:
        """True when this is a namespace tree, not invented packages."""
        return self.hierarchical or (not self.packages and not self.diagrams)

    @classmethod
    def read(cls, path: Path) -> Policy:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise PolicyError(f"cannot read policy {path}: {error}") from error
        known = {field_name for field_name in cls.__dataclass_fields__}
        return cls(**{key: value for key, value in data.items() if key in known})

    def write(self, path: Path) -> None:
        payload: dict = {
            "title": self.title,
            "root": self.root,
            "prefix": self.prefix,
            "order": self.order,
            "levels": self.levels,
            "foreign": self.foreign,
            "edge_kinds": self.edge_kinds,
            "omit": self.omit,
            "omit_edges": self.omit_edges,
            "proposals": self.proposals,
            "packages": self.packages,
            "diagrams": self.diagrams,
            "hierarchical": self.hierarchical,
        }
        if self.strict_unranked:
            payload["strict_unranked"] = True
        if self.forbid_foreign_in:
            payload["forbid_foreign_in"] = self.forbid_foreign_in
        if self.check_cycles:
            payload["check_cycles"] = True
        if self.sdp_check:
            payload["sdp_check"] = True
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def segment(module_id: str) -> str:
    """The first dotted part, which is the component a proposal refers to."""
    return module_id.split(".", 1)[0]


def omitted(node_id: str, omit: list[str]) -> bool:
    """True when the id is listed in omit or sits under a listed component."""
    return any(node_id == entry or node_id.startswith(entry + ".") for entry in omit)


def apply_edge_kinds(edges: list[Edge], edge_kinds: dict[str, str]) -> None:
    """Rewrite a parser kind from the policy's ``from->to`` table."""
    for edge in edges:
        override = edge_kinds.get(f"{edge.src}->{edge.dst}")
        if override:
            edge.kind = override


def validate(
    nodes: list[Node],
    edges: list[Edge],
    levels: list[list[str]],
    *,
    all_kinds: bool = False,
) -> list[Edge]:
    """Mark violating dependency edges against *levels*.

    When ``all_kinds=True`` (the Uncle Bob Dependency Rule), every edge kind is
    checked — ``edge_kinds`` overrides never exempt an inner -> outer dependency.
    ``all_kinds=False`` is retained only for legacy ``selftest.py`` parity.
    """
    table = ranks(levels)
    violations: list[Edge] = []
    for edge in edges:
        edge.violating = False
        if not all_kinds and edge.kind != KIND_DEPENDENCY:
            continue
        source_rank = rank_of(edge.src, table)
        target_rank = rank_of(edge.dst, table)
        if source_rank is None or target_rank is None:
            continue
        if source_rank < target_rank:
            edge.violating = True
            violations.append(edge)
    violations.sort(key=lambda edge: (edge.src, edge.dst))
    return violations
