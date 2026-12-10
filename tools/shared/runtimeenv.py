"""Build the one tree-identity environment a gate and its worker inherit.

``tools/workbench.py`` and ``tools/gate.py`` each assembled this environment by
hand, and the two copies drifted: the workbench exported ``SWARM_WORKTREE`` and
``SWARM_WORKDIR`` while the gate exported neither.  A gate subprocess therefore
never learned which tree it ran in, and a project's test harness could import
the main checkout while the gate's paths were re-anchored into a worktree —
the "split-brain" defect.  One builder, called by both, is what keeps the two
halves agreeing: either there is a worktree and it *is* the tree, or there is
no worktree and the configured checkout is.

Only stdlib, and no config loading: the caller passes the project entry it has
already resolved, so this module can never select a project on its own.
"""

from __future__ import annotations

from pathlib import Path

#: The variables this module owns. Everything else a caller exports is its own
#: extra (buckets, caches, ``PYTEST_ADDOPTS``, ``PATH``, …) and is layered on
#: top, never derived here.
OWNED_KEYS = ("PACK_PROJECT", "SWARM_WORKTREE", "SWARM_WORKDIR")


def resolve_project_root(pack: Path, entry: dict) -> Path:
    """Resolve ``entry['project_root']`` the way every tool has always done.

    A relative value is relative to the pack — that is what the config means by
    it — an absolute value stands as it is, and an entry that names no root
    falls back to the pack itself.
    """
    raw = entry.get("project_root")
    return (pack / str(raw)).resolve() if raw else Path(pack).resolve()


def runtime_env(
    pack: Path, project: str, entry: dict, *, worktree: Path | None = None
) -> dict[str, str]:
    """The tree-identity variables a gate and its worker must agree on.

    With a *worktree*, ``SWARM_WORKTREE`` and ``SWARM_WORKDIR`` both name it:
    the worktree is the tree to edit and run in, and a project harness that
    reads either variable edits the checkout the agent actually sees.  Without
    one, ``SWARM_WORKDIR`` names the resolved ``project_root`` and
    ``SWARM_WORKTREE`` is absent, so a reader can tell "no worktree" from "a
    worktree at the same path".  ``PACK_PROJECT`` is exported whenever a name
    is known, because the selector is how a nested tool finds the same entry.

    Keys are inserted in this order (``PACK_PROJECT``, ``SWARM_WORKTREE``,
    ``SWARM_WORKDIR``) so a caller that layers its own extras on top emits the
    same ``env.sh``/``--json`` line order it always did.
    """
    env: dict[str, str] = {}
    if project:
        env["PACK_PROJECT"] = project
    if worktree is not None:
        env["SWARM_WORKTREE"] = str(worktree)
        env["SWARM_WORKDIR"] = str(worktree)
    else:
        env["SWARM_WORKDIR"] = str(resolve_project_root(pack, entry))
    return env
