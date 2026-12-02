# crapper (pure-Python stdlib shim)

CRAP scores for Python functions and methods:
`CRAP = CC^2 * (1 - coverage)^3 + CC`.

## Implementation

As of SwarmForge Lite v2, `python3 -m crapper` delegates directly to
[`tools/metrics/crap.py`](../../metrics/crap.py), which uses Python 3.11+
stdlib `ast` only — zero `tree-sitter` or `tree-sitter-language-pack`
dependencies are required.

## Run

When `<pack>/tools/refactorer` is on `PYTHONPATH`, the entry point is
`python3 -m crapper` (or `<pack>/tools` on `PYTHONPATH` for `python3 -m metrics.crap`):

```bash
PYTHONPATH=<pack>/tools/refactorer python3 -m crapper --root <root> \
  --source-root <source> --use-existing-coverage --threshold 10
```

`--root` is the project/artifacts root where `.metrics/crap.edn` is written and
where existing LCOV reports are read from (`lcov.info`, `target/coverage/**/lcov.info`,
`coverage/**/lcov.info`).

Additional v2 options: `--baseline <path>`, `--write-baseline <path>`,
`--strict-changed`, `--changed` (anchored at `--source-root`), `--no-coverage`,
and `--coverage-command <cmd>`.
