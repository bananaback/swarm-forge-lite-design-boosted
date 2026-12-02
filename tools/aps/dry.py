#!/usr/bin/env python3
"""Report-only DRY and synonym analyzer for APS JSON IR files."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from pathlib import Path
from typing import Any

PARAMETER_RE = re.compile(r"<([A-Za-z0-9_]+)>")
NORMALIZED_SLOT_RE = re.compile(r"<_[0-9]+>")
NON_TOKEN_RE = re.compile(r"[^a-z0-9]+")
REGEX_META_RE = re.compile(r"([\\.+*?()|\[\]{}^$])")
STOP_WORDS = frozenset(
    {"a", "an", "and", "are", "is", "of", "the", "to", "with", "in", "has", "have"}
)

_KIND_RANK = {
    "duplicate-in-scenario": 0,
    "exact-duplicate": 1,
    "placeholder-variant": 2,
    "near-duplicate": 3,
}


def normalize_placeholders(text: str) -> str:
    """Replace `<name>` placeholders with sequential `<_1>`, `<_2>`, ... slots."""
    index = 0

    def _replace(_match: re.Match[str]) -> str:
        nonlocal index
        index += 1
        return f"<_{index}>"

    return PARAMETER_RE.sub(_replace, text)


def canonical_from_normalized(normalized: str) -> str:
    """Replace normalized `<_n>` slots with `<value>`, `<value_2>`, ..."""
    index = 0

    def _replace(_match: re.Match[str]) -> str:
        nonlocal index
        index += 1
        return "<value>" if index == 1 else f"<value_{index}>"

    return NORMALIZED_SLOT_RE.sub(_replace, normalized)


def regex_quote(text: str) -> str:
    """Escape regex metacharacters matching the Clojure/APS spec."""
    return REGEX_META_RE.sub(r"\\\1", text)


def regex_from_normalized(normalized: str) -> str:
    """Build a candidate regex anchored at line boundaries from normalized text."""
    return "^" + NORMALIZED_SLOT_RE.sub("(.+)", normalized) + "$"


def exact_pattern(text: str) -> str:
    """Build an anchored exact-match regex for a step text."""
    return "^" + regex_quote(text) + "$"


def tokens(text: str) -> frozenset[str]:
    """Extract normalized non-stopword alphanumeric tokens from step text."""
    stripped = PARAMETER_RE.sub(" ", text).lower()
    cleaned = NON_TOKEN_RE.sub(" ", stripped).strip()
    if not cleaned:
        return frozenset()
    return frozenset(
        tok for tok in cleaned.split() if len(tok) > 1 and tok not in STOP_WORDS
    )


def _round3(value: float) -> int | float:
    rounded = math.floor(value * 1000.0 + 0.5) / 1000.0
    as_int = int(rounded)
    return as_int if rounded == float(as_int) else rounded


def _location(
    section: str,
    scenario_index: int | None,
    scenario_name: str | None,
    step_index: int,
    keyword: str,
) -> dict[str, Any]:
    loc: dict[str, Any] = {"section": section}
    if scenario_index is not None:
        loc["scenario_index"] = scenario_index
    if scenario_name:
        loc["scenario_name"] = scenario_name
    loc["step_index"] = step_index
    loc["keyword"] = keyword
    return loc


def _collect_steps(feature: dict[str, Any]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for index, step in enumerate(feature.get("background") or []):
        text = step["text"]
        keyword = step["keyword"]
        entries.append(
            {
                "text": text,
                "keyword": keyword,
                "location": _location("background", None, None, index, keyword),
                "normalized": normalize_placeholders(text),
            }
        )
    for scenario_index, scenario in enumerate(feature.get("scenarios") or []):
        scenario_name = scenario.get("name")
        for step_index, step in enumerate(scenario.get("steps") or []):
            text = step["text"]
            keyword = step["keyword"]
            entries.append(
                {
                    "text": text,
                    "keyword": keyword,
                    "location": _location(
                        "scenario", scenario_index, scenario_name, step_index, keyword
                    ),
                    "normalized": normalize_placeholders(text),
                }
            )
    return entries


def _members_by_text(entries: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    grouped: dict[str, dict[str, Any]] = {}
    for entry in entries:
        text = entry["text"]
        member = grouped.get(text)
        if member is None:
            member = {"text": text, "locations": []}
            grouped[text] = member
        member["locations"].append(entry["location"])
    return {text: grouped[text] for text in sorted(grouped)}


def _duplicate_in_scenario_findings(
    entries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    groups: dict[tuple[Any, ...], dict[str, Any]] = {}
    for entry in entries:
        loc = entry["location"]
        if loc["section"] == "background":
            key: tuple[Any, ...] = ("background", entry["text"])
        else:
            key = ("scenario", loc.get("scenario_index", -1), entry["text"])
        member = groups.get(key)
        if member is None:
            member = {"text": entry["text"], "locations": []}
            groups[key] = member
        member["locations"].append(loc)

    findings: list[dict[str, Any]] = []
    for member in groups.values():
        if len(member["locations"]) < 2:
            continue
        text = member["text"]
        findings.append(
            {
                "kind": "duplicate-in-scenario",
                "confidence": "high",
                "canonical_candidate": text,
                "pattern_candidate": exact_pattern(text),
                "members": [member],
                "reason": "same step text appears more than once in the same background or scenario",
                "suggested_action": (
                    "Review the scenario for an accidental repeated step; "
                    "keep it only if the repeated execution is intentional."
                ),
            }
        )
    return findings


def _exact_duplicate_findings(
    by_text: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for member in by_text.values():
        if len(member["locations"]) < 2:
            continue
        text = member["text"]
        findings.append(
            {
                "kind": "exact-duplicate",
                "confidence": "high",
                "canonical_candidate": text,
                "pattern_candidate": exact_pattern(text),
                "members": [member],
                "reason": "same step text appears more than once in the IR",
                "suggested_action": (
                    "Treat this as a vocabulary reuse audit; "
                    "repeated use across scenarios is usually acceptable."
                ),
            }
        )
    return findings


def _placeholder_variant_findings(
    entries: list[dict[str, Any]],
    by_text: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    groups: dict[str, set[str]] = {}
    for entry in entries:
        normalized = entry["normalized"]
        text = entry["text"]
        if normalized == text:
            continue
        groups.setdefault(normalized, set()).add(text)

    findings: list[dict[str, Any]] = []
    for normalized, texts in groups.items():
        if len(texts) < 2:
            continue
        findings.append(
            {
                "kind": "placeholder-variant",
                "confidence": "high",
                "canonical_candidate": canonical_from_normalized(normalized),
                "pattern_candidate": regex_from_normalized(normalized),
                "members": [by_text[text] for text in sorted(texts)],
                "reason": "step text is identical after replacing placeholder names with generic slots",
                "suggested_action": (
                    "Review the feature wording and normalize the Gherkin "
                    "if the different placeholder names do not add meaning."
                ),
            }
        )
    return findings


def _similarity_findings(by_text: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    texts = sorted(by_text.keys())
    # Precompute normalized form and tokens once per unique step (O(N), not O(N^2)).
    norm_by_text = {text: normalize_placeholders(text) for text in texts}
    tokens_by_text = {text: tokens(norm_by_text[text]) for text in texts}

    inverted: dict[str, list[int]] = {}
    for index, text in enumerate(texts):
        for tok in tokens_by_text[text]:
            inverted.setdefault(tok, []).append(index)

    findings: list[dict[str, Any]] = []
    for left_idx, left in enumerate(texts):
        left_tokens = tokens_by_text[left]
        if not left_tokens:
            continue
        left_norm = norm_by_text[left]
        candidates: set[int] = set()
        for tok in left_tokens:
            for right_idx in inverted[tok]:
                if right_idx > left_idx:
                    candidates.add(right_idx)
        for right_idx in sorted(candidates):
            right = texts[right_idx]
            right_norm = norm_by_text[right]
            if left_norm == right_norm:
                continue
            right_tokens = tokens_by_text[right]
            shared = len(left_tokens & right_tokens)
            total = len(left_tokens) + len(right_tokens) - shared
            score = shared / total
            if score < 0.45:
                continue
            if score >= 0.72:
                kind = "near-duplicate"
                reason = "step texts are highly similar after placeholder normalization"
            else:
                kind = "possible-synonym"
                reason = "step texts share many non-placeholder tokens and may describe the same concept"
            findings.append(
                {
                    "kind": kind,
                    "confidence": "medium",
                    "members": [by_text[left], by_text[right]],
                    "reason": reason,
                    "suggested_action": (
                        "Review manually before editing; normalize the Gherkin "
                        "only when the different wording is accidental drift."
                    ),
                    "score": _round3(score),
                }
            )
    return findings


def _finding_sort_key(finding: dict[str, Any]) -> tuple[int, float, str]:
    members = finding.get("members") or []
    sort_text = (
        "\u0000".join(member["text"] for member in members)
        if members
        else finding["kind"]
    )
    return (
        _KIND_RANK.get(finding["kind"], 4),
        -float(finding.get("score") or 0),
        sort_text,
    )


def analyze(feature: dict[str, Any], *, include_exact: bool = False) -> dict[str, Any]:
    """Analyze a parsed IR feature dict and return a DRY report dict."""
    entries = _collect_steps(feature)
    by_text = _members_by_text(entries)
    findings = _duplicate_in_scenario_findings(entries)
    if include_exact:
        findings.extend(_exact_duplicate_findings(by_text))
    findings.extend(_placeholder_variant_findings(entries, by_text))
    findings.extend(_similarity_findings(by_text))
    findings.sort(key=_finding_sort_key)

    return {
        "schema_version": 1,
        "feature_name": feature.get("name"),
        "summary": {
            "step_occurrences": len(entries),
            "unique_steps": len(by_text),
            "findings": len(findings),
        },
        "findings": findings,
    }


def check_ir_dry(
    ir_doc_or_path: dict[str, Any] | str | os.PathLike[str],
    *,
    include_exact: bool = False,
) -> dict[str, Any]:
    """Load an IR JSON file or dict and return the DRY report dict."""
    if isinstance(ir_doc_or_path, dict):
        feature = ir_doc_or_path
    elif isinstance(ir_doc_or_path, (str, os.PathLike)):
        raw = Path(ir_doc_or_path).read_text(encoding="utf-8")
        loaded = json.loads(raw)
        if not isinstance(loaded, dict):
            raise TypeError("IR JSON root must be an object")
        feature = loaded
    else:
        raise TypeError(
            f"expected dict, str, or PathLike, got {type(ir_doc_or_path).__name__}"
        )
    return analyze(feature, include_exact=include_exact)


def _strip_nil(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_nil(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_strip_nil(item) for item in value]
    return value


def write_json(path: str | os.PathLike[str], report: dict[str, Any]) -> Path:
    """Write a DRY report as pretty-printed JSON."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    cleaned = _strip_nil(report)
    target.write_text(
        json.dumps(cleaned, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return target


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for `gherkin-ir-dry-checker`."""
    parser = argparse.ArgumentParser(
        prog="gherkin-ir-dry-checker",
        description="Analyze a parsed APS JSON IR file for duplicate or similar steps.",
    )
    parser.add_argument(
        "--include-exact",
        action="store_true",
        help="Include exact duplicate steps across the whole IR.",
    )
    parser.add_argument("json_ir", help="Path to the input JSON IR file.")
    parser.add_argument(
        "report_output", help="Path to write the output DRY report JSON."
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint matching `gherkin-ir-dry-checker [--include-exact] <json-ir> <report-output>`."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = check_ir_dry(args.json_ir, include_exact=args.include_exact)
        write_json(args.report_output, report)
    except (
        OSError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        TypeError,
        KeyError,
        ValueError,
    ) as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
