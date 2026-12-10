"""Rule I7 — version and changelog move together.

The former numbering test went with the directory of one-shot upgrade scripts
and the custom updater that ran them: v3 upgrades the harness with plain git and
the gates, so there is no second record to keep in step.
"""

from __future__ import annotations

import re
from pathlib import Path

PACK = Path(__file__).resolve().parents[2]


def test_a_version_file_exists_and_is_semver():
    version = (PACK / "VERSION").read_text(encoding="utf-8").strip()

    assert re.fullmatch(r"\d+\.\d+\.\d+", version), version


def test_the_changelog_documents_the_current_version():
    version = (PACK / "VERSION").read_text(encoding="utf-8").strip()
    changelog = (PACK / "CHANGELOG.md").read_text(encoding="utf-8")

    assert f"## {version}" in changelog
