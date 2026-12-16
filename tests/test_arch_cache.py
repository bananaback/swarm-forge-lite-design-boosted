"""Tests for the content-addressed per-file architecture AST cache."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
if str(PACK) not in sys.path:
    sys.path.insert(0, str(PACK))

from tools.arch.cache import (
    CACHE_SCHEMA_VERSION,
    cache_key,
    default_cache_dir,
    file_sha256,
    read_entry,
    write_entry,
)
from tools.arch.scan import scan_sources

import tools.arch.scan as scan_module


def write_tree(base: Path, files: dict[str, str]) -> Path:
    for rel, content in files.items():
        target = base / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return base


SAMPLE_TREE = {
    "__init__.py": "",
    "core/__init__.py": (
        "from .models import Item\n"
        "from .ports import Store\n"
        "__all__ = ['Item', 'Store']\n"
    ),
    "core/models.py": (
        "from dataclasses import dataclass\n\n"
        "@dataclass\n"
        "class Item:\n"
        "    name: str\n"
    ),
    "core/ports.py": (
        "from typing import Protocol\n\n"
        "class Store(Protocol):\n"
        "    def get(self, key: str) -> str: ...\n"
    ),
    "core/service.py": (
        "from app.core.models import Item\n"
        "from app.core.ports import Store\n\n"
        "class Service:\n"
        "    def __init__(self, store: Store) -> None:\n"
        "        self.store = store\n"
        "        self.item = Item()\n\n"
        "    def fetch(self, key: str) -> Item:\n"
        "        return self.item\n"
    ),
    "adapters/sql.py": (
        "from app.core.ports import Store\n\n"
        "class SqlStore:\n"
        "    def get(self, key: str) -> str:\n"
        "        return key\n"
    ),
    "shell/lazy.py": (
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    from app.core.models import Item\n\n"
        "def load():\n"
        "    from app.adapters.sql import SqlStore\n"
        "    return SqlStore()\n"
    ),
}


# --------------------------------------------------------------------------- #
# Cache primitives
# --------------------------------------------------------------------------- #


def test_cache_key_and_schema_version():
    assert CACHE_SCHEMA_VERSION == 1
    digest = "a" * 64
    assert cache_key(digest) == f"v1-{digest}"
    assert cache_key(digest, schema_version=3) == f"v3-{digest}"


def test_file_sha256_matches_hashlib(tmp_path: Path):
    path = tmp_path / "sample.py"
    payload = b"class A:\n    pass\n"
    path.write_bytes(payload)
    assert file_sha256(path) == hashlib.sha256(payload).hexdigest()

    other = tmp_path / "other.py"
    other.write_bytes(b"class B:\n    pass\n")
    assert file_sha256(other) != file_sha256(path)


def test_default_cache_dir_prefers_env_and_falls_back_to_pack(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("SWARM_ARCH_CACHE_DIR", str(tmp_path / "env-cache"))
    assert default_cache_dir(tmp_path / "pack") == tmp_path / "env-cache"

    monkeypatch.setenv("SWARM_ARCH_CACHE_DIR", "   ")
    assert (
        default_cache_dir(tmp_path / "pack")
        == tmp_path / "pack" / "tmp" / ".cache" / "arch"
    )

    monkeypatch.delenv("SWARM_ARCH_CACHE_DIR", raising=False)
    assert (
        default_cache_dir()
        == Path(__file__).resolve().parents[1] / "tmp" / ".cache" / "arch"
    )


def test_read_entry_returns_none_for_missing_corrupt_and_wrong_schema(
    tmp_path: Path,
):
    cache_dir = tmp_path / "cache"
    digest = "b" * 64
    assert read_entry(cache_dir, digest) is None

    cache_dir.mkdir()
    target = cache_dir / f"{cache_key(digest)}.json"
    target.write_text("{not valid json", encoding="utf-8")
    assert read_entry(cache_dir, digest) is None

    target.write_text(
        json.dumps({"schema_version": 999, "sha256": digest, "data": {"x": 1}}),
        encoding="utf-8",
    )
    assert read_entry(cache_dir, digest) is None

    target.write_text(json.dumps(["not", "a", "dict"]), encoding="utf-8")
    assert read_entry(cache_dir, digest) is None

    # An unreadable path (directory where a file is expected) also degrades.
    target.unlink()
    target.mkdir()
    assert read_entry(cache_dir, digest) is None


def test_write_entry_roundtrips_envelope_and_creates_directory(tmp_path: Path):
    cache_dir = tmp_path / "nested" / "cache"
    digest = "c" * 64
    payload = {"classes": [], "value": [1, 2, 3], "flag": True}

    write_entry(cache_dir, digest, payload)

    target = cache_dir / f"{cache_key(digest)}.json"
    assert target.is_file()
    envelope = json.loads(target.read_text(encoding="utf-8"))
    assert envelope["schema_version"] == CACHE_SCHEMA_VERSION
    assert envelope["sha256"] == digest
    assert envelope["data"] == payload
    assert read_entry(cache_dir, digest) == payload
    # No temporary files are left behind on success.
    assert list(cache_dir.glob(".*.tmp")) == []


def test_write_entry_is_atomic_and_cleans_temp_on_failure(
    tmp_path: Path, monkeypatch
):
    cache_dir = tmp_path / "cache"
    digest = "d" * 64
    payload = {"ok": True}
    calls: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def spy_replace(src, dst):
        calls.append((Path(src), Path(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)
    write_entry(cache_dir, digest, payload)

    assert len(calls) == 1
    src, dst = calls[0]
    assert src.parent == cache_dir
    assert src.name.startswith(f".{cache_key(digest)}.") and src.name.endswith(".tmp")
    assert dst == cache_dir / f"{cache_key(digest)}.json"
    assert not src.exists()

    # Replacement failure must be swallowed and leave no temp file behind.
    def boom_replace(src, dst):
        raise OSError("simulated transient failure")

    monkeypatch.setattr(os, "replace", boom_replace)
    write_entry(cache_dir, "e" * 64, {"broken": True})
    assert list(cache_dir.glob(".*.tmp")) == []
    assert read_entry(cache_dir, "e" * 64) is None


# --------------------------------------------------------------------------- #
# Scanner cold vs warm cache
# --------------------------------------------------------------------------- #


def test_scan_sources_cold_and_warm_are_identical_and_warm_skips_ast_parse(
    tmp_path: Path, monkeypatch
):
    root = write_tree(tmp_path / "app", SAMPLE_TREE)
    cache_dir = tmp_path / "cache"

    cold = scan_sources(root, use_cache=False)
    assert not cache_dir.exists()

    first = scan_sources(root, use_cache=True, cache_dir=cache_dir)
    assert first == cold
    cache_files = sorted(cache_dir.glob("v1-*.json"))
    assert len(cache_files) == len(SAMPLE_TREE)

    def fail_parse(*args, **kwargs):
        raise AssertionError("ast.parse must not be called on a warm cache")

    monkeypatch.setattr(scan_module.ast, "parse", fail_parse)
    warm = scan_sources(root, use_cache=True, cache_dir=cache_dir)

    assert warm == cold
    assert warm.modules == cold.modules
    assert warm.classes == cold.classes
    assert warm.module_edges == cold.module_edges
    assert warm.class_edges == cold.class_edges
    assert warm.reexports == cold.reexports

    # Structural checks so the test can never pass on two empty scans.
    assert {"app.core.models", "app.core.service", "app.adapters.sql"} <= set(
        warm.modules
    )
    assert "app.core.service.Service" in warm.classes
    edge_kinds = {(e.src, e.dst, e.kind) for e in warm.class_edges}
    assert ("app.core.service.Service", "app.core.ports.Store", "aggregation") in edge_kinds
    assert ("app.core.service.Service", "app.core.models.Item", "composition") in edge_kinds
    implements = {(e.src, e.dst) for e in warm.class_edges if e.kind == "implements"}
    assert ("app.adapters.sql.SqlStore", "app.core.ports.Store") in implements
    mod_edges = {(e.src, e.dst): e for e in warm.module_edges if not e.foreign}
    assert mod_edges[("app.shell.lazy", "app.core.models")].type_only is True
    assert mod_edges[("app.shell.lazy", "app.adapters.sql")].lazy is True


def test_scan_sources_cache_env_switch(tmp_path: Path, monkeypatch):
    root = write_tree(tmp_path / "app", SAMPLE_TREE)
    cache_dir = tmp_path / "env-cache"
    monkeypatch.setenv("SWARM_ARCH_CACHE_DIR", str(cache_dir))
    monkeypatch.setenv("SWARM_ARCH_CACHE", "0")

    scan_sources(root)
    assert not cache_dir.exists()

    monkeypatch.setenv("SWARM_ARCH_CACHE", "1")
    scan_sources(root)
    assert len(list(cache_dir.glob("v1-*.json"))) == len(SAMPLE_TREE)


# --------------------------------------------------------------------------- #
# Cross-worktree cache sharing
# --------------------------------------------------------------------------- #


def _strip_paths(result):
    modules = {
        name: (
            info.name,
            info.rel_path,
            info.package,
            info.is_init,
            info.functions,
            info.ops,
            info.classes,
            info.foreign,
            info.foreign_refs,
        )
        for name, info in result.modules.items()
    }
    return (
        modules,
        result.classes,
        result.module_edges,
        result.class_edges,
        result.reexports,
    )


def test_cross_worktree_cache_sharing_rebinds_paths_without_ast_parse(
    tmp_path: Path, monkeypatch
):
    cache_dir = tmp_path / "shared-cache"
    wt1 = write_tree(tmp_path / "wt1" / "app", SAMPLE_TREE)
    wt2 = write_tree(tmp_path / "wt2" / "app", SAMPLE_TREE)

    wt1_result = scan_sources(wt1, use_cache=True, cache_dir=cache_dir)
    assert all(
        str(info.path).startswith(str(wt1.resolve()))
        for info in wt1_result.modules.values()
    )
    cache_files_before = {p.name for p in cache_dir.glob("v1-*.json")}
    assert len(cache_files_before) == len(SAMPLE_TREE)

    def fail_parse(*args, **kwargs):
        raise AssertionError("wt2 must be fully served from the shared cache")

    monkeypatch.setattr(scan_module.ast, "parse", fail_parse)
    wt2_result = scan_sources(wt2, use_cache=True, cache_dir=cache_dir)

    assert {p.name for p in cache_dir.glob("v1-*.json")} == cache_files_before
    assert _strip_paths(wt2_result) == _strip_paths(wt1_result)

    wt2_root = wt2.resolve()
    wt1_root = wt1.resolve()
    assert wt2_result.modules
    for info in wt2_result.modules.values():
        assert info.path.is_relative_to(wt2_root)
        assert not info.path.is_relative_to(wt1_root)
        assert str(wt1_root) not in str(info.path)


# --------------------------------------------------------------------------- #
# Editing one file invalidates only that file's digest
# --------------------------------------------------------------------------- #


def test_editing_one_file_only_invalidates_that_file_entry(
    tmp_path: Path, monkeypatch
):
    root = write_tree(tmp_path / "app", SAMPLE_TREE)
    cache_dir = tmp_path / "cache"

    before = scan_sources(root, use_cache=True, cache_dir=cache_dir)
    old_keys = {p.name for p in cache_dir.glob("v1-*.json")}
    assert len(old_keys) == len(SAMPLE_TREE)

    edited = root / "adapters" / "sql.py"
    old_digest = file_sha256(edited)
    edited.write_text(
        "from app.core.ports import Store\n\n"
        "class SqlStore:\n"
        "    def get(self, key: str) -> str:\n"
        "        return key\n\n"
        "class OtherStore:\n"
        "    def get(self, key: str) -> str:\n"
        "        return key\n",
        encoding="utf-8",
    )
    new_digest = file_sha256(edited)
    assert new_digest != old_digest

    real_parse = ast.parse
    parsed_files: list[str] = []

    def spy_parse(source, filename=None, *args, **kwargs):
        parsed_files.append(str(filename))
        return real_parse(source, filename=filename, *args, **kwargs)

    monkeypatch.setattr(scan_module.ast, "parse", spy_parse)
    after = scan_sources(root, use_cache=True, cache_dir=cache_dir)

    # Only the edited file was re-parsed from source.
    assert parsed_files == [str(edited.resolve())]

    new_keys = {p.name for p in cache_dir.glob("v1-*.json")}
    old_edited_key = f"{cache_key(old_digest)}.json"
    new_edited_key = f"{cache_key(new_digest)}.json"
    assert old_edited_key in old_keys
    assert new_edited_key in new_keys
    assert new_keys - old_keys == {new_edited_key}
    # Every other file keeps exactly the same cache entry.
    assert old_keys - {old_edited_key} <= new_keys

    assert "app.adapters.sql.OtherStore" in after.classes
    assert "app.adapters.sql.OtherStore" not in before.classes
    assert after != before
