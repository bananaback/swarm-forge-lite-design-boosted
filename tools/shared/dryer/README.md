# dryer (pure-Python stdlib shim)

Structural duplicate finder for Python functions and methods using normalized
stdlib `ast` fingerprints and Jaccard similarity.

## Implementation

As of SwarmForge Lite v2, `python3 -m dryer` delegates directly to
[`tools/metrics/dry.py`](../../metrics/dry.py), which uses Python 3.11+
stdlib `ast` only — zero `tree-sitter` or `tree-sitter-language-pack`
dependencies are required.

## Run

When `<pack>/tools/shared` is on `PYTHONPATH`, the entry point is
`python3 -m dryer` (or `<pack>/tools` on `PYTHONPATH` for `python3 -m metrics.dry`):

```bash
PYTHONPATH=<pack>/tools/shared python3 -m dryer --root <root> \
  --source-root <source> --threshold 0.82 --min-lines 4 --min-nodes 20
```

`--root` is the project/artifacts root where `.metrics/dry.edn` is written.
Exits 0 when no unbaselined pair meets `--threshold`, 2 when at least one pair
meets `--threshold` (or unknown `--format`), and 1 on usage errors.

Additional v2 options: `--baseline <path>`, `--write-baseline <path>`, and
`--changed` (compares git-changed files under `--source-root` against all
scanned functions).
