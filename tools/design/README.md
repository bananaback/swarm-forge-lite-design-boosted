# Design specs and the design surface

A spec is the structural engineering contract for one subsystem: how it is
built, how calls or data flow through it, and how to extend it without breaking
its boundaries. Behavioral intent is **not** here — it lives in the Gherkin
scenarios under `tests/features/*.feature` and in the dispatch message that hands
the work to a role.

## The spec

Every `<PROJECT>/<docs_root>/specs/NN-<subsystem>.md` has the same six
structural sections (`docs_root` and `specs` are configured in
`config/pack.local.json`, with `.swarmforge.json` defaults or legacy
`config/pack.json` fallback):

| Section | Holds |
|---|---|
| **Responsibility** | what the subsystem owns and refuses to own, in technical terms |
| **Structure** | packages, core vs shell, dependency direction, composition root, the seam |
| **Classes** | one row per class: what it does and who it works with (legend for class diagram) |
| **Flow** | the mechanism in order: what receives, stores, decides, emits |
| **Design rules** | constraints to preserve, and the sanctioned way to extend |
| **Rejected** | shapes refused, with the reason |

Plus an optional footer line: `Behavior: <feature>`.

Rule: a spec carries **no note sections** (`Intent`, `Out Of Scope`) and **no
test path, test name, acceptance criterion, or requirement ID**. If a class is
added, renamed, or moved, update its `## Classes` row and `## Flow` in the same
change.

## The model and the views

```sh
python3 <PACK>/tools/sf.py arch classes ls|show|deps|validate
python3 <PACK>/tools/sf.py arch runtime ls|show|validate
python3 <PACK>/tools/sf.py arch docs validate
python3 <PACK>/tools/sf.py arch metrics
python3 <PACK>/tools/sf.py arch audit
python3 <PACK>/tools/sf.py arch render [classes|runtime|all]
```

- `classes` scans ASTs live on every call; no stored class model drifts.
- `classes validate` enforces the Dependency Rule (`core` → `shell` fails)
  across **all edge kinds** (`dependency`, `composition`, `aggregation`,
  `extends`, `implements`). Declare shell classes with `classes annotate
  --layer shell` rather than weakening rules.
- `classes add node|edge` writes drafted items to `<PROJECT>/<design_root>/overlay.json`;
  `classes diff [--strict]` flags stale overlay entries once code catches up.
- `runtime validate` verifies `<PROJECT>/<design_root>/runtime.json` boxes
  every subsystem under `class_root` and every edge resolves.
- `docs validate` enforces all six sections, complete class coverage, no test
  or acceptance references, and real module paths.
- `metrics` and `audit` compute Uncle Bob package metrics (`Ca`, `Ce`, `I`,
  `Na`, `Nc`, `A`, `D`) and Tarjan SCC cycles across modules, packages, and
  classes.
- `<PROJECT>/<docs_root>/diagrams.html` and `ARCHITECTURE.html` are generated
  outputs. Never hand-edit them.
