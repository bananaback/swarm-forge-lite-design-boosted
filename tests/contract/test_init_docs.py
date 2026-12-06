"""Contract tests for ``tools/init_docs.py`` and ``templates/project/``."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

PACK = Path(__file__).resolve().parents[2]


def _load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, PACK / rel_path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _pack_with_project(
    tmp_path: Path, project: Path, *, project_docs_root: str | None = None
) -> Path:
    pack = tmp_path / "pack"
    entry = {"project_root": str(project), "source_roots": ["src"]}
    if project_docs_root is not None:
        entry["project_docs_root"] = project_docs_root
    (pack / "config").mkdir(parents=True)
    (pack / "config" / "pack.local.json").write_text(
        json.dumps(
            {
                "default_project": "my-app",
                "projects": {"my-app": entry},
            }
        ),
        encoding="utf-8",
    )
    return pack


def test_init_docs_bootstraps_all_six_templates_and_is_idempotent(
    tmp_path, monkeypatch, capsys
):
    init_docs = _load_module("init_docs", "tools/init_docs.py")
    proj = tmp_path / "my-app"
    proj.mkdir(parents=True)
    pack = _pack_with_project(tmp_path, proj)
    monkeypatch.setattr(init_docs, "PACK", pack)

    assert init_docs.main(["--project", "my-app", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["actions"]) == 6

    for doc in init_docs.DOC_FILES:
        path = proj / doc
        assert path.is_file(), f"missing {doc}"
        text = path.read_text(encoding="utf-8")
        assert "{{PROJECT_NAME}}" not in text
        assert "{{PACK_REL}}" not in text
        assert "my-app" in text

    # Existing edits are preserved without --force
    (proj / "WISHLIST.md").write_text("# Custom Wishlist\n- keep me\n", encoding="utf-8")
    assert init_docs.main(["--project", "my-app"]) == 0
    capsys.readouterr()
    assert "keep me" in (proj / "WISHLIST.md").read_text(encoding="utf-8")

    # --force overwrites
    assert init_docs.main(["--project", "my-app", "--force"]) == 0
    capsys.readouterr()
    assert "keep me" not in (proj / "WISHLIST.md").read_text(encoding="utf-8")


def test_root_and_dir_write_all_docs_with_accurate_pack_relative_path(
    tmp_path, monkeypatch, capsys
):
    init_docs = _load_module("init_docs", "tools/init_docs.py")
    proj = tmp_path / "my-app"
    proj.mkdir()
    pack = _pack_with_project(tmp_path, proj)
    monkeypatch.setattr(init_docs, "PACK", pack)
    target = proj / "docs" / "project"
    expected_rel = os.path.relpath(pack.resolve(), target.resolve()).replace(
        os.sep, "/"
    )

    assert (
        init_docs.main(
            ["--root", str(proj), "--dir", "docs/project", "--json"]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["actions"] == [f"write: {target / doc}" for doc in init_docs.DOC_FILES]

    for doc in init_docs.DOC_FILES:
        path = target / doc
        assert path.is_file(), f"missing {doc}"
        text = path.read_text(encoding="utf-8")
        assert "{{PACK_REL}}" not in text
        if "{{PACK_REL}}" in (PACK / "templates" / "project" / doc).read_text(
            encoding="utf-8"
        ):
            assert f"{expected_rel}/" in text, f"{doc} has a wrong PACK_REL"


def test_dry_run_reports_writes_without_touching_disk(
    tmp_path, monkeypatch, capsys
):
    init_docs = _load_module("init_docs", "tools/init_docs.py")
    proj = tmp_path / "my-app"
    proj.mkdir()
    pack = _pack_with_project(tmp_path, proj)
    monkeypatch.setattr(init_docs, "PACK", pack)
    target = proj / "docs" / "project"

    assert (
        init_docs.main(
            ["--root", str(proj), "--dir", "docs/project", "--dry-run"]
        )
        == 0
    )
    output = capsys.readouterr().out
    assert output.splitlines() == [
        f"write: {target / doc}" for doc in init_docs.DOC_FILES
    ]
    assert not target.exists()


def test_missing_project_root_and_unknown_project_exit_one(
    tmp_path, monkeypatch, capsys
):
    init_docs = _load_module("init_docs", "tools/init_docs.py")
    proj = tmp_path / "my-app"
    proj.mkdir()
    pack = _pack_with_project(tmp_path, proj)
    monkeypatch.setattr(init_docs, "PACK", pack)
    monkeypatch.delenv("PACK_PROJECT", raising=False)
    missing = tmp_path / "does-not-exist"

    assert init_docs.main(["--root", str(missing)]) == 1
    err = capsys.readouterr().err
    assert "project root not found" in err
    assert str(missing) in err

    assert init_docs.main(["--project", "ghost"]) == 1
    err = capsys.readouterr().err
    assert "unknown project 'ghost'" in err
    assert "known: my-app" in err


def test_project_docs_root_config_is_used_when_dir_is_omitted(
    tmp_path, monkeypatch, capsys
):
    init_docs = _load_module("init_docs", "tools/init_docs.py")
    proj = tmp_path / "my-app"
    proj.mkdir()
    pack = _pack_with_project(tmp_path, proj, project_docs_root="docs/project")
    monkeypatch.setattr(init_docs, "PACK", pack)
    monkeypatch.delenv("PACK_PROJECT", raising=False)

    assert init_docs.main(["--project", "my-app"]) == 0
    capsys.readouterr()

    assert sorted(p.name for p in (proj / "docs" / "project").glob("*.md")) == sorted(
        init_docs.DOC_FILES
    )
    assert not (proj / "AGENTS.md").exists()


def test_project_doc_templates_pass_instruction_hygiene():
    import re

    hygiene = _load_module("hygiene", "tests/contract/test_instruction_hygiene.py")
    tpl_dir = PACK / "templates" / "project"
    assert tpl_dir.is_dir()
    problems: list[str] = []
    for path in sorted(tpl_dir.glob("*.md")):
        if path.name == "AGENTS.md":
            # Strip the intentional CODEGRAPH X-Ray block and "codegraph explore" hint
            raw = path.read_text(encoding="utf-8")
            stripped = (
                re.sub(
                    r"<!-- CODEGRAPH_START -->.*?<!-- CODEGRAPH_END -->",
                    "",
                    raw,
                    flags=re.DOTALL,
                )
                .replace("codegraph explore", "index explore")
                .replace("`.codegraph`", "`.index`")
            )
            for lineno, line in enumerate(stripped.splitlines(), start=1):
                for label, pattern in hygiene.FORBIDDEN.items():
                    match = re.search(pattern, line, re.IGNORECASE)
                    if match:
                        problems.append(
                            f"AGENTS.md:{lineno}: {label} {match.group(0)!r}"
                        )
                if re.search(r"\bworktrees?\b", line, re.IGNORECASE) and not hygiene._WORKTREE_ALLOW.search(line):
                    problems.append(f"AGENTS.md:{lineno}: worktree advocacy")
        else:
            problems.extend(hygiene._hits(path))
    assert not problems, "leaks in project doc templates:\n" + "\n".join(problems)
