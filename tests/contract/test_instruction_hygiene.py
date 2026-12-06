"""Rule 33 — the general tier carries no project, host or toolchain name.

The protocol and tool guides ship to every project and every host, so a project
name, an absolute path, a host product, a language tool, or obsolete workflow
advocacy (`rm -f`, git worktrees, editing tracked `config/pack.json`, raw host
hacks) is a leak that makes the pack unusable elsewhere.
"""

from __future__ import annotations

import re
from pathlib import Path

PACK = Path(__file__).resolve().parents[2]

TIER = [
    PACK / "README.md",
    *sorted((PACK / "protocol").glob("*.md")),
    *sorted((PACK / "constitution").rglob("*.md")),
    PACK / "tools" / "README.md",
    PACK / "tools" / "design" / "README.md",
]
TIER += [
    p
    for p in (PACK / "INSTALL.md", PACK / "CONTRIBUTING.md", PACK / "MIGRATIONS.md")
    if p.is_file()
]

FORBIDDEN = {
    "project name": r"\b(deepstream|control-server|ds91|whalm)\b",
    "host product": r"\b(deepseek|opencode|claude|commandcode|gemini|codex|cursor|windsurf|antigravity)\b",
    "language tool": r"\b(pytest|ruff|dryer|crapper)\b",
    "absolute path": r"/home/",
    "stale rm -f": r"\brm\s+-[a-zA-Z]*f\b",
    "legacy analyzer": r"\bbb\s+(--config|gherkin-)|\btree[-_]sitter",
    "raw codegraph": r"\bcodegraph\b",
    "continue dispatch hack": r'one word\s*[—-]\s*`?Continue`?|"Continue"',
    "git worktree command": r"\bgit\s+worktree\s+(add|create|move|remove|prune|list)\b",
}

_WORKTREE_ALLOW = re.compile(
    r"\b(no|never|zero|without|absent|ban|free|not|neither|opt-in|isolation_mode|managed)\b|worktree-free",
    re.IGNORECASE,
)
_PACK_JSON_ALLOW = re.compile(
    r"\b(legacy|never|do not|deprecated|fallback|local|only)\b",
    re.IGNORECASE,
)


def _label(path: Path) -> str:
    try:
        return str(path.relative_to(PACK))
    except ValueError:
        return path.name


def _hits(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    found = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        for label, pattern in FORBIDDEN.items():
            match = re.search(pattern, line, re.IGNORECASE)
            if match:
                found.append(
                    f"{_label(path)}:{line_number}: {label} "
                    f"{match.group(0)!r} — {line.strip()[:80]}"
                )
        if re.search(r"\bworktrees?\b", line, re.IGNORECASE) and not _WORKTREE_ALLOW.search(line):
            found.append(
                f"{_label(path)}:{line_number}: worktree advocacy — {line.strip()[:80]}"
            )
        if re.search(r"config/pack\.json", line, re.IGNORECASE) and not _PACK_JSON_ALLOW.search(line):
            found.append(
                f"{_label(path)}:{line_number}: primary/edit pack.json instruction — {line.strip()[:80]}"
            )
    return found


def test_the_general_tier_names_no_project_host_or_toolchain():
    problems = [problem for path in TIER for problem in _hits(path)]

    assert not problems, "leaks in the general tier:\n" + "\n".join(problems)


def test_the_guard_would_catch_a_leak(tmp_path):
    leaked = tmp_path / "leak.md"
    leaked.write_text("Run pytest in /home/me/project for deepstream.\n", encoding="utf-8")

    problems = _hits(leaked)

    assert len(problems) == 3


def test_the_guard_catches_host_and_obsolete_workflow_leaks(tmp_path):
    leaked = tmp_path / "obsolete.md"
    leaked.write_text(
        "Use gemini or codex with git worktree add and edit config/pack.json.\n"
        "Run rm -f tmp/out.json and codegraph explore foo.\n",
        encoding="utf-8",
    )

    problems = _hits(leaked)

    assert any("host product" in p for p in problems)
    assert any("git worktree command" in p for p in problems)
    assert any("pack.json" in p for p in problems)
    assert any("stale rm -f" in p for p in problems)
    assert any("raw codegraph" in p for p in problems)


def test_no_tracked_project_wiring_or_architecture_dumps_exist():
    assert not (PACK / "config" / "pack.json").exists()
    assert not (PACK / "architecture").exists()


def test_config_and_examples_contain_no_project_leaks():
    leak_re = re.compile(
        r"ds91|deepstream|control-server|whalm|protector-ai|mediamtx|pyservicemaker|192\.168\.|/home/",
        re.IGNORECASE,
    )
    targets = [
        PACK / "config" / "pack.example.json",
        PACK / "config" / "pack.schema.json",
        PACK / "PROJECT.md.example",
        *sorted((PACK / "examples").rglob("*")),
    ]
    leaks: list[str] = []
    for path in targets:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for line_number, line in enumerate(text.splitlines(), start=1):
            match = leak_re.search(line)
            if match:
                leaks.append(f"{_label(path)}:{line_number}: {match.group(0)!r}")
    assert not leaks, "leaks in shipped config/examples:\n" + "\n".join(leaks)
