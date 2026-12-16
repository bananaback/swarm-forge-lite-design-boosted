"""Contract tests for canonical role naming and zero-AGENTS.md cold start.

The pack ships to collaborative repositories where the team owns any
``AGENTS.md``. Cold start must therefore self-anchor at ``<PACK>/README.md`` and
``constitution.md``, and every general doc must use the canonical
``planner-lead`` role name.
"""

from __future__ import annotations

import re
from pathlib import Path

PACK = Path(__file__).resolve().parents[2]

CANONICAL_WARMUP = (
    "Hello planner-lead, read this pack in cold-start order to warm up your "
    "context and tell me when you are ready."
)

SIDECAR_STATUSES = (
    "code_drift",
    "history_diverged",
    "upstream_doc_changes",
    "new_baseline_forbidden",
)


def _general_tier() -> list[Path]:
    paths = [
        PACK / "README.md",
        *sorted(PACK.glob("constitution*.md")),
        *sorted((PACK / "protocol").glob("*.md")),
        PACK / "tools" / "README.md",
    ]
    paths += [
        path
        for path in (PACK / "INSTALL.md", PACK / "CONTRIBUTING.md")
        if path.is_file()
    ]
    return paths


def _normalized(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8").split())


def test_no_orchestrator_or_team_planner_role_drift_exists():
    drift = re.compile(r"\borchestrator\b|\bteam[-\s]?planner\b", re.IGNORECASE)
    problems: list[str] = []
    for path in _general_tier():
        for line_number, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1
        ):
            match = drift.search(line)
            if match:
                problems.append(
                    f"{path.relative_to(PACK)}:{line_number}: {match.group(0)!r} — "
                    f"{line.strip()[:80]}"
                )

    assert not problems, "role-name drift:\n" + "\n".join(problems)


def test_readme_and_planner_lead_use_the_canonical_warmup_sentence():
    for relative in ("README.md", "protocol/planner-lead.md"):
        text = _normalized(PACK / relative)

        assert CANONICAL_WARMUP in text, relative
        assert not re.search(r"Hello\s+orchestrator", text, re.IGNORECASE), relative


def test_cold_start_states_zero_reliance_on_target_repo_agents_md():
    zero_reliance = re.compile(
        r"(?:zero (?:dependency|dependence|reliance)|does not rely|never relies|"
        r"without relying)[^.]{0,200}AGENTS\.md",
        re.IGNORECASE,
    )
    for relative in ("README.md", "protocol/planner-lead.md"):
        text = _normalized(PACK / relative)

        assert "AGENTS.md" in text, relative
        assert zero_reliance.search(text), relative


def test_planner_lead_documents_drift_reconciliation_and_forbids_blind_mark():
    text = _normalized(PACK / "protocol" / "planner-lead.md")

    for marker in ("Adopt", "Defect", "Ambiguous"):
        assert marker in text, marker
    assert "sf vault sync --diff" in text
    assert "sf vault sync --mark --verify --ack" in text
    forbid = re.compile(
        r"(?:never|do not|forbid|prohibit)[^.]{0,200}(?:--mark|--force)",
        re.IGNORECASE,
    )
    assert forbid.search(text), "planner-lead must forbid blind --mark / --force"


def test_sidecar_docs_report_all_fail_closed_drift_states():
    docs = (
        "README.md",
        "protocol/README.md",
        "protocol/planner-lead.md",
        "tools/README.md",
    )
    for relative in docs:
        text = _normalized(PACK / relative)
        for status in SIDECAR_STATUSES:
            assert status in text, f"{relative} missing {status}"
        assert "fail" in text.lower(), relative


def test_docs_reflect_occ_soft_scopes_not_strict_disjoint_locking():
    stale = re.compile(
        r"strictly disjoint|same-wave workers never own the same file",
        re.IGNORECASE,
    )
    problems: list[str] = []
    for path in _general_tier():
        for line_number, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1
        ):
            match = stale.search(line)
            if match:
                problems.append(
                    f"{path.relative_to(PACK)}:{line_number}: {match.group(0)!r}"
                )

    assert not problems, "stale pessimistic locking prose:\n" + "\n".join(problems)
    planner = _normalized(PACK / "protocol" / "planner-lead.md")
    assert "OCC" in planner
    assert "sf integrate train" in planner
