# Agent Models API — configure providers, models, defaults, and worker switches

A small, self-describing API + CLI for **agents** (and the UI) to configure the
swarm's providers and models. Same overlay, same validator, same errors, no
docs forest, no secret echo.

- **HTTP:** `http://127.0.0.1:4177` (watch service; Host/Origin/Content-Type guards apply)
- **CLI:** `python3 tools/sf.py swarm models <action>` (offline, board lock, same validator)
- **Source of truth:** `GET /api/models/schema` or `python3 tools/sf.py swarm models schema --json`
- **Secrets:** store only `apiKeyEnv` **names** (e.g. `OPENCODE_API_KEY`), never keys/headers/tokens.
- **Safety:** `validate` / `--dry-run` never create or modify `provider_models.json`; real writes are atomic `0600`; a malformed overlay on disk is reported as `overlay.valid:false` (never silently ignored).

---

## Flow 1 — Discover the schema and current catalog

Start here; do not guess field names or caps.

```bash
# Machine schema: limits, allowed fields, actions, examples, warnings, error codes
python3 tools/sf.py swarm models schema --json

# Short human guide
python3 tools/sf.py swarm models guide

# Current merged catalog + overlay revision (backward-compatible list)
python3 tools/sf.py swarm models list --json
python3 tools/sf.py swarm models list --all --json   # include profile base models
```

HTTP equivalents:

```bash
curl -s http://127.0.0.1:4177/api/models/schema
curl -s http://127.0.0.1:4177/api/models
```

Read `GET /api/models` before writing:
- `revision` — full 64-char sha256 of the overlay bytes (absent/reset overlay =
  sha256 of empty bytes, `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`);
  identical from HTTP and CLI. Pass the exact token back as `If-Match` /
  `X-Overlay-Revision` on writes to avoid clobbering concurrent changes.
- `overlay.valid` — `false` means `provider_models.json` on disk is malformed/invalid;
  `overlay.errors[]` explains why. Profile defaults still work, but fix the overlay before writing.
- `providers[]` — merged catalog; `workers[]` — current worker names/models/backends.

Every example under `schema.actions.*.example` and `schema.examples.valid[]` is valid input
to `validate` / `POST /api/models/validate`; `schema.examples.invalid[]` shows rejected
payloads with expected error codes. The schema also carries `commonErrors`, `warningsLegend`,
`cli`, `http`, and `errorContract`.

---

## Flow 2 — Validate before writing (dry run, never mutates)

Validate an overlay document or a single action. This runs the **same validator**
as a real write and returns normalized output, warnings, and field-level errors.

```bash
# Validate a full overlay file (or - for stdin)
python3 tools/sf.py swarm models validate --file cfg.json --json
python3 tools/sf.py swarm models validate --file - --json < cfg.json
```

`cfg.json`:

```json
{
  "providers": {
    "acme": {
      "displayName": "Acme",
      "api": "openai-completions",
      "baseURL": "https://api.acme.example/v1",
      "apiKeyEnv": "ACME_API_KEY",
      "reasoning": "low",
      "models": [
        {
          "id": "acme-flash",
          "name": "Acme Flash",
          "contextWindow": 128000,
          "maxTokens": 8192,
          "efforts": ["low", "high"]
        }
      ]
    }
  },
  "defaultModel": { "provider": "acme", "model": "acme-flash", "reasoningEffort": "low" }
}
```

HTTP:

```bash
curl -s -X POST http://127.0.0.1:4177/api/models/validate \
  -H 'Content-Type: application/json' \
  --data @cfg.json
```

- **200** `{ok:true, valid:true, normalized:{version:1,providers,defaultModel:<obj|null>}, providerCount, modelCount, defaultModel, warnings:[], fieldErrors:[], diff?}` (CLI `--json` returns the same normalized counts/defaultModel/revision/warnings with `action:"validate"`, `dryRun`, and no file writes)
- **400** `{ok:false, error, hint, docs:"python3 tools/sf.py swarm models schema", fieldErrors:[...], warnings:[...], nextSteps:[...]}`
- CLI exit code: `0` valid, `2` validation error, `1` runtime error.
- Accepts `{providers, defaultModel?, version?}` or `{action:"validate", providers, defaultModel?}`; unknown extra keys are rejected. `GET /api/models/validate` → `405`.
- `validate` / `--dry-run` never creates, modifies, deletes, or touches the overlay file (even when an existing overlay is malformed).

---

## Flow 3 — Apply, update, delete, or reset the overlay

```bash
# Full replace (include every overlay provider you want to keep)
python3 tools/sf.py swarm models apply --file cfg.json --json

# Safe read-modify-write of ONE provider, preserving all other providers + defaultModel
# (provider.json is the provider object itself, not a full overlay document)
python3 tools/sf.py swarm models set-provider acme --file acme.json --json

# Remove one overlay provider (profile base, if any, shows through again)
python3 tools/sf.py swarm models delete-provider acme --json

# Delete the overlay file entirely
python3 tools/sf.py swarm models reset --json

# Preview any write without touching disk (returns the same JSON with dryRun:true)
python3 tools/sf.py swarm models set-provider acme --file acme.json --dry-run --json
```

`apply` and `validate` take a full overlay document `{version?, providers, defaultModel?}`;
`set-provider` takes the single provider object (as shown in `models schema` / `models guide`).
`--file -` reads stdin (capped at 128 KiB); unknown extra keys are rejected.

HTTP actions on `POST /api/models/config` (same guards: Host/Origin, `Content-Type: application/json`, max 128 KiB):

| action | body | semantics |
|---|---|---|
| `save` | `{action:"save", providers:{...}, defaultModel?:{...}}` | atomic full replace of overlay providers + defaultModel; omitted providers are removed |
| `upsert_provider` | `{action:"upsert_provider", provider:"acme", config:{...}}` | read-modify-write: replaces only `providers.acme`, preserves other providers + `defaultModel` |
| `delete_provider` | `{action:"delete_provider", provider:"acme"}` | removes one overlay provider (and clears defaultModel if it pointed there) |
| `reset` | `{action:"reset"}` | deletes the overlay file without creating a new one |

Concurrency: send the `revision` from `GET /api/models` as `If-Match` (or
`X-Overlay-Revision`). On mismatch the server writes nothing and returns:

```json
{
  "ok": false,
  "error": "overlay changed",
  "code": "revision_conflict",
  "revision": "9f2c...",
  "hint": "Re-fetch GET /api/models and retry",
  "docs": "python3 tools/sf.py swarm models schema",
  "fieldErrors": []
}
```

HTTP `409` for a revision conflict; CLI `--if-match` conflict exits `3`. The revision
is compared inside the same lock as the write (no TOCTOU). Both header names are
supported; if both are present and differ → `400`; missing header is accepted
(last write wins). The token is the full 64-char sha256 of the overlay bytes, identical
across HTTP and CLI (absent/reset = empty-bytes hash above); pass it back unchanged.
Successful writes return `{ok:true, action, providerCount, modelCount, catalog, warnings, revision}`;
`revision` changes after every successful write/reset.

**Malformed/invalid overlay on disk:** `upsert_provider` / CLI `set-provider` and
`delete_provider` / CLI `delete-provider` refuse with `400` / exit `2`:

```json
{
  "ok": false,
  "error": "overlay_invalid: existing overlay is invalid",
  "code": "overlay_invalid",
  "hint": "Existing overlay is invalid; repair with full save/apply or reset first",
  "overlay": {"valid": false, "errors": [{"path": "...", "message": "..."}]},
  "fieldErrors": [{"path": "overlay", "code": "overlay_invalid", "message": "...", "hint": "..."}]
}
```

Repair paths are full `save`/`apply` or `reset`. Never hand-edit `provider_models.json`.

Warnings are non-blocking and never include secret values:
- `api_key_env_unset` — the named env var is not set in the **current process env** for CLI
  or the **watcher process env** for HTTP (names/booleans only, never values).
- `overwriting_profile_provider` — overlay overrides a profile provider (lists changed field names).
- `unused_overlay_provider` / `unused_overlay_model` — configured but not assigned yet.
- `worker_busy_next_turn` — switch targets a currently-working worker; takes effect next turn.
- `providers_replaced` / `default_model_dropped` — `save` full-replace removed/overwrote
  existing overlay providers or changed/cleared `defaultModel`; hint: use `upsert_provider` /
  `set-provider` to modify one provider without removing others.
- `defaultmodel_effort_not_allowed` — overlay `defaultModel.reasoningEffort` is not in that
  model's `efforts` (ignored/surfaced rather than silently misconfigured).

`api` must be `openai-completions` — the only supported wire protocol, exposed as
`schema.apiValues` (`["openai-completions"]`). If `api` is omitted it defaults/normalizes
to `openai-completions`. Any other value is a `400 api_unsupported` validation error
(`allowed:["openai-completions"]`, with closest `suggestion`). Point `baseURL` at any
OpenAI-compatible endpoint (for example
`https://api.fireworks.ai/inference/v1` or
`https://bananaback.cloud.run/b/marin/v1`).

---

## Flow 4 — Switch workers to a configured model (no wake)

```bash
# One worker, comma-separated workers, or all (non-killed) workers
python3 tools/sf.py swarm models switch --selector acme-worker --model acme/acme-flash:high --json
python3 tools/sf.py swarm models switch --selector worker1,worker2 --model acme/acme-flash --json
python3 tools/sf.py swarm models switch --selector all --model opencode-go/deepseek-v4.1-flash:low --json
```

HTTP:

```bash
curl -s -X POST http://127.0.0.1:4177/api/models/switch \
  -H 'Content-Type: application/json' \
  --data '{"selector":"acme-worker","model":"acme/acme-flash:high"}'
```

- Model spec: `provider/model[:effort]`; effort must be one of the model's `efforts`
  (omit effort to use provider/model default).
- Selector: exact worker name, comma-separated names, or `all` (non-killed workers).
- **No wake/spawn/resume**: writes model patches atomically, all-or-nothing; effective
  on the worker's next turn. A currently-working worker is non-blocking with a
  `worker_busy_next_turn` warning.
- Success: `{ok:true, switched:[{name,model}], resumed:[], warnings?}`.
- Unknown worker/model/effort returns a `fieldErrors` entry with `allowed` values and,
  where possible, a `suggestion` (e.g. `Did you mean 'opencode-go/deepseek-v4.1-flash'?`).

---

## Error contract and examples

Top-level error shape (HTTP 4xx/5xx and CLI `--json` stderr):

```json
{
  "ok": false,
  "error": "<first field message or summary>",
  "hint": "how to fix it",
  "docs": "python3 tools/sf.py swarm models schema",
  "fieldErrors": [
    {
      "path": "providers.acme.baseURL",
      "code": "url_scheme",
      "message": "must use https:// ...",
      "hint": "Use a clean https:// URL ...",
      "expected": "https://<host>/<path> (or http://localhost|127.0.0.1)",
      "allowed": ["https://...", "http://localhost", "http://127.0.0.1"],
      "example": "https://api.example.com/v1",
      "suggestion": "..."
    }
  ],
  "nextSteps": ["Fix the fieldErrors and retry", "GET /api/models/schema"],
  "warnings": []
}
```

Stable codes: `secret_field_forbidden`, `invalid_api_key_env`, `url_scheme`,
`url_credentials_or_query`, `unknown_field`, `invalid_id`, `duplicate_model_id`,
`cap_exceeded`, `unknown_provider`, `unknown_model`, `api_unsupported`, `bad_effort`,
`bad_action`, `bad_content_type`, `payload_too_large`, `invalid_type`,
`unknown_worker`, `worker_killed`, `overlay_invalid`, `revision_conflict`.
Non-field errors include a `fieldErrors` entry with `path:""` and a stable `code`.

Common examples:

```json
// 1) Never send a literal key/header field
{"action":"upsert_provider","provider":"acme","config":{"apiKey":"sk-live-...","baseURL":"https://api.acme.example/v1","models":[{"id":"m"}]}}
// -> 400 code=secret_field_forbidden
// hint: "Use apiKeyEnv with the NAME of an environment variable (e.g. OPENCODE_API_KEY); never store the key itself."
```

```json
// 2) apiKeyEnv must be an env var NAME
{"providers":{"acme":{"baseURL":"https://api.acme.example/v1","apiKeyEnv":"sk-abc","models":[{"id":"m"}]}}}
// -> 400 code=invalid_api_key_env, example="OPENCODE_API_KEY"
```

```json
// 3) URL must be clean https (localhost/127.0.0.1 allowed over http)
{"providers":{"acme":{"baseURL":"http://api.acme.example/v1?key=abc","apiKeyEnv":"ACME_API_KEY","models":[{"id":"m"}]}}}
// -> 400 code=url_scheme or url_credentials_or_query
// suggestion: "Use https:// (or http://localhost / http://127.0.0.1 for local mocks)."
```

```json
// 4) Unknown field
{"providers":{"acme":{"baseURL":"https://api.acme.example/v1","apiKeyEnv":"ACME_API_KEY","headers":{"X-Key":"..."},"models":[{"id":"m"}]}}}
// -> 400 code=secret_field_forbidden (headers are forbidden); plain unknown fields -> unknown_field + allowed list
```

```json
// 5) Bad effort on switch (allowed values + suggestion returned)
{"selector":"acme-worker","model":"acme/acme-flash:ultra"}
// -> 400 code=bad_effort, allowed=["low","high"], hint: "Check the model's available efforts..."
```

```json
// 6) Unsupported api (strict single-protocol allowlist; no silent pass)
{"providers":{"acme":{"api":"my-made-up-api","baseURL":"https://api.acme.example/v1","apiKeyEnv":"ACME_API_KEY","models":[{"id":"m"}]}}}
// -> 400 code=api_unsupported, allowed=["openai-completions"],
//    hint: "Only OpenAI-compatible chat completions is supported; point baseURL at any OpenAI-compatible endpoint."
```

```json
// 7) Strict types (no coercion): displayName/api/reasoning/name/id must be strings;
//    contextWindow/maxTokens positive integers; efforts entries strings;
//    reasoningEfforts values string or null
{"providers":{"acme":{"displayName":123,"baseURL":"https://api.acme.example/v1","apiKeyEnv":"ACME_API_KEY","models":[{"id":"m"}]}}}
// -> 400 code=invalid_type, hint: "must be a string"
```

```json
// 8) Malformed overlay already on disk: GET /api/models is still 200, but says so
{"ok":true,"revision":"...","overlay":{"valid":false,"errors":[{"path":"providers.acme.baseURL","message":"..."}],"providers":{}}}
```

CLI error rendering:
- Human: `ERROR providers.acme.baseURL: must use https:// ... (hint)` + `NEXT: ...`, exit `2`.
- `--json`: errors go to **stderr** as JSON (success stdout is JSON), exit `0/2/3/1`
  (`0` ok, `2` validation, `3` conflict, `1` runtime).

---

## CLI cheat sheet

| Action | Purpose | Key flags |
|---|---|---|
| `list` | list merged catalog (backward-compatible) | `--all`, `--json` |
| `schema` | machine schema + examples + rules | `--json` |
| `guide` | short plain-text instructions | — |
| `validate` | dry-run validation, never writes | `--file PATH\|-`, `--json` |
| `apply` | full-replace overlay | `--file PATH\|-`, `--dry-run`, `--json`, `--if-match REV` |
| `set-provider` | upsert one provider preserving others/defaultModel | `<provider> --file PATH\|-`, `--dry-run`, `--json`, `--if-match REV` |
| `delete-provider` | remove one overlay provider | `<provider>`, `--dry-run`, `--json`, `--if-match REV` |
| `reset` | delete overlay file | `--dry-run`, `--json`, `--if-match REV` |
| `switch` | assign model to worker(s), no wake | `--selector`, `--model`, `--json` |

Rules of thumb for agents: **`schema` → `validate` → write with `If-Match` → `GET /api/models` to confirm `revision`/`warnings` → `switch` when needed.** Never write `provider_models.json` by hand.
