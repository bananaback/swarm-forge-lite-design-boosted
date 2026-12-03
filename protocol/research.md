# Research-First Playbook (Optional)

Use this card **before** specs, planning, or coding whenever task correctness or
optimality depends on knowledge outside the local codebase. Routine local work
skips this card completely.

## 1. Trigger Gate (When to Trigger vs. Skip)

- **Trigger Research-First when ANY applies:**
  - Unverified external APIs, CLI flags, schemas, protocols, or default behaviors.
  - Fast-moving dependencies or post-cutoff SDK/driver/runtime releases.
  - Opaque failures (crashes, races, ABI/linker errors, silent regressions) whose
    root cause is not obvious in local code.
  - Unfamiliar problem domains where you lack exact domain vocabulary, failure
    taxonomy, or constraint bounds.
  - Performance, resource, or hardware constraints requiring lever discovery,
    upgrades/migrations, licensing/compatibility checks, or architecture trade-offs.
  - Explicit operator request or task `research` field set (`research` in brief).
- **Skip cleanly when:** purely internal refactors, obvious local logic bugs,
  test hardening over known internals, pinned config edits, or standard-library code.

## 2. Classify the Epistemic Gap (Universal Problem Types)

Most non-trivial tasks combine **1–2** of these five epistemic gaps; pick posture
by gap type rather than rigid templates:

| Epistemic Gap | What Is Missing | Primary Posture |
|---|---|---|
| **1. Verification** | Exact API signature, flag, schema, default, wire format, RFC contract | **Targeted Depth:** pin local version -> fetch primary reference or read installed headers directly |
| **2. Diagnosis** | Root cause of crash, race, regression, version/ABI/env mismatch | **Hypothesis-Driven Depth:** form 2–3 falsifiable causes -> test against logs, issues, commits, changelogs |
| **3. Exploration** | Unfamiliar field, missing expert vocabulary, active solution landscape | **Iterative Breadth -> Pruning:** broad survey -> harvest expert terms -> prune to top 2–3 contenders |
| **4. Optimization & Trade-off** | Throughput/latency/memory levers or architectural design boundaries | **Model First -> Breadth -> Depth:** profile/bound the bottleneck first -> scan levers/patterns -> drill top 2–3 |
| **5. Boundary & Risk** | Upgrade diffs, breaking changes, EOL/deprecations, platform matrices, CVEs/licenses | **Structured Matrix / Diff Scan:** walk release hops -> check platform constraints and advisories |

## 3. Query Formulation & Vocabulary Bootstrapping (Pearl-Growing)

1. **Ground Locally First.** Pin exact installed `major.minor.patch` versions,
   OS/arch, compiler, and runtime before searching. Inspect installed headers,
   schemas, or `--help` first. For errors, strip dynamic noise (hex pointers,
   PIDs, timestamps, UUIDs, local paths) down to invariant error/symbol anchors.
2. **Craft Surgical Queries.** Ask one unknown per query. Quote exact symbols or
   errors (`"exact phrase"`), scope to authoritative docs/repos when noisy, and
   anchor with pinned `<major.minor>` or current release year/series. Never paste
   conversational paragraphs into search.
3. **Pearl-Growing (Keyword Snowballing).** On unfamiliar topics, treat Round 1 as
   vocabulary extraction: read the highest-signal authoritative result, harvest
   exact canonical terms (algorithm/paper names, RFC/spec numbers, profiler counters,
   upstream subsystem names, error codes, maintainer jargon), and launch Round 2
   with those expert terms.
4. **Citation Chaining (Backward & Forward).** Follow *backward* links from high-level
   docs to the underlying PR, commit, header, or spec; check *forward* whether a
   workaround, flag, or recommendation was superseded, deprecated, or fixed in a
   later patch.
5. **Adversarial / Disconfirming Check.** Before committing to any external API,
   pattern, or dependency, run at least one explicit failure-mode query:
   `"<pkg_or_api>" "<version>" bug OR regression OR pitfall OR limitation OR breaking OR deprecated`.

## 4. Breadth vs. Depth Controller & Stopping Rules

- **Never code from search snippets alone.** Always fetch and read the primary page
  (or inspect the local installed header/source) so version banners, thread-safety
  rules, preconditions, and lifecycle ordering are not truncated away.
- **Breadth (3–5 orthogonal angles):** use first when the solution space is open or
  error cause is ambiguous (official docs, release changelog, upstream issues/PRs,
  vendor tuning/architecture guides, dated benchmarks). Prune ruthlessly to top 2.
- **Depth (drill down):** trace `release notes -> exact-version reference -> header/PR -> minimal idiom -> failure modes`.
- **Reframe Trigger (Depth -> Breadth):** if **2 deep fetches** fail to explain
  observed behavior or contradict a local test, stop drilling and zoom out — question
  your layer assumption (OS/runtime/ABI/driver/protocol) and branch horizontally.
- **Information-Gain Stopping Rule:** stop as soon as (a) every critical unknown has
  Tier 1–2 evidence or a verified local probe AND (b) the latest round adds zero new
  constraints, pitfalls, or viable candidates (typical budget: **1–3 rounds, 3–8
  queries, 2–6 primary fetches**). Unresolved questions go to `Open Gaps` + a tiny
  local reproduction test — never guess silently.

## 5. Source Reliability Hierarchy, Triangulation & Conflicts

- **Tier 1 (Ground Truth):** locally installed headers/source/schemas/runtime output;
  official version-matched docs, API specifications, RFCs, release notes/changelogs,
  official security advisories.
- **Tier 2 (Field Evidence):** upstream issues/PRs/commits with maintainer verdicts,
  vendor engineering/tuning guides, dated reproducible benchmarks or primary papers.
- **Tier 3 (Leads Only — Never Sufficient Alone):** Q&A forums, undated tutorials,
  blog posts, secondary summaries. Harvest keywords from Tier 3 only, then verify
  claims against Tier 1–2 or a minimal local experiment.
- **Triangulation:** decisions affecting behavior, performance, or stability require
  1 Tier-1 source, or 2 independent Tier-2 sources, or a direct local reproduction.
- **Conflict Precedence:** Live local runtime/headers > installed version changelog/code >
  newer dated primary doc > older blog or prior memory. Record version and date.

## 6. Compact `RESEARCH.md` Evidence Contract

Write findings at `local/boards/<goal-id>/RESEARCH.md` (cleaned on `sf board clean`):

```markdown
# Research: <goal-id>

## Epistemic Gaps & Local Grounding
- gaps: <verification | diagnosis | exploration | optimization | boundary>
- pinned_env: <exact installed pkg/sdk/compiler/runtime/os versions>

## Harvested Vocabulary & Search Trace
- keywords: <expert terms, canonical symbols, error codes, spec/RFC IDs>
- dead_ends_ruled_out: <hypotheses or sources eliminated>

## Verified Contracts & Facts
- <signature, flag, invariant, or root cause> — [Source, version/date](<url-or-local-path>) (Tier 1|2)

## Disconfirming Checks & Known Pitfalls
- <breaking change, deprecation, concurrency/resource caveat, upstream bug> — [Source](<url>)

## Decision / Trade-off Matrix (if comparing options or levers)
- chosen: <option + objective criteria won>
- rejected: <alternatives + concrete reason they lose under constraints>

## Open Gaps & Local Verification Needed
- <unresolved items queued for a minimal local test, or "none">
```
