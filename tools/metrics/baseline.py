"""Baseline ratcheting and EDN/JSON serialization helpers for CRAP and DRY."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

_EDN_TOKEN = re.compile(
    r'[\s,]*(?:("(?:[^"\\]|\\.)*")|([\[\]{}()])|(:[^\s,\[\]{}()]+)|([^\s,\[\]{}()]+))',
    re.DOTALL,
)


def edn_string(value: str) -> str:
    """Serialize *value* as a double-quoted EDN string."""
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def edn_float(value: float | None, precision: int = 4) -> str:
    """Serialize a float or None as EDN."""
    if value is None:
        return "nil"
    text = f"{value:.{precision}f}".rstrip("0").rstrip(".")
    if "." not in text:
        text += ".0"
    return text


def _unescape_edn(text: str) -> str:
    return (
        text.replace("\\n", "\n")
        .replace("\\t", "\t")
        .replace('\\"', '"')
        .replace("\\\\", "\\")
    )


def _tokenize_edn(text: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    pos = 0
    while pos < len(text):
        match = _EDN_TOKEN.match(text, pos)
        if match is None:
            rem = text[pos:].strip()
            if not rem:
                break
            raise ValueError(f"cannot read EDN near {rem[:24]!r}")
        pos = match.end()
        literal, bracket, keyword, symbol = match.groups()
        if literal is not None:
            tokens.append(("string", _unescape_edn(literal[1:-1])))
        elif bracket is not None:
            tokens.append(("bracket", bracket))
        elif keyword is not None:
            tokens.append(("keyword", keyword[1:]))
        elif symbol is not None:
            tokens.append(("symbol", symbol))
    return tokens


def _edn_atom(kind: str, value: str) -> Any:
    if kind == "keyword":
        return value
    if value == "nil":
        return None
    if value == "true":
        return True
    if value == "false":
        return False
    try:
        return int(value)
    except ValueError:
        pass
    try:
        return float(value)
    except ValueError:
        return value


def loads_edn(text: str) -> Any:
    """Parse a minimal EDN document (maps, vectors, lists, strings, numbers, booleans, nil)."""
    tokens = _tokenize_edn(text)
    index = 0

    def read_value() -> Any:
        nonlocal index
        if index >= len(tokens):
            raise ValueError("unexpected end of EDN")
        kind, raw = tokens[index]
        index += 1
        if kind != "bracket":
            return raw if kind == "string" else _edn_atom(kind, raw)
        if raw == "{":
            out: dict[Any, Any] = {}
            while index < len(tokens) and tokens[index] != ("bracket", "}"):
                k = read_value()
                out[k] = read_value()
            if index >= len(tokens):
                raise ValueError("unterminated EDN map")
            index += 1
            return out
        closing = {"[": "]", "(": ")"}.get(raw)
        if closing is None:
            raise ValueError(f"unexpected EDN token: {raw!r}")
        items: list[Any] = []
        while index < len(tokens) and tokens[index] != ("bracket", closing):
            items.append(read_value())
        if index >= len(tokens):
            raise ValueError("unterminated EDN collection")
        index += 1
        return items

    return read_value()


def load_baseline(path: Path) -> dict[str, dict[str, Any]]:
    """Load a baseline mapping ``{key: {...}}`` from JSON or EDN."""
    text = path.read_text(encoding="utf-8")
    stripped = text.lstrip()
    if path.suffix == ".edn" or stripped.startswith("{:"):
        data = loads_edn(text)
    else:
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = loads_edn(text)
    if not isinstance(data, dict):
        raise TypeError(f"Baseline at {path} must be a mapping")
    if "entries" in data and isinstance(data["entries"], dict) and len(data) == 1:
        data = data["entries"]
    return {str(k): dict(v) for k, v in data.items() if isinstance(v, dict)}


def _dump_edn_dict(data: dict[str, dict[str, Any]]) -> str:
    lines = ["{"]
    for key in sorted(data):
        rec = data[key]
        fields = []
        for field_name in sorted(rec):
            val = rec[field_name]
            if isinstance(val, str):
                rendered = edn_string(val)
            elif isinstance(val, bool):
                rendered = "true" if val else "false"
            elif isinstance(val, int):
                rendered = str(val)
            elif isinstance(val, float):
                rendered = edn_float(val, precision=6)
            elif val is None:
                rendered = "nil"
            else:
                rendered = edn_string(str(val))
            fields.append(f":{field_name} {rendered}")
        lines.append(f" {edn_string(key)} {{{', '.join(fields)}}}")
    lines.append("}")
    return "\n".join(lines) + "\n"


def write_baseline(path: Path, data: dict[str, dict[str, Any]]) -> Path:
    """Write baseline mapping to *path* as JSON (or EDN if suffix is ``.edn``)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix == ".edn":
        path.write_text(_dump_edn_dict(data), encoding="utf-8")
    else:
        path.write_text(
            json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    return path


def crap_entry_key(namespace: str, name: str) -> str:
    """Canonical baseline key for a CRAP entry."""
    return f"{namespace}:{name}" if namespace else name


def crap_baseline_payload(
    entries: list[Any], threshold: float
) -> dict[str, dict[str, Any]]:
    """Build ``{key: {cc, crap, cov}}`` for entries exceeding *threshold*."""
    payload: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if entry.crap is None or entry.crap <= threshold:
            continue
        key = crap_entry_key(entry.namespace, entry.name)
        payload[key] = {
            "cc": entry.cc,
            "crap": entry.crap,
            "cov": entry.coverage,
        }
    return payload


def evaluate_crap_baseline(
    entries: list[Any],
    baseline: dict[str, dict[str, Any]],
    threshold: float,
    strict_changed_files: set[Path] | None = None,
) -> tuple[list[tuple[Any, str]], list[Any]]:
    """Return ``(regressions, new_breaches)`` against *baseline* and *threshold*."""
    regressions: list[tuple[Any, str]] = []
    new_breaches: list[Any] = []
    for entry in entries:
        if entry.crap is None:
            continue
        if strict_changed_files and entry.abs_path in strict_changed_files:
            if entry.crap > threshold:
                new_breaches.append(entry)
            continue
        rec = baseline.get(crap_entry_key(entry.namespace, entry.name))
        if rec is None:
            rec = baseline.get(f"{entry.namespace}.{entry.name}")
        if rec is None:
            if entry.crap > threshold:
                new_breaches.append(entry)
            continue
        rec_crap = rec.get("crap")
        rec_cc = rec.get("cc")
        reasons: list[str] = []
        if rec_crap is not None and entry.crap > float(rec_crap) + 1e-9:
            reasons.append(f"crap {entry.crap:.4f} > baseline {float(rec_crap):.4f}")
        if rec_cc is not None and entry.cc > int(rec_cc):
            reasons.append(f"cc {entry.cc} > baseline {int(rec_cc)}")
        if reasons:
            regressions.append((entry, ", ".join(reasons)))
    return regressions, new_breaches


def dry_pair_key(candidate: Any) -> str:
    """Canonical order-independent baseline key for a DRY duplicate pair."""
    side_a = f"{candidate.left.file}::{candidate.left.name}"
    side_b = f"{candidate.right.file}::{candidate.right.name}"
    first, second = sorted((side_a, side_b))
    return f"{first} <-> {second}"


def dry_baseline_payload(candidates: list[Any]) -> dict[str, dict[str, Any]]:
    """Build ``{pair_key: {score, left, right}}`` for duplicate pairs."""
    payload: dict[str, dict[str, Any]] = {}
    for candidate in candidates:
        key = dry_pair_key(candidate)
        payload[key] = {
            "score": round(float(candidate.score), 6),
            "left": f"{candidate.left.file}::{candidate.left.name}",
            "right": f"{candidate.right.file}::{candidate.right.name}",
        }
    return payload


def evaluate_dry_baseline(
    candidates: list[Any],
    baseline: dict[str, dict[str, Any]],
) -> tuple[list[tuple[Any, str]], list[Any]]:
    """Return ``(regressions, new_pairs)`` for DRY candidates against *baseline*."""
    regressions: list[tuple[Any, str]] = []
    new_pairs: list[Any] = []
    for candidate in candidates:
        key = dry_pair_key(candidate)
        rec = baseline.get(key)
        if rec is None:
            new_pairs.append(candidate)
            continue
        rec_score = rec.get("score")
        if rec_score is not None and candidate.score > float(rec_score) + 1e-6:
            regressions.append(
                (
                    candidate,
                    f"score {candidate.score:.4f} > baseline {float(rec_score):.4f}",
                )
            )
    return regressions, new_pairs
