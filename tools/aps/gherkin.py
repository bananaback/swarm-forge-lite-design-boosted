#!/usr/bin/env python3
"""Parse the APS Gherkin subset into the canonical JSON IR."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

PARAMETER_RE = re.compile(r"<([A-Za-z0-9_]+)>")
STEP_PREFIXES = ("Given ", "When ", "Then ", "And ")
STRIP_EMPTY_KEYS = frozenset({"background", "parameters", "tags"})
TAG_PREFIX = "@"


class GherkinParseError(ValueError):
    """Raised when a feature file violates the APS Gherkin subset."""


def extract_parameters(text: str) -> list[str]:
    """Return placeholder names from step text in appearance order."""
    return PARAMETER_RE.findall(text)


def _parse_step(line: str) -> dict[str, Any]:
    parts = line.split(" ", 1)
    keyword = parts[0]
    text = (parts[1] if len(parts) > 1 else "").strip()
    step: dict[str, Any] = {"keyword": keyword, "text": text}
    params = extract_parameters(text)
    if params:
        step["parameters"] = params
    return step


def _parse_tags(line: str, line_no: int) -> list[str]:
    """Return tag names from one `@tag` line, without the leading `@`."""
    tags = []
    for token in line.split():
        name = token[len(TAG_PREFIX) :] if token.startswith(TAG_PREFIX) else ""
        if not name:
            raise GherkinParseError(
                f"line {line_no}: malformed tag {token!r} "
                "(tags are whitespace-separated names after '@')"
            )
        tags.append(name)
    return tags


def _parse_table_row(line: str) -> list[str]:
    body = line.strip().removeprefix("|").removesuffix("|")
    parts = body.split("|")
    while len(parts) > 1 and parts[-1] == "":
        parts.pop()
    return [cell.strip() for cell in parts]


def _strip_empty_keys(value: Any, keys: frozenset[str] = STRIP_EMPTY_KEYS) -> Any:
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            cleaned = _strip_empty_keys(item, keys)
            if cleaned is None:
                continue
            if (
                key in keys
                and isinstance(cleaned, (list, dict, tuple, set))
                and not cleaned
            ):
                continue
            result[key] = cleaned
        return result
    if isinstance(value, list):
        return [_strip_empty_keys(item, keys) for item in value]
    return value


def parse_string(source: str) -> dict[str, Any]:
    """Parse a Gherkin feature string into the canonical IR dict.

    Tags are accepted only immediately before `Feature:`, `Scenario:` or
    `Scenario Outline:` (blank lines and comments may sit in between). A tag in
    any other position is a parsing error. Tags are emitted as a `tags` list of
    bare names, and the key is omitted when there are none so an untagged
    feature keeps the same IR.
    """
    feature: dict[str, Any] = {"name": "", "scenarios": []}
    current: int | None = None
    section = "none"
    headers: list[str] | None = None
    pending_tags: list[str] = []
    pending_line = 0

    def take_tags() -> list[str]:
        nonlocal pending_tags, pending_line
        tags = pending_tags
        pending_tags = []
        pending_line = 0
        return tags

    def refuse_tags(what: str) -> None:
        raise GherkinParseError(f"line {pending_line}: tag cannot precede {what}")

    for line_index, raw in enumerate(re.split(r"\r?\n", source)):
        line_no = line_index + 1
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(TAG_PREFIX):
            pending_tags.extend(_parse_tags(line, line_no))
            if not pending_line:
                pending_line = line_no
            continue
        if line.startswith("Feature:"):
            if feature["name"]:
                if pending_tags:
                    refuse_tags("a second feature declaration")
                pending_tags = []
                pending_line = 0
            else:
                tags = take_tags()
                if tags:
                    feature["tags"] = tags
            feature["name"] = line[len("Feature:") :].strip()
            current = None
            section = "none"
            headers = None
        elif line == "Background:":
            if pending_tags:
                refuse_tags("Background:")
            current = None
            section = "background"
            headers = None
        elif line.startswith("Scenario Outline:"):
            scenario: dict[str, Any] = {
                "name": line[len("Scenario Outline:") :].strip(),
                "steps": [],
                "examples": [],
            }
            tags = take_tags()
            if tags:
                scenario["tags"] = tags
            current = len(feature["scenarios"])
            feature["scenarios"].append(scenario)
            section = "scenario"
            headers = None
        elif line.startswith("Scenario:"):
            scenario = {
                "name": line[len("Scenario:") :].strip(),
                "steps": [],
                "examples": [],
            }
            tags = take_tags()
            if tags:
                scenario["tags"] = tags
            current = len(feature["scenarios"])
            feature["scenarios"].append(scenario)
            section = "scenario"
            headers = None
        elif line == "Examples:":
            if pending_tags:
                refuse_tags("Examples:")
            if current is None:
                raise GherkinParseError(f"line {line_no}: examples outside scenario")
            section = "examples"
            headers = None
        elif line.startswith("|"):
            if pending_tags:
                refuse_tags("an examples table row")
            if section != "examples" or current is None:
                continue
            cells = _parse_table_row(line)
            if headers is None:
                headers = cells
                continue
            if len(cells) != len(headers):
                raise GherkinParseError(
                    f"line {line_no}: example row has {len(cells)} cells, header has {len(headers)}"
                )
            feature["scenarios"][current]["examples"].append(dict(zip(headers, cells)))
        elif line.startswith(STEP_PREFIXES):
            if pending_tags:
                refuse_tags("a step")
            step = _parse_step(line)
            if section == "background":
                feature.setdefault("background", []).append(step)
            elif section in ("scenario", "examples"):
                if current is None:
                    raise GherkinParseError(f"line {line_no}: step outside scenario")
                feature["scenarios"][current]["steps"].append(step)
                section = "scenario"
            else:
                raise GherkinParseError(
                    f"line {line_no}: step outside background or scenario"
                )
        elif pending_tags:
            raise GherkinParseError(
                f"line {pending_line}: tag is not followed by a feature or scenario"
            )

    if pending_tags:
        raise GherkinParseError(
            f"line {pending_line}: tag is not followed by a feature or scenario"
        )
    if not feature["name"].strip():
        raise GherkinParseError("missing feature declaration")
    return feature


def parse_file(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Read and parse a `.feature` file into the canonical IR dict."""
    return parse_string(Path(path).read_text(encoding="utf-8"))


def parse_feature(text_or_path: str | os.PathLike[str]) -> dict[str, Any]:
    """Parse Gherkin from a `Path`, existing file path string, or Gherkin text."""
    if isinstance(text_or_path, os.PathLike):
        return parse_file(text_or_path)
    if isinstance(text_or_path, str):
        if (
            "\n" not in text_or_path
            and "\r" not in text_or_path
            and not text_or_path.lstrip().startswith("Feature:")
            and Path(text_or_path).is_file()
        ):
            return parse_file(text_or_path)
        return parse_string(text_or_path)
    raise TypeError(f"expected str or PathLike, got {type(text_or_path).__name__}")


def write_json(path: str | os.PathLike[str], feature: dict[str, Any]) -> Path:
    """Write a parsed feature IR as pretty-printed JSON."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    cleaned = _strip_empty_keys(feature)
    target.write_text(
        json.dumps(cleaned, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return target


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for `gherkin-parser`."""
    parser = argparse.ArgumentParser(
        prog="gherkin-parser",
        description="Parse an APS Gherkin feature file into JSON IR.",
    )
    parser.add_argument("feature_file", help="Path to the input .feature file.")
    parser.add_argument("json_output", help="Path to write the output JSON IR.")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint matching `gherkin-parser <feature-file> <json-output>`."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        feature = parse_file(args.feature_file)
        write_json(args.json_output, feature)
    except (GherkinParseError, OSError, UnicodeDecodeError) as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
