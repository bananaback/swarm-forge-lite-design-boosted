"""Unified stdlib Python AST architecture analysis, metrics, and validation core."""

from .metrics import format_metrics_table, module_metrics, package_metrics, strip_prefix
from .scan import (
    ClassEdge,
    ClassSymbol,
    MethodSig,
    ModuleEdge,
    ModuleInfo,
    ScanResult,
    extract_type_refs,
    method_sigs_compatible,
    scan_class_packages,
    scan_sources,
)
from .validate import (
    check_class_layers,
    check_dependency_rule,
    check_forbid_foreign,
    check_unranked,
    find_cycles,
    format_cycle,
    rank_of,
    ranks,
    tarjan_scc,
    validate_architecture,
)

__all__ = [
    "ClassEdge",
    "ClassSymbol",
    "MethodSig",
    "ModuleEdge",
    "ModuleInfo",
    "ScanResult",
    "check_class_layers",
    "check_dependency_rule",
    "check_forbid_foreign",
    "check_unranked",
    "extract_type_refs",
    "find_cycles",
    "format_cycle",
    "format_metrics_table",
    "method_sigs_compatible",
    "module_metrics",
    "package_metrics",
    "rank_of",
    "ranks",
    "scan_class_packages",
    "scan_sources",
    "strip_prefix",
    "tarjan_scc",
    "validate_architecture",
]
