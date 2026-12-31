"""Shared helpers for the harness contract tests.

A contract test may build a pack under `tmp_path`, or shell out to a tool with an
explicit config; none of them may require an installed project. `run_tool` always
starts from the pack root and drops `PACK_PROJECT` unless the test sets it, so a
developer's environment cannot leak into a test.
"""

from __future__ import annotations

import atexit
import importlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1]


def _has_pack_config() -> bool:
    if os.environ.get("SWARM_CONFIG", "").strip():
        return True
    return (
        (PACK / "config" / "pack.local.json").is_file()
        or (PACK / "config" / "pack.json").is_file()
    )


def import_arch():
    """Import `tools/design/arch.py`, using an ephemeral synthetic config on bare clones."""
    design_dir = str(PACK / "tools" / "design")
    if design_dir not in sys.path:
        sys.path.insert(0, design_dir)
    if "arch" in sys.modules:
        return sys.modules["arch"]
    if _has_pack_config():
        return importlib.import_module("arch")

    tmp_root = Path(tempfile.mkdtemp(prefix="sf-bare-arch-"))
    atexit.register(shutil.rmtree, tmp_root, ignore_errors=True)
    proj = tmp_root / "demo"
    (proj / "app" / "pkg").mkdir(parents=True)
    (proj / "app" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (proj / "docs" / "specs").mkdir(parents=True)
    (proj / "design").mkdir(parents=True)
    (proj / "design" / "runtime.json").write_text(
        json.dumps({"title": "demo", "canvas": [100, 100], "zones": [], "nodes": [], "edges": []}),
        encoding="utf-8",
    )
    (proj / "design" / "overlay.json").write_text(
        json.dumps({"nodes": [], "edges": [], "annotations": {}}),
        encoding="utf-8",
    )
    (proj / "design" / "policy.json").write_text(
        json.dumps({"title": "demo", "root": "app", "prefix": "", "order": [], "levels": [], "foreign": [], "edge_kinds": {}, "omit": [], "proposals": []}),
        encoding="utf-8",
    )
    cfg = tmp_root / "pack.json"
    cfg.write_text(
        json.dumps(
            {
                "default_project": "demo",
                "projects": {
                    "demo": {
                        "project_root": str(proj),
                        "source_roots": ["app"],
                        "class_root": "app",
                        "docs_root": "docs",
                        "design_root": "design",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    prev = os.environ.get("SWARM_CONFIG")
    os.environ["SWARM_CONFIG"] = str(cfg)
    try:
        return importlib.import_module("arch")
    finally:
        if prev is None:
            os.environ.pop("SWARM_CONFIG", None)
        else:
            os.environ["SWARM_CONFIG"] = prev


def _run(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    environment = dict(os.environ)
    environment.pop("PACK_PROJECT", None)
    environment.update(env or {})
    return subprocess.run(
        [sys.executable, *map(str, args)],
        cwd=PACK,
        capture_output=True,
        text=True,
        env=environment,
        check=False,
    )


@pytest.fixture(autouse=True)
def _isolate_worker_turn_env(monkeypatch):
    """Tests run both from a shell and from inside an atlas/worker DSH turn.

    A worker turn exports SWARM_IN_WORKER_TURN=1, which makes manager wakes
    defer to launchQueue instead of launching directly. Contract tests assume
    direct launches, and a worker turn also exports SWARM_BOARD_HOME pointing at
    the live room (whose runner_backend.json now defaults to native); drop those
    ambient backend selectors so fake-dsh contract tests stay hermetic.
    """
    for key in (
        "SWARM_IN_WORKER_TURN",
        "SWARM_BOARD_HOME",
        "SWARM_RUNNER_BACKEND",
        "SWARM_RUNNER",
    ):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(name="run_tool")
def run_tool_fixture():
    return _run
