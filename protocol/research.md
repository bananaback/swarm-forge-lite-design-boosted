# Research (Optional)

Use before specs, planning, or coding whenever correctness or peak performance depends on truth outside the local repo. Routine local work skips it.

## Trigger Gate

Fire Research-First when any holds:

- Unverified external APIs, CLI flags, schemas, protocols, or default behaviors.
- Fast-moving dependencies or post-cutoff SDK, driver, or runtime releases.
- Opaque failures (crashes, races, ABI/linker errors, silent regressions) whose root cause is not obvious locally.
- An unfamiliar domain lacking vocabulary, failure taxonomy, or hardware bounds.
- Performance, resource, or hardware constraints needing lever discovery, upgrades/migrations, licensing/compatibility checks, or design trade-offs.
- Explicit operator request, or the planner asks for pre-wave research.

Skip for pure internal refactors, obvious local logic bugs, test hardening over known internals, pinned config edits, or standard-library code.

## Name the Epistemic Gap

| Gap | Missing | Posture |
|---|---|---|
| **1. Verification** | Exact signature, flag, schema, default, wire format, contract | Targeted depth: pin local version, fetch primary reference or read installed headers |
| **2. Diagnosis** | Root cause of crash, race, regression, version/ABI/env mismatch | Hypothesis-driven: 2-3 falsifiable causes against logs, issues, commits, changelogs |
| **3. Exploration** | Unfamiliar field, expert vocabulary, active solution landscape | Breadth then prune: broad survey -> harvest terms -> top 2-3 contenders |
| **4. Optimization** | Throughput/latency/memory levers or architecture boundaries | Model first: profile/bound bottleneck -> scan levers -> drill top 2-3 |
| **5. Boundary & Risk** | Upgrade diffs, breaking changes, deprecations, platform matrices, licenses/CVEs | Structured matrix or diff scan across release hops and advisories |

## Method

1. **Ground locally first.** Pin exact installed `major.minor.patch` versions, OS/arch, compiler, and runtime. Inspect installed headers, schemas, or `--help`
   first. Strip dynamic noise (hex pointers, PIDs, timestamps, paths) from crashes down to the invariant error or symbol anchor.
2. **Laser queries.** One unknown per query. Quote exact symbols/errors (`"exact phrase"`), scope to authoritative docs/repos when noisy, and pin
   `<major.minor>` or the current release year. Never paste rambling paragraphs.
3. **Harvest vocabulary.** On an unfamiliar field, treat round 1 as vocabulary collection: read the sharpest authoritative hit, capture canonical terms
   (algorithm/paper names, RFC/spec IDs, profiler counters, upstream subsystem names, error codes, maintainer jargon), then arm round 2 with those terms.
4. **Citation chaining.** Follow backward links from high-level docs to the real PR, commit, header, or spec; check forward for superseded, deprecated, or later
   fixes.
5. **Disconfirming check.** Before trusting any external API, pattern, or library, run a trap query:
   `"<pkg_or_api>" "<version>" bug OR regression OR pitfall OR limitation OR breaking OR deprecated`.

## Breadth, Depth, Stopping

- Never code from search snippets alone. Open the primary page or local installed header/source so version banners, thread-safety rules, preconditions, and
  lifecycle ordering are not cut off.
- **Breadth:** 3-5 orthogonal angles (official docs, changelog, upstream issues/PRs, vendor guides, dated benchmarks), then prune to the top 2.
- **Depth:** release notes -> exact-version reference -> header/PR -> minimal idiom -> failure mode.
- **Reframe:** if two deep fetches fail to explain the behavior or clash with a local test, question the layer assumption and branch horizontally.
- **Stop** when every critical unknown has Tier 1-2 proof or a verified local probe, and the latest round adds no new constraints or contenders (typical:
  1-3 rounds, 3-8 queries, 2-6 primary fetches). Unresolved items go into `Open Gaps` with a minimal repro; never guess silently.

## Source Hierarchy & Conflicts

- **Tier 1:** locally installed headers, source, schemas, runtime output; official version-matched docs, API specs, RFCs, release notes, advisories.
- **Tier 2:** upstream issues/PRs/commits with maintainer verdicts, vendor engineering guides, dated reproducible benchmarks, primary papers.
- **Tier 3:** Q&A forums, undated tutorials, blogs, secondary summaries. Use for keywords only, then verify against Tier 1-2 or a local probe.
- Anything affecting behavior, speed, or stability needs one Tier-1 source, two independent Tier-2 sources, or a direct local repro. Precedence: live local
  runtime/headers > installed version changelog/code > newer dated primary doc > older blog or memory. Record version and date.

## Evidence Contract

Save verified truth to `$SWARM_REPORTS_DIR/research.md` in the research task's
workbench (`sf wb create <wb-id> --project <p>`) or the building task's workbench.
It is ephemeral; durable knowledge belongs in the project spec or design doc (or `sidecar_root` in Sidecar Vault Mode).

```markdown
# Research: <task>
- gaps: <verification | diagnosis | exploration | optimization | boundary>
- pinned_env: <installed pkg/sdk/compiler/runtime/os versions>
- keywords: <expert terms, canonical symbols, error codes, spec/RFC IDs>
- dead_ends: <hypotheses or sources ruled out>
- verified: <fact> - source + version/date + link (Tier 1|2)
- disconfirming: <breaking change, deprecation, caveat, upstream bug> - source + link
- decision: chosen <option>; rejected <alternatives + why>
- open_gaps: <unresolved item with minimal repro, or "none">
```

## Done When

Every critical contract or fact has Tier 1-2 proof or a verified local probe with version, date, and link; the disconfirming check is recorded; open gaps are
explicit; and the evidence file is written and folded into the plan or dispatch.
