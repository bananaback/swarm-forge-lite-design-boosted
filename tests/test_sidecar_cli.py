"""Tests for the `sf vault` CLI wiring and sidecar vault surface."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]


def _load_sf():
    spec = importlib.util.spec_from_file_location("sf", PACK / "tools" / "sf.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_sf_vault_registered_and_listed_in_help(capsys):
    sf = _load_sf()

    assert "vault" in sf.DELEGATED
    target, summary = sf.DELEGATED["vault"]
    assert target == PACK / "tools" / "vault.py"
    assert summary == "Manage self-contained sidecar vaults and zero-leak repo audits"

    assert sf.main(["--help"]) == 0
    out = capsys.readouterr().out
    assert any(
        line.strip().startswith("vault ") for line in out.splitlines()
    ), out


def test_sf_vault_help_delegates_to_vault_script(tmp_path, monkeypatch, capsys):
    sf = _load_sf()
    pack = tmp_path / "pack"
    vault_script = pack / "tools" / "vault.py"
    vault_script.parent.mkdir(parents=True)
    vault_script.write_text("# stub\n", encoding="utf-8")

    seen: list[tuple[list[str], dict[str, str]]] = []

    def fake_call(cmd, env=None):
        seen.append((list(cmd), dict(env or {})))
        return 0

    monkeypatch.setattr(sf, "PACK", pack)
    monkeypatch.setattr(
        sf,
        "DELEGATED",
        {
            "vault": (
                vault_script,
                "Manage self-contained sidecar vaults and zero-leak repo audits",
            )
        },
    )
    monkeypatch.setattr(subprocess, "call", fake_call)
    monkeypatch.delenv("PACK_PROJECT", raising=False)

    assert sf.main(["vault", "--help"]) == 0
    assert len(seen) == 1
    assert seen[0][0][0].endswith("python3") or "python" in Path(seen[0][0][0]).name
    assert Path(seen[0][0][1]) == vault_script
    assert seen[0][0][2:] == ["--help"]
    assert capsys.readouterr().out == ""

    assert sf.main(["vault", "status", "--json"]) == 0
    assert seen[-1][0][2:] == ["status", "--json"]

    assert sf.main(["vault", "init", "demo", "--git"]) == 0
    assert seen[-1][0][2:] == ["init", "demo", "--git"]
