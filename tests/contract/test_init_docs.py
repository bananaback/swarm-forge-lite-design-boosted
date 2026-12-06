"""Contract tests for ``tools/init_docs.py`` and ``templates/project/``."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

PACK = Path(__file__).resolve().parents[2]


def _load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, PACK / rel_path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_init_docs_bootstraps_all_six_templates_and_is_idempotent(
    tmp_path, monkeypatch, capsys
):
    init_docs = _load_module("init_docs", "tools/init_docs.py")
    proj = tmp_path / "my-app"
    proj.mkdir(parents=True)
    pack = tmp_path / "pack"
    (pack / "config").mkdir(parents=True)
    (pack / "config" / "pack.local.json").write_text(
        json.dumps(
            {
                "default_project": "my-app",
                "projects": {
                    "my-app": {
                        "project_root": str(proj),
                        "source_roots": ["src"],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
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
