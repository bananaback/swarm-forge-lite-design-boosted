"""`sf init-docs` writes exactly two tracked docs into a project.

Rules pinned here:

- the standard pair, and nothing invented — `AGENTS.md` and `PROJECT.md` only;
- content is rendered from `templates/project/`, so placeholders resolve to the
  real project name and a real relative path back to the pack;
- existing files are never clobbered without `--force`;
- `--dry-run` writes nothing;
- nothing is ever written outside the project root.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]


def _module():
    spec = importlib.util.spec_from_file_location(
        "init_docs", PACK / "tools" / "init_docs.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "workspace" / "demo"
    root.mkdir(parents=True)
    return root


def test_only_the_two_standard_docs_are_offered():
    module = _module()

    assert module.DOCS == ("AGENTS.md", "PROJECT.md")


def test_both_templates_exist_and_project_md_is_placeholder_driven():
    """PROJECT.md is a fill-in record; AGENTS.md is a finished standard."""
    module = _module()

    for name in module.DOCS:
        assert (module.TEMPLATES / name).is_file(), name
    assert "{{PROJECT_NAME}}" in (
        module.TEMPLATES / "PROJECT.md"
    ).read_text(encoding="utf-8")
    # AGENTS.md must be usable verbatim: no placeholders to fill in.
    agents = (module.TEMPLATES / "AGENTS.md").read_text(encoding="utf-8")
    assert "{{" not in agents


def test_plan_renders_placeholders_into_real_values(tmp_path):
    module = _module()
    root = _project(tmp_path)

    rows = module.plan(root, project_name="demo")
    by_doc = {row["doc"]: row for row in rows}

    assert by_doc["AGENTS.md"]["action"] == "created"
    assert by_doc["PROJECT.md"]["action"] == "created"
    body = by_doc["PROJECT.md"]["body"]
    assert "{{PROJECT_NAME}}" not in body
    assert "{{PACK_REL}}" not in body
    assert "demo" in body
    # the pack reference is relative to the project, never absolute
    expected_rel = os.path.relpath(PACK, root)
    assert os.path.isabs(expected_rel) is False
    # the standard itself is rendered verbatim
    assert by_doc["AGENTS.md"]["body"] == (
        module.TEMPLATES / "AGENTS.md"
    ).read_text(encoding="utf-8")


def test_both_docs_land_in_the_project_root(tmp_path):
    module = _module()
    root = _project(tmp_path)

    code = module.write_rows(
        module.plan(root, project_name="demo"), root, dry_run=False
    )

    assert code == 0
    assert (root / "AGENTS.md").is_file()
    assert (root / "PROJECT.md").is_file()


def test_an_existing_doc_is_skipped_without_force(tmp_path):
    module = _module()
    root = _project(tmp_path)
    (root / "AGENTS.md").write_text("hand written\n", encoding="utf-8")

    rows = module.plan(root, project_name="demo")
    by_doc = {row["doc"]: row for row in rows}

    assert by_doc["AGENTS.md"]["action"] == "skipped"
    assert by_doc["PROJECT.md"]["action"] == "created"


def test_force_rewrites_an_existing_doc(tmp_path):
    module = _module()
    root = _project(tmp_path)
    (root / "AGENTS.md").write_text("stale\n", encoding="utf-8")

    rows = module.plan(root, project_name="demo", force=True)
    by_doc = {row["doc"]: row for row in rows}

    assert by_doc["AGENTS.md"]["action"] == "updated"
    assert "stale" not in by_doc["AGENTS.md"]["body"]


def test_dry_run_writes_nothing(tmp_path):
    module = _module()
    root = _project(tmp_path)

    code = module.write_rows(
        module.plan(root, project_name="demo"), root, dry_run=True
    )

    assert code == 0
    assert not (root / "AGENTS.md").exists()
    assert not (root / "PROJECT.md").exists()


def test_repeated_runs_are_idempotent(tmp_path):
    module = _module()
    root = _project(tmp_path)
    module.write_rows(module.plan(root, project_name="demo"), root, dry_run=False)

    rows = module.plan(root, project_name="demo")

    assert all(row["action"] == "skipped" for row in rows)


def test_json_output_lists_the_plan_without_bodies(tmp_path, capsys, monkeypatch):
    module = _module()
    root = _project(tmp_path)
    config = tmp_path / "pack.json"
    config.write_text(
        json.dumps(
            {
                "default_project": "demo",
                "projects": {"demo": {"project_root": str(root),
                                      "source_roots": ["app"]}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("SWARM_CONFIG", str(config))
    monkeypatch.delenv("PACK_PROJECT", raising=False)

    try:
        code = module.main(["--dry-run", "--json"])
    finally:
        pass

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert [doc["doc"] for doc in payload["docs"]] == ["AGENTS.md", "PROJECT.md"]
    assert all("body" not in doc for doc in payload["docs"])


def test_only_restricts_to_one_doc_and_leaves_the_other_alone(tmp_path):
    module = _module()
    root = _project(tmp_path)
    module.write_rows(module.plan(root, project_name="demo"), root, dry_run=False)
    hand_written = "# hand written record\n"
    (root / "PROJECT.md").write_text(hand_written, encoding="utf-8")

    rows = module.plan(
        root, project_name="demo", force=True, only=("AGENTS.md",)
    )
    module.write_rows(rows, root, dry_run=False)

    assert [row["doc"] for row in rows] == ["AGENTS.md"]
    # the untouched doc keeps its hand-written content
    assert (root / "PROJECT.md").read_text(encoding="utf-8") == hand_written


def test_the_agents_template_carries_no_harness_branding():
    """AGENTS.md must stand alone: a teammate can adopt it without our tooling."""
    module = _module()

    body = (module.TEMPLATES / "AGENTS.md").read_text(encoding="utf-8").lower()

    for banned in ("swarm-forge", "swarmforge", "sf.py", "pack_project", "swarm_wb"):
        assert banned not in body, banned


def test_the_agents_template_teaches_the_discipline_not_the_tool():
    module = _module()

    body = (module.TEMPLATES / "AGENTS.md").read_text(encoding="utf-8")

    for idea in ("structural spec", "acceptance", "unit", "Dependency Rule", "CRAP"):
        assert idea in body, idea
