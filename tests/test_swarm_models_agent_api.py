"""Agent-facing provider/model config API tests (CLI + HTTP) for #2619/#2629.

Covers `sf.py swarm models ...` CLI actions (list/schema/guide/validate/apply/
set-provider/delete-provider/reset/switch + dry-run/errors/hints), HTTP
GET /api/models/schema, POST /api/models/validate, guided fieldErrors/hints on
config/switch, warnings, revision conflict, malformed-overlay visibility,
schema-example round trips, and regression of existing models routes.

All fixtures are temp dirs; live board config is never touched.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
TOOLS = PACK / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from swarm.manager import SwarmManager
from swarm.models import KNOWN_PROVIDER_APIS
from swarm.store import SwarmStore
from swarm.watch import create_watch_server

SECRET_OC = "sk-OC-AGENT-SECRET"
SECRET_MARIN = "sk-MARIN-AGENT-SECRET"
SECRET_REJECTED = "sk-REJECTED-AGENT-SECRET"

PROFILE_PATCH = f"""\
- id: agent-default-model
  name: "@deepseek-ai/dsh-agent-default-model"
  config:
    provider: opencode-go
    model: deepseek-v4.1-flash
    reasoningEffort: low
- id: llm-pi-ai
  name: "@deepseek-ai/dsh-llm-pi-ai"
  config:
    providers:
      opencode-go:
        apiKey: {SECRET_OC}
        baseURL: https://example.invalid/v1
        models:
          - id: deepseek-v4.1-flash
            name: DeepSeek v4.1 Flash
            contextWindow: 1000000
            maxTokens: 384000
            reasoningEfforts:
              low: low
              high: high
      marin:
        apiKey: {SECRET_MARIN}
        baseURL: https://example.invalid/marin/v1
        models:
          - id: deepseek-v4.1-flash-1214
            name: DeepSeek v4.1 Flash 1214 Marin
            reasoningEfforts:
              low: low
              high: high
"""


def _write_profile(dsh_home: Path) -> None:
    pdir = dsh_home / "profiles" / "headless"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "cordis.patch.yml").write_text(PROFILE_PATCH, encoding="utf-8")


def _provider(pid: str = "localmock") -> dict:
    return {
        "displayName": "Local Mock",
        "api": KNOWN_PROVIDER_APIS[0],
        "baseURL": "https://mock.example.invalid/v1",
        "apiKeyEnv": "LOCALMOCK_API_KEY",
        "reasoning": "off",
        "models": [
            {
                "id": "m1",
                "name": "Mock One",
                "contextWindow": 131072,
                "maxTokens": 8192,
                "efforts": ["low", "high"],
            },
            {"id": "m2", "name": "Mock Two", "contextWindow": 65536, "maxTokens": 4096},
        ],
    }


def _overlay_doc() -> dict:
    return {"version": 1, "providers": {"localmock": _provider()}, "defaultModel": None}


def _write_json(path: Path, data) -> Path:
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def _clean_env(home: Path, dsh_home: Path) -> dict[str, str]:
    env = dict(os.environ)
    for key in (
        "SWARM_IN_WORKER_TURN", "SWARM_SWARM_ID", "SWARM_WORKER", "SWARM_HOP",
        "SWARM_CLI", "SWARM_RUNNER_BACKEND", "SWARM_RUNNER",
    ):
        env.pop(key, None)
    env["SWARM_BOARD_HOME"] = str(home)
    env["DSH_HOME"] = str(dsh_home)
    return env


def _cli(home: Path, dsh_home: Path, *args: str, stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(TOOLS / "sf.py"), "swarm", "models", *args],
        cwd=PACK,
        capture_output=True,
        text=True,
        input=stdin_text,
        env=_clean_env(home, dsh_home),
        check=False,
    )


def _cli_raw(home: Path, dsh_home: Path, *args: str, data: bytes) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, str(TOOLS / "sf.py"), "swarm", "models", *args],
        cwd=PACK,
        capture_output=True,
        input=data,
        env=_clean_env(home, dsh_home),
        check=False,
    )


def _cli_json(res: subprocess.CompletedProcess[str]) -> dict:
    text = (res.stdout or "").strip()
    if text.startswith("{"):
        return json.loads(text)
    err = (res.stderr or "").strip()
    if err.startswith("{"):
        return json.loads(err)
    raise AssertionError(f"no JSON payload; rc={res.returncode} stdout={res.stdout!r} stderr={res.stderr!r}")


def _setup(tmp_path: Path, *, workers: bool = True):
    dsh_home = tmp_path / "dsh-home"
    _write_profile(dsh_home)
    store = SwarmStore(tmp_path / "swarm-home")
    mgr = SwarmManager(
        store,
        dsh_home=dsh_home,
        launcher=lambda sid, w, p, pay: os.getpid(),
    )
    mgr.reset(title="Agent Models API", cwd=str(tmp_path))
    if workers:
        mgr.add(name="w1", brief="worker one")
        mgr.add(name="w2", brief="worker two")
    server = create_watch_server(store, host="127.0.0.1", port=0, manager=mgr)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return store, mgr, dsh_home, server, port, thread


def _teardown(server, thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=2.0)


def _http(port: int, method: str, path: str, *, body: dict | None = None, raw: bytes | None = None,
          headers: dict[str, str] | None = None):
    data = raw if raw is not None else (json.dumps(body).encode("utf-8") if body is not None else None)
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8")), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(text)
        except Exception:
            parsed = {"raw": text}
        return exc.code, parsed, dict(exc.headers)


def _walk_keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield str(k)
            yield from _walk_keys(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_keys(v)


def _assert_no_secret(payload, *secrets: str) -> None:
    text = json.dumps(payload)
    for secret in secrets:
        assert secret not in text, f"secret leaked: {secret}"
    keys = set(_walk_keys(payload))
    assert "providerConfigs" not in keys
    assert "apiKey" not in keys
    assert "headers" not in keys


def _assert_guided_error(data: dict, *, expect_codes: set[str] | None = None, secrets: tuple[str, ...] = ()) -> None:
    assert data.get("ok") is False or "error" in data, data
    errors = data.get("fieldErrors")
    assert isinstance(errors, list) and errors, data
    for item in errors:
        assert isinstance(item.get("path"), str)
        assert isinstance(item.get("message"), str) and item["message"]
        assert isinstance(item.get("hint"), str) and item["hint"], item
    if expect_codes:
        codes = {str(e.get("code")) for e in errors}
        assert codes & expect_codes, f"expected one of {expect_codes}, got {codes}: {errors}"
    steps = data.get("nextSteps")
    assert isinstance(steps, list) and steps, data
    docs = data.get("docs")
    assert docs is not None and ("models schema" in json.dumps(docs) or "schema" in json.dumps(docs)), data
    assert isinstance(data.get("hint"), str) and data["hint"]
    _assert_no_secret(data, *secrets)


def _board_head(store: SwarmStore, mgr: SwarmManager) -> int:
    swarm = store.load_swarm(mgr.active_swarm_id, normalize=False)
    assert swarm is not None
    return int(swarm["board"].get("headSeq", 0))


def _worker_models(store: SwarmStore, mgr: SwarmManager) -> dict[str, str]:
    swarm = store.load_swarm(mgr.active_swarm_id, normalize=False)
    assert swarm is not None
    return {n: str(w.get("model") or "") for n, w in swarm["workers"].items()}


def test_cli_list_schema_guide_and_malformed_overlay_visibility(tmp_path: Path) -> None:
    store, mgr, dsh_home, server, port, thread = _setup(tmp_path)
    home = store.home_dir
    overlay_path = home / "provider_models.json"
    try:
        # Backward-compatible `models [--all] [--json]` + explicit `list`.
        r = _cli(home, dsh_home, "--json")
        assert r.returncode == 0, r.stderr
        legacy = json.loads(r.stdout)
        assert legacy["defaultModel"]["spec"] == "opencode-go/deepseek-v4.1-flash:low"
        assert any(m["id"] == "opencode-go/deepseek-v4.1-flash" for m in legacy["models"])
        assert not overlay_path.exists()

        r = _cli(home, dsh_home, "list", "--json")
        assert r.returncode == 0, r.stderr
        listing = json.loads(r.stdout)
        assert listing["defaultModel"]["spec"] == "opencode-go/deepseek-v4.1-flash:low"
        assert not overlay_path.exists()
        r_all = _cli(home, dsh_home, "list", "--all", "--json")
        assert r_all.returncode == 0, r_all.stderr
        assert json.loads(r_all.stdout)["models"]
        _assert_no_secret(listing, SECRET_OC, SECRET_MARIN)

        # Self-describing schema (CLI + HTTP share the essential contract).
        r = _cli(home, dsh_home, "schema", "--json")
        assert r.returncode == 0, r.stderr
        schema = json.loads(r.stdout)
        for key in ("schemaVersion", "limits", "fields", "actions", "switch", "examples"):
            assert key in schema, f"schema missing {key}: {sorted(schema)}"
        assert schema["schemaVersion"] == 1
        assert schema["limits"]["providersMax"] == 64
        assert schema["limits"]["modelsPerProviderMax"] == 128
        assert schema["limits"]["bodyMaxBytes"] == 131072
        assert "apiKeyEnv" in schema["fields"]["provider"]["allowedKeys"]
        assert {"save", "delete_provider", "reset"}.issubset(set(schema["actions"]))
        assert schema["examples"]["valid"] and schema["examples"]["invalid"]
        assert "apiKeyEnv" in schema.get("guide", "") or "apiKeyEnv" in json.dumps(schema)
        assert not overlay_path.exists()

        st, http_schema, _ = _http(port, "GET", "/api/models/schema")
        assert st == 200, http_schema
        assert http_schema["schemaVersion"] == 1
        assert http_schema["limits"]["providersMax"] == 64
        assert http_schema["fields"] == schema["fields"] or http_schema["fields"]["provider"]["allowedKeys"] == schema["fields"]["provider"]["allowedKeys"]
        st, bad_host, _ = _http(port, "GET", "/api/models/schema", headers={"Host": "evil.example"})
        assert st == 403 and "host" in bad_host.get("error", "")

        # Plain-text guide for humans/agents.
        r = _cli(home, dsh_home, "guide")
        assert r.returncode == 0, r.stderr
        guide = r.stdout
        for token in ("set-provider", "validate", "apply", "switch", "apiKeyEnv", "schema"):
            assert token in guide, f"guide missing {token}: {guide[:400]}"
        _assert_no_secret({"guide": guide}, SECRET_OC, SECRET_MARIN)

        # Malformed on-disk overlay must be visible (never silently treated as empty).
        overlay_path.write_text("{not valid json", encoding="utf-8")
        st, data, _ = _http(port, "GET", "/api/models")
        assert st == 200
        overlay_info = data.get("overlay") or {}
        assert overlay_info.get("valid") is False, overlay_info
        assert overlay_info.get("errors"), overlay_info
        assert any(p["id"] == "opencode-go" for p in data["providers"])
        r = _cli(home, dsh_home, "list", "--json")
        assert r.returncode == 0, r.stderr
        cli_list = json.loads(r.stdout)
        cli_overlay = cli_list.get("overlay") or {}
        assert cli_overlay.get("valid") is False, cli_overlay
        assert cli_overlay.get("errors"), cli_overlay
        # Repair via apply; then overlay is valid again.
        cfg_file = _write_json(tmp_path / "repair.json", _overlay_doc())
        r = _cli(home, dsh_home, "apply", "--file", str(cfg_file), "--json")
        assert r.returncode == 0, r.stderr
        st, data, _ = _http(port, "GET", "/api/models")
        assert st == 200 and (data.get("overlay") or {}).get("valid") is True
    finally:
        _teardown(server, thread)


def test_cli_validate_apply_dry_run_and_guided_errors(tmp_path: Path) -> None:
    store, mgr, dsh_home, server, port, thread = _setup(tmp_path)
    home = store.home_dir
    overlay_path = home / "provider_models.json"
    try:
        good = _write_json(tmp_path / "good.json", _overlay_doc())
        r = _cli(home, dsh_home, "validate", "--file", str(good), "--json")
        assert r.returncode == 0, r.stderr
        out = _cli_json(r)
        assert out.get("ok") is True and out.get("valid") is True
        assert out.get("providerCount") == 1 and out.get("modelCount") == 2
        assert not overlay_path.exists()
        # stdin input works.
        r = _cli(home, dsh_home, "validate", "--file", "-", "--json", stdin_text=json.dumps(_overlay_doc()))
        assert r.returncode == 0, r.stderr
        assert _cli_json(r).get("valid") is True
        assert not overlay_path.exists()

        # Invalid config: exit 2, structured guided errors, no secret echo, no write.
        bad_doc = {
            "providers": {
                "p": {
                    "apiKey": SECRET_REJECTED,
                    "baseURL": "http://remote.example.invalid/v1",
                    "apiKeyEnv": SECRET_REJECTED,
                    "models": [{"id": "bad:model"}],
                }
            }
        }
        bad = _write_json(tmp_path / "bad.json", bad_doc)
        r = _cli(home, dsh_home, "validate", "--file", str(bad), "--json")
        assert r.returncode == 2, f"stdout={r.stdout} stderr={r.stderr}"
        assert not r.stdout.strip(), "CLI --json errors must go to stderr only"
        assert r.stderr.lstrip().startswith("{")
        err = _cli_json(r)
        _assert_guided_error(err, expect_codes={"secret_field_forbidden"}, secrets=(SECRET_REJECTED,))
        paths = {e["path"] for e in err["fieldErrors"]}
        assert any("apiKey" in p for p in paths)
        assert any("baseURL" in p for p in paths)
        assert any("models[0].id" in p for p in paths)
        # Hint for baseURL mentions https/localhost; secret hint mentions apiKeyEnv/never.
        base_err = next(e for e in err["fieldErrors"] if "baseURL" in e["path"])
        assert "https" in base_err["hint"].lower()
        secret_err = next(e for e in err["fieldErrors"] if "apiKey" in e["path"] and "apiKeyEnv" not in e["path"])
        assert "apiKeyEnv" in secret_err["hint"] and "never" in secret_err["hint"].lower()
        # Human mode prints ERROR + path + hint + NEXT steps.
        r_h = _cli(home, dsh_home, "validate", "--file", str(bad))
        assert r_h.returncode == 2
        human = r_h.stderr + r_h.stdout
        assert "ERROR" in human and "NEXT" in human and "apiKey" in human
        assert SECRET_REJECTED not in human
        assert not overlay_path.exists()

        # More guided errors: unknown field, bad apiKeyEnv, bad URL, unknown default model.
        cases = [
            ({"providers": {"p": {"unknownField": 1, "models": [{"id": "m"}]}}}, "unknown_field"),
            ({"providers": {"p": {"apiKeyEnv": "sk-bad-env-name", "models": [{"id": "m"}]}}}, "invalid_api_key_env"),
            ({"providers": {"p": {"baseURL": "https://u:p@example.invalid/v1?token=x", "models": [{"id": "m"}]}}}, "url_credentials_or_query"),
            ({"providers": {"p": {"baseURL": "http://example.invalid/v1", "models": [{"id": "m"}]}}}, "url_scheme"),
            ({"providers": {"p": {"models": [{"id": "m"}]}}, "defaultModel": {"provider": "p", "model": "nope"}}, "unknown_model"),
        ]
        for idx, (doc, expected_code) in enumerate(cases):
            f = _write_json(tmp_path / f"bad{idx}.json", doc)
            r = _cli(home, dsh_home, "validate", "--file", str(f), "--json")
            assert r.returncode == 2, f"{doc}: rc={r.returncode} {r.stdout} {r.stderr}"
            err = _cli_json(r)
            _assert_guided_error(err, expect_codes={expected_code}, secrets=("sk-bad-env-name",))
            assert not overlay_path.exists()

        # Apply full overlay doc; dry-run never writes.
        r = _cli(home, dsh_home, "apply", "--file", str(good), "--dry-run", "--json")
        assert r.returncode == 0, r.stderr
        assert not overlay_path.exists()
        r = _cli(home, dsh_home, "apply", "--file", str(good), "--json")
        assert r.returncode == 0, r.stderr
        out = _cli_json(r)
        assert out.get("ok") is True and out.get("action") == "save"
        assert overlay_path.is_file()
        assert stat.S_IMODE(overlay_path.stat().st_mode) == 0o600
        disk = json.loads(overlay_path.read_text(encoding="utf-8"))
        assert set(disk["providers"]) == {"localmock"}
        _assert_no_secret(disk, SECRET_OC, SECRET_MARIN, SECRET_REJECTED)

        # Invalid apply does not mutate existing overlay.
        before = overlay_path.read_bytes()
        r = _cli(home, dsh_home, "apply", "--file", str(bad), "--json")
        assert r.returncode == 2
        assert overlay_path.read_bytes() == before
    finally:
        _teardown(server, thread)


def test_revision_token_parity_http_cli_and_cross_surface_if_match(tmp_path: Path) -> None:
    store, mgr, dsh_home, server, port, thread = _setup(tmp_path)
    home = store.home_dir
    overlay_path = home / "provider_models.json"
    try:
        # Absent overlay: HTTP and CLI emit the same 64-char token.
        st, data, _ = _http(port, "GET", "/api/models")
        assert st == 200, data
        rev_absent = data["revision"]
        assert isinstance(rev_absent, str) and len(rev_absent) == 64, rev_absent
        cli_list = _cli(home, dsh_home, "list", "--json")
        assert cli_list.returncode == 0, cli_list.stderr
        assert _cli_json(cli_list)["revision"] == rev_absent

        # HTTP token works for CLI apply --if-match (cross-surface accepted).
        cfg = {
            "providers": {
                "p": {
                    "baseURL": "https://p.example.invalid/v1",
                    "models": [{"id": "m"}],
                }
            }
        }
        cfg_path = _write_json(tmp_path / "rev-cfg.json", cfg)
        applied = _cli(
            home, dsh_home, "apply", "--file", str(cfg_path),
            "--if-match", rev_absent, "--json",
        )
        assert applied.returncode == 0, applied.stderr
        assert overlay_path.exists()

        # Present overlay: tokens still match; HTTP If-Match accepts the CLI token.
        st, data, _ = _http(port, "GET", "/api/models")
        assert st == 200, data
        rev_present = data["revision"]
        assert rev_present != rev_absent and len(rev_present) == 64
        cli_list2 = _cli(home, dsh_home, "list", "--json")
        assert cli_list2.returncode == 0, cli_list2.stderr
        cli_rev = _cli_json(cli_list2)["revision"]
        assert cli_rev == rev_present
        st, body, _ = _http(
            port, "POST", "/api/models/config",
            body={"action": "save", "providers": cfg["providers"]},
            headers={"If-Match": cli_rev},
        )
        assert st == 200, body
    finally:
        _teardown(server, thread)


def test_cli_set_provider_delete_reset_preserve_other_providers(tmp_path: Path) -> None:
    store, mgr, dsh_home, server, port, thread = _setup(tmp_path)
    home = store.home_dir
    overlay_path = home / "provider_models.json"
    try:
        # Start with two providers + defaultModel via apply.
        base_doc = {
            "version": 1,
            "providers": {
                "localmock": _provider(),
                "other": {
                    "displayName": "Other",
                    "baseURL": "https://other.example.invalid/v1",
                    "apiKeyEnv": "OTHER_API_KEY",
                    "models": [{"id": "om", "name": "Other Model"}],
                },
            },
            "defaultModel": {"provider": "localmock", "model": "m1", "reasoningEffort": "high"},
        }
        base_file = _write_json(tmp_path / "base.json", base_doc)
        r = _cli(home, dsh_home, "apply", "--file", str(base_file), "--json")
        assert r.returncode == 0, r.stderr
        before = overlay_path.read_bytes()

        # set-provider upserts one provider and preserves others + defaultModel.
        p3 = {
            "displayName": "Third",
            "baseURL": "https://third.example.invalid/v1",
            "apiKeyEnv": "THIRD_API_KEY",
            "models": [{"id": "tm", "name": "Third Model", "efforts": ["low", "high"]}],
        }
        p3_file = _write_json(tmp_path / "p3.json", p3)
        r = _cli(home, dsh_home, "set-provider", "third", "--file", str(p3_file), "--dry-run", "--json")
        assert r.returncode == 0, r.stderr
        assert overlay_path.read_bytes() == before
        r = _cli(home, dsh_home, "set-provider", "third", "--file", str(p3_file), "--json")
        assert r.returncode == 0, r.stderr
        out = _cli_json(r)
        assert out.get("ok") is True and out.get("action") in {"upsert_provider", "set_provider"}
        disk = json.loads(overlay_path.read_text(encoding="utf-8"))
        assert set(disk["providers"]) == {"localmock", "other", "third"}
        assert disk["defaultModel"]["provider"] == "localmock"
        assert disk["providers"]["other"]["models"][0]["id"] == "om"

        # Invalid set-provider rejects without mutation or secret echo.
        bad_file = _write_json(tmp_path / "badp.json", {"apiKey": SECRET_REJECTED, "models": [{"id": "x"}]})
        before = overlay_path.read_bytes()
        r = _cli(home, dsh_home, "set-provider", "bad", "--file", str(bad_file), "--json")
        assert r.returncode == 2
        err = _cli_json(r)
        _assert_guided_error(err, expect_codes={"secret_field_forbidden"}, secrets=(SECRET_REJECTED,))
        assert overlay_path.read_bytes() == before

        # delete-provider dry-run vs real; defaultModel preserved when other provider removed.
        r = _cli(home, dsh_home, "delete-provider", "other", "--dry-run", "--json")
        assert r.returncode == 0, r.stderr
        assert overlay_path.read_bytes() == before
        r = _cli(home, dsh_home, "delete-provider", "other", "--json")
        assert r.returncode == 0, r.stderr
        disk = json.loads(overlay_path.read_text(encoding="utf-8"))
        assert set(disk["providers"]) == {"localmock", "third"}
        assert disk["defaultModel"]["provider"] == "localmock"

        # CLI --if-match: stale revision exits 3 and does not mutate; current revision works.
        r = _cli(home, dsh_home, "list", "--json")
        assert r.returncode == 0, r.stderr
        listing = json.loads(r.stdout)
        rev = listing.get("revision") or (listing.get("overlay") or {}).get("revision")
        assert rev, listing
        before = overlay_path.read_bytes()
        r = _cli(home, dsh_home, "delete-provider", "third", "--if-match", "stale-rev", "--json")
        assert r.returncode == 3, f"stdout={r.stdout} stderr={r.stderr}"
        assert not r.stdout.strip() and r.stderr.lstrip().startswith("{")
        err = _cli_json(r)
        assert err.get("code") in {"revision_conflict", "conflict"} or "revision" in json.dumps(err).lower()
        assert overlay_path.read_bytes() == before
        r = _cli(home, dsh_home, "delete-provider", "third", "--if-match", rev, "--json")
        assert r.returncode == 0, r.stderr
        disk = json.loads(overlay_path.read_text(encoding="utf-8"))
        assert set(disk["providers"]) == {"localmock"}

        # reset dry-run keeps file; reset removes it; list afterwards never recreates.
        r = _cli(home, dsh_home, "reset", "--dry-run", "--json")
        assert r.returncode == 0, r.stderr
        assert overlay_path.is_file()
        r = _cli(home, dsh_home, "reset", "--json")
        assert r.returncode == 0, r.stderr
        assert not overlay_path.exists()
        r = _cli(home, dsh_home, "list", "--json")
        assert r.returncode == 0, r.stderr
        assert not overlay_path.exists()

        # Malformed overlay on disk: set-provider/delete-provider refuse with guided error.
        overlay_path.write_text("{broken json", encoding="utf-8")
        p_file = _write_json(tmp_path / "p_after_broken.json", p3)
        for args in (("set-provider", "newp", "--file", str(p_file), "--json"),
                     ("delete-provider", "localmock", "--json")):
            r = _cli(home, dsh_home, *args)
            assert r.returncode == 2, f"{args}: {r.stdout} {r.stderr}"
            err = _cli_json(r)
            _assert_guided_error(err, expect_codes={"overlay_invalid"})
        # Full apply repairs it.
        r = _cli(home, dsh_home, "apply", "--file", str(base_file), "--json")
        assert r.returncode == 0, r.stderr
        assert json.loads(overlay_path.read_text(encoding="utf-8"))["providers"]
    finally:
        _teardown(server, thread)


def test_cli_switch_validated_no_wake_and_errors(tmp_path: Path) -> None:
    store, mgr, dsh_home, server, port, thread = _setup(tmp_path)
    home = store.home_dir
    overlay_path = home / "provider_models.json"
    try:
        cfg = _write_json(tmp_path / "overlay.json", _overlay_doc())
        r = _cli(home, dsh_home, "apply", "--file", str(cfg), "--json")
        assert r.returncode == 0, r.stderr
        head_before = _board_head(store, mgr)
        swarm_before = store.load_swarm(mgr.active_swarm_id, normalize=False)
        assert swarm_before is not None
        states_before = {n: w.get("state") for n, w in swarm_before["workers"].items()}
        sessions_before = {n: w.get("sessionId") for n, w in swarm_before["workers"].items()}
        runs_dir = home / "runs"
        runs_before = sorted(p.name for p in runs_dir.glob("*")) if runs_dir.exists() else []

        # Switch one worker to overlay provider/model:effort.
        r = _cli(home, dsh_home, "switch", "--selector", "w1", "--model", "localmock/m1:high", "--json")
        assert r.returncode == 0, r.stderr
        out = _cli_json(r)
        assert out.get("ok") is True
        assert out.get("switched") == [{"name": "w1", "model": "localmock/m1:high"}]
        assert out.get("resumed") == []
        assert _worker_models(store, mgr)["w1"] == "localmock/m1:high"
        patch = store.patches_dir / f"{mgr.active_swarm_id}-w1.patch.yml"
        assert patch.is_file()
        patch_text = patch.read_text(encoding="utf-8")
        assert "localmock" in patch_text and "LOCALMOCK_API_KEY" in patch_text
        assert SECRET_REJECTED not in patch_text

        # No synthetic wake / board post / run payload / state or session change.
        assert _board_head(store, mgr) == head_before
        after = store.load_swarm(mgr.active_swarm_id, normalize=False)
        assert after is not None
        assert {n: w.get("state") for n, w in after["workers"].items()} == states_before
        assert {n: w.get("sessionId") for n, w in after["workers"].items()} == sessions_before
        runs_after = sorted(p.name for p in runs_dir.glob("*")) if runs_dir.exists() else []
        assert runs_after == runs_before

        # selector all + model without effort; comma selector to profile provider.
        r = _cli(home, dsh_home, "switch", "--selector", "all", "--model", "localmock/m2", "--json")
        assert r.returncode == 0, r.stderr
        assert {s["name"] for s in _cli_json(r)["switched"]} == {"w1", "w2"}
        assert _worker_models(store, mgr) == {"w1": "localmock/m2", "w2": "localmock/m2"}
        r = _cli(home, dsh_home, "switch", "--selector", "w1,w2", "--model", "opencode-go/deepseek-v4.1-flash:low", "--json")
        assert r.returncode == 0, r.stderr
        assert _worker_models(store, mgr) == {
            "w1": "opencode-go/deepseek-v4.1-flash:low",
            "w2": "opencode-go/deepseek-v4.1-flash:low",
        }
        assert _board_head(store, mgr) == head_before

        # Guided switch errors (exit 2, hints/suggestions, no mutation/secret echo).
        snapshot = _worker_models(store, mgr)
        cases = [
            (("--selector", "ghost", "--model", "localmock/m1"), "unknown_worker"),
            (("--selector", "w1", "--model", "localmock/does-not-exist"), "unknown_model"),
            (("--selector", "w1", "--model", "localmock/m1:max"), "bad_effort"),
            (("--selector", "w1", "--model", "not-a-spec"), "invalid_spec"),
        ]
        for args, code in cases:
            r = _cli(home, dsh_home, "switch", *args, "--json")
            assert r.returncode == 2, f"{args}: rc={r.returncode} {r.stdout} {r.stderr}"
            err = _cli_json(r)
            _assert_guided_error(err, expect_codes={code})
            if code == "invalid_spec":
                assert "provider/model[:effort]" in json.dumps(err)
            assert _worker_models(store, mgr) == snapshot, f"mutated on rejected switch {args}"
        # Effort error lists available efforts; unknown worker lists selectable workers.
        r = _cli(home, dsh_home, "switch", "--selector", "w1", "--model", "localmock/m1:max", "--json")
        err = _cli_json(r)
        effort_err = err["fieldErrors"][0]
        assert "low" in json.dumps(effort_err) and "high" in json.dumps(effort_err)
        r = _cli(home, dsh_home, "switch", "--selector", "ghost", "--model", "localmock/m1", "--json")
        err = _cli_json(r)
        assert "w1" in json.dumps(err) or "workers" in json.dumps(err).lower()
        r = _cli(home, dsh_home, "switch", "--selector", "w1", "--model", "localmock/nope", "--json")
        err = _cli_json(r)
        assert "models list" in json.dumps(err) or "localmock/" in json.dumps(err)
        # Working workers are non-blocking with a next-turn warning (if reported).
        if _worker_models(store, mgr):
            r = _cli(home, dsh_home, "switch", "--selector", "w1", "--model", "localmock/m1:low", "--json")
            assert r.returncode == 0, r.stderr
            out = _cli_json(r)
            assert out.get("ok") is True and out.get("resumed") == []
    finally:
        _teardown(server, thread)


def test_http_schema_validate_guided_errors_warnings_and_revision(tmp_path: Path) -> None:
    store, mgr, dsh_home, server, port, thread = _setup(tmp_path)
    home = store.home_dir
    overlay_path = home / "provider_models.json"
    try:
        # GET schema / 405 on GET validate / no mutation.
        st, schema, headers = _http(port, "GET", "/api/models/schema")
        assert st == 200 and schema.get("schemaVersion") == 1
        assert not overlay_path.exists()
        st, body, _ = _http(port, "GET", "/api/models/validate")
        assert st == 405
        st, body, _ = _http(port, "GET", "/api/models/config")
        assert st == 405
        st, body, _ = _http(port, "GET", "/api/models/switch")
        assert st == 405

        # Valid validate call: full overlay document accepted, 200, no write.
        st, body, _ = _http(port, "POST", "/api/models/validate", body=_overlay_doc())
        assert st == 200, body
        assert body.get("ok") is True and body.get("valid") is True
        assert body.get("providerCount") == 1 and body.get("modelCount") == 2
        assert not overlay_path.exists()
        # action:"validate" wrapper is also accepted and remains mutation-free.
        st, body, _ = _http(port, "POST", "/api/models/validate",
                            body={"action": "validate", **_overlay_doc()})
        assert st == 200 and body.get("ok") is True and body.get("valid") is True, body
        assert not overlay_path.exists()

        # Invalid validate call: 400 guided fieldErrors, no echo, no write.
        bad = {
            "providers": {
                "p": {
                    "apiKey": SECRET_REJECTED,
                    "apiKeyEnv": "sk-bad-env-name",
                    "baseURL": "https://u:p@example.invalid/v1?token=1#f",
                    "models": [{"id": "bad:model"}],
                }
            }
        }
        st, body, _ = _http(port, "POST", "/api/models/validate", body=bad)
        assert st == 400, body
        _assert_guided_error(body, expect_codes={"secret_field_forbidden"}, secrets=(SECRET_REJECTED, "sk-bad-env-name"))
        assert not overlay_path.exists()

        # Guards: Content-Type, Host/Origin/Sec-Fetch-Site, oversize, malformed JSON.
        st, body, _ = _http(port, "POST", "/api/models/validate", body=_overlay_doc(),
                            headers={"Content-Type": "text/plain"})
        assert st == 415
        for hdr in ({"Origin": "http://evil.example"}, {"Sec-Fetch-Site": "cross-site"}, {"Host": "evil.example"}):
            st, body, _ = _http(port, "POST", "/api/models/validate", body=_overlay_doc(), headers=hdr)
            assert st == 403, (hdr, st, body)
        st, body, _ = _http(port, "POST", "/api/models/validate", raw=b"{not json")
        assert st == 400
        st, body, _ = _http(port, "POST", "/api/models/validate", raw=b"[]")
        assert st == 400
        assert not overlay_path.exists()

        # Existing config endpoint errors gain hint/nextSteps; success + revision/If-Match.
        st, body, _ = _http(port, "POST", "/api/models/config",
                            body={"action": "save", "providers": bad["providers"]})
        assert st == 400
        _assert_guided_error(body, expect_codes={"secret_field_forbidden"}, secrets=(SECRET_REJECTED,))
        st, body, _ = _http(port, "POST", "/api/models/config", body={"action": "nope"})
        assert st == 400
        _assert_guided_error(body, expect_codes={"bad_action"})

        st, saved, headers = _http(port, "POST", "/api/models/config",
                                   body={"action": "save", "providers": {"localmock": _provider()}})
        assert st == 200 and saved.get("action") == "save"
        assert overlay_path.is_file()
        rev1 = saved.get("revision") or headers.get("X-Overlay-Revision") or headers.get("x-overlay-revision")
        assert rev1
        st, catalog, headers = _http(port, "GET", "/api/models")
        assert st == 200
        assert (catalog.get("revision") or headers.get("X-Overlay-Revision") or headers.get("x-overlay-revision")) == rev1

        # Stale If-Match -> 409 no mutation; current revision accepted.
        before = overlay_path.read_bytes()
        st, body, _ = _http(port, "POST", "/api/models/config",
                            body={"action": "delete_provider", "provider": "localmock"},
                            headers={"If-Match": "stale-revision"})
        assert st == 409, body
        assert body.get("hint") and (body.get("revision") or body.get("currentRevision")) == rev1
        assert overlay_path.read_bytes() == before
        st, saved2, _ = _http(port, "POST", "/api/models/config",
                              body={"action": "delete_provider", "provider": "localmock"},
                              headers={"If-Match": f'"{rev1}"'})
        assert st == 200 and saved2.get("action") == "delete_provider"
        disk_after_delete = json.loads(overlay_path.read_text(encoding="utf-8"))
        assert disk_after_delete.get("providers") == {}

        # upsert_provider preserves other providers + defaultModel (HTTP action).
        st, body, _ = _http(port, "POST", "/api/models/config", body={
            "action": "save",
            "providers": {
                "localmock": _provider(),
                "other": {
                    "displayName": "Other", "api": KNOWN_PROVIDER_APIS[0],
                    "baseURL": "https://other.example.invalid/v1", "apiKeyEnv": "OTHER_API_KEY",
                    "models": [{"id": "om", "name": "Other Model"}],
                },
            },
            "defaultModel": {"provider": "localmock", "model": "m1", "reasoningEffort": "high"},
        })
        assert st == 200, body
        st, up, _ = _http(port, "POST", "/api/models/config", body={
            "action": "upsert_provider", "provider": "third",
            "config": {
                "displayName": "Third", "api": KNOWN_PROVIDER_APIS[0],
                "baseURL": "https://third.example.invalid/v1", "apiKeyEnv": "THIRD_API_KEY",
                "models": [{"id": "tm", "name": "Third Model", "efforts": ["low", "high"]}],
            },
        })
        assert st == 200 and up.get("action") == "upsert_provider", up
        disk_up = json.loads(overlay_path.read_text(encoding="utf-8"))
        assert set(disk_up["providers"]) == {"localmock", "other", "third"}
        assert disk_up["defaultModel"]["provider"] == "localmock"
        st, body, _ = _http(port, "POST", "/api/models/config", body={
            "action": "upsert_provider", "provider": "third",
            "config": {"apiKey": SECRET_REJECTED, "models": [{"id": "tm"}]},
        })
        assert st == 400
        _assert_guided_error(body, expect_codes={"secret_field_forbidden"}, secrets=(SECRET_REJECTED,))
        assert set(json.loads(overlay_path.read_text(encoding="utf-8"))["providers"]) == {"localmock", "other", "third"}
        # Clean back to a known state for later checks.
        st, body, _ = _http(port, "POST", "/api/models/config", body={
            "action": "save", "providers": {"localmock": _provider()},
        })
        assert st == 200, body
        head_before_switch = _board_head(store, mgr)
        st, sw, _ = _http(port, "POST", "/api/models/switch", body={"selector": "w1", "model": "localmock/m1:low"})
        assert st == 200 and sw.get("ok") is True, sw
        assert sw.get("switched") == [{"name": "w1", "model": "localmock/m1:low"}]
        assert sw.get("resumed") == []
        assert _board_head(store, mgr) == head_before_switch
        # Guided switch errors: unknown worker/model/bad effort + no mutation.
        snapshot = _worker_models(store, mgr)
        for payload, code in (
            ({"selector": "ghost", "model": "localmock/m1"}, "unknown_worker"),
            ({"selector": "w1", "model": "localmock/nope"}, "unknown_model"),
            ({"selector": "w1", "model": "localmock/m1:max"}, "bad_effort"),
        ):
            st, body, _ = _http(port, "POST", "/api/models/switch", body=payload)
            assert st == 400, (payload, st, body)
            _assert_guided_error(body, expect_codes={code})
            assert _worker_models(store, mgr) == snapshot
        st, body, _ = _http(port, "POST", "/api/models/switch",
                            body={"selector": "w1", "model": "localmock/m1:max"})
        assert "low" in json.dumps(body) and "high" in json.dumps(body)

        # Warnings (non-blocking): unset apiKeyEnv + unused provider/model.
        warn_provider = {
            "displayName": "Warn Provider",
            "api": KNOWN_PROVIDER_APIS[0],
            "baseURL": "https://warn.example.invalid/v1",
            "apiKeyEnv": "RUNE_AGENT_TEST_UNSET_KEY",
            "models": [{"id": "wm", "name": "Warn Model", "efforts": ["low"]}],
        }
        before_validate = overlay_path.read_bytes()
        st, body, _ = _http(port, "POST", "/api/models/validate",
                            body={"providers": {"warnprov": warn_provider}})
        assert st == 200 and body.get("ok") is True and body.get("valid") is True
        warn_codes = {w.get("code") for w in body.get("warnings") or []}
        assert "api_key_env_unset" in warn_codes, body
        assert any(c in warn_codes for c in ("unused_overlay_provider", "unused_overlay_model")), body
        assert overlay_path.read_bytes() == before_validate
        st, saved3, _ = _http(port, "POST", "/api/models/config",
                              body={"action": "save", "providers": {"warnprov": warn_provider}})
        assert st == 200 and saved3.get("ok") is True
        assert overlay_path.is_file()

        # Malformed overlay surfaced in GET, then repaired.
        overlay_path.write_text("{broken", encoding="utf-8")
        st, data, _ = _http(port, "GET", "/api/models")
        assert st == 200
        ov = data.get("overlay") or {}
        assert ov.get("valid") is False and ov.get("errors"), ov
        st, body, _ = _http(port, "POST", "/api/models/config",
                            body={"action": "save", "providers": {"localmock": _provider()}})
        assert st == 200
        st, data, _ = _http(port, "GET", "/api/models")
        assert (data.get("overlay") or {}).get("valid") is True
    finally:
        _teardown(server, thread)


def test_agent_flow_schema_examples_validate_apply_switch_and_errors(tmp_path: Path) -> None:
    store, mgr, dsh_home, server, port, thread = _setup(tmp_path)
    home = store.home_dir
    overlay_path = home / "provider_models.json"
    try:
        st, schema, _ = _http(port, "GET", "/api/models/schema")
        assert st == 200
        # Every valid schema example must validate cleanly (CLI validate).
        for idx, example in enumerate(schema["examples"]["valid"]):
            f = _write_json(tmp_path / f"ex{idx}.json", example)
            r = _cli(home, dsh_home, "validate", "--file", str(f), "--json")
            assert r.returncode == 0, f"schema valid example {idx} failed: {r.stdout} {r.stderr}"
            assert _cli_json(r).get("valid") is True
            assert not overlay_path.exists()
        # Every invalid schema example must fail with one of its expected codes.
        for idx, item in enumerate(schema["examples"]["invalid"]):
            f = _write_json(tmp_path / f"bad_ex{idx}.json", item["payload"])
            r = _cli(home, dsh_home, "validate", "--file", str(f), "--json")
            assert r.returncode == 2, f"schema invalid example {idx} did not fail: {r.stdout} {r.stderr}"
            err = _cli_json(r)
            codes = {e.get("code") for e in err.get("fieldErrors") or []}
            expected = set(item.get("expectedErrorCodes") or [])
            assert codes & expected, f"example {idx}: expected {expected}, got {codes}"

        # Agent-style end-to-end on temp board: validate -> apply -> switch -> list.
        example = schema["examples"]["valid"][0]
        ex_file = _write_json(tmp_path / "agent_overlay.json", example)
        r = _cli(home, dsh_home, "validate", "--file", str(ex_file), "--json")
        assert r.returncode == 0, r.stderr
        r = _cli(home, dsh_home, "apply", "--file", str(ex_file), "--json")
        assert r.returncode == 0, r.stderr
        assert overlay_path.is_file()
        disk = json.loads(overlay_path.read_text(encoding="utf-8"))
        pid = next(iter(example["providers"]))
        mid = example["providers"][pid]["models"][0]["id"]
        effort = (example["providers"][pid]["models"][0].get("efforts") or [None])[0]
        spec = f"{pid}/{mid}" + (f":{effort}" if effort else "")
        r = _cli(home, dsh_home, "switch", "--selector", "w1", "--model", spec, "--json")
        assert r.returncode == 0, r.stderr
        out = _cli_json(r)
        assert out.get("ok") is True
        assert _worker_models(store, mgr)["w1"] == spec
        patch = store.patches_dir / f"{mgr.active_swarm_id}-w1.patch.yml"
        parsed_text = patch.read_text(encoding="utf-8")
        assert pid in parsed_text
        r = _cli(home, dsh_home, "list", "--json")
        assert r.returncode == 0, r.stderr
        listing = json.loads(r.stdout)
        assert any(m["id"] == f"{pid}/{mid}" for m in listing["models"])
        # Existing GET /api/models remains compatible + runner backend untouched.
        st, data, _ = _http(port, "GET", "/api/models")
        assert st == 200 and any(p["id"] == pid for p in data["providers"])
        # reset cleans overlay; schema endpoint still works.
        r = _cli(home, dsh_home, "reset", "--json")
        assert r.returncode == 0, r.stderr
        assert not overlay_path.exists()
        st, schema2, _ = _http(port, "GET", "/api/models/schema")
        assert st == 200 and schema2.get("schemaVersion") == 1
    finally:
        _teardown(server, thread)


def test_agent_strict_types_api_allowlist_save_warnings_and_cli_stdin_edges(tmp_path: Path) -> None:
    store, mgr, dsh_home, server, port, thread = _setup(tmp_path)
    home = store.home_dir
    overlay_path = home / "provider_models.json"
    try:
        # Unsupported api: 400 api_unsupported with allowed + suggestion + actionable hint.
        st, body, _ = _http(port, "POST", "/api/models/validate", body={
            "providers": {"p": {"api": "not-a-real-api", "models": [{"id": "m"}]}}
        })
        assert st == 400, body
        _assert_guided_error(body, expect_codes={"api_unsupported"})
        err = body["fieldErrors"][0]
        assert err.get("allowed") == list(KNOWN_PROVIDER_APIS)
        assert err.get("suggestion") == KNOWN_PROVIDER_APIS[0]
        assert KNOWN_PROVIDER_APIS[0] in err["hint"] and "baseURL" in err["hint"]

        # Strict types: no coercion for string fields; no bool/string ints.
        string_fields = [
            ("displayName", {"displayName": 123}, "providers.p.displayName"),
            ("api", {"api": 123}, "providers.p.api"),
            ("baseURL", {"baseURL": 123}, "providers.p.baseURL"),
            ("apiKeyEnv", {"apiKeyEnv": 123}, "providers.p.apiKeyEnv"),
            ("reasoning", {"reasoning": 123}, "providers.p.reasoning"),
        ]
        for _name, prov_extra, path in string_fields:
            prov = {"models": [{"id": "m"}], **prov_extra}
            st, body, _ = _http(port, "POST", "/api/models/validate", body={"providers": {"p": prov}})
            assert st == 400, (prov_extra, st, body)
            _assert_guided_error(body, expect_codes={"invalid_type"})
            fe = next(e for e in body["fieldErrors"] if e["path"] == path)
            assert "string" in fe["message"].lower() or "string" in fe["hint"].lower()
        for doc, path in (
            ({"providers": {"p": {"models": [{"id": 123}]}}}, "providers.p.models[0].id"),
            ({"providers": {"p": {"models": [{"id": "m", "name": 123}]}}}, "providers.p.models[0].name"),
            ({"providers": {"p": {"models": [{"id": "m"}]}}, "defaultModel": {"provider": 1, "model": "m"}}, "defaultModel.provider"),
            ({"providers": {"p": {"models": [{"id": "m"}]}}, "defaultModel": {"provider": "p", "model": 1}}, "defaultModel.model"),
            ({"providers": {"p": {"models": [{"id": "m", "efforts": ["low"]}]}}, "defaultModel": {"provider": "p", "model": "m", "reasoningEffort": 1}}, "defaultModel.reasoningEffort"),
        ):
            st, body, _ = _http(port, "POST", "/api/models/validate", body=doc)
            assert st == 400, (doc, st, body)
            _assert_guided_error(body, expect_codes={"invalid_type"})
            assert any(e["path"] == path for e in body["fieldErrors"]), body["fieldErrors"]

        # Strict numeric/effort types; reasoningEfforts dict null allowed (off: null), non-string rejected.
        for doc in (
            {"providers": {"p": {"models": [{"id": "m", "contextWindow": True}]}}},
            {"providers": {"p": {"models": [{"id": "m", "maxTokens": "123"}]}}},
            {"providers": {"p": {"models": [{"id": "m", "efforts": [123]}]}}},
            {"providers": {"p": {"models": [{"id": "m", "reasoningEfforts": {"low": 123}}]}}},
        ):
            st, body, _ = _http(port, "POST", "/api/models/validate", body=doc)
            assert st == 400, (doc, st, body)
            _assert_guided_error(body)
        st, body, _ = _http(port, "POST", "/api/models/validate", body={
            "providers": {"p": {"models": [{"id": "m", "reasoningEfforts": {"off": None, "low": "low"}}]}}
        })
        assert st == 200 and body.get("ok") is True, body

        # Empty apiKeyEnv rejected with hint; omitted api defaults/normalizes to supported protocol.
        st, body, _ = _http(port, "POST", "/api/models/validate", body={
            "providers": {"p": {"apiKeyEnv": "", "models": [{"id": "m"}]}}
        })
        assert st == 400
        _assert_guided_error(body, expect_codes={"invalid_api_key_env"})
        assert "omit apikeyenv" in json.dumps(body).lower()
        st, body, _ = _http(port, "POST", "/api/models/validate", body={
            "providers": {"p": {"baseURL": "https://p.example.invalid/v1", "models": [{"id": "m"}]}}
        })
        assert st == 200 and body.get("ok") is True
        st, saved, _ = _http(port, "POST", "/api/models/config", body={
            "action": "save",
            "providers": {"p": {"baseURL": "https://p.example.invalid/v1", "models": [{"id": "m"}]}},
        })
        assert st == 200
        st, cat, _ = _http(port, "GET", "/api/models")
        p_view = next(p for p in cat["providers"] if p["id"] == "p")
        assert p_view["api"] == KNOWN_PROVIDER_APIS[0]

        # Typo suggestions + allowed field lists.
        st, body, _ = _http(port, "POST", "/api/models/validate", body={
            "providers": {"p": {"baseUrl": "https://x.example/v1", "models": [{"id": "m"}]}}
        })
        assert st == 400
        fe = body["fieldErrors"][0]
        assert fe["code"] == "unknown_field"
        assert fe.get("suggestion") == "baseURL"
        assert "baseURL" in (fe.get("allowed") or [])
        st, body, _ = _http(port, "POST", "/api/models/validate", body={
            "providers": {"p": {"models": [{"id": "m", "context_window": 10}]}}
        })
        assert st == 400
        fe = body["fieldErrors"][0]
        assert fe["code"] == "unknown_field" and fe.get("suggestion") == "contextWindow"
        assert "contextWindow" in (fe.get("allowed") or [])

        # Save full-replace warnings: providers_replaced + default_model_dropped; upsert preserves.
        def prov(pid: str, mid: str = "m") -> dict:
            return {
                "api": KNOWN_PROVIDER_APIS[0],
                "baseURL": f"https://{pid}.example.invalid/v1",
                "apiKeyEnv": f"{pid.upper()}_KEY",
                "models": [{"id": mid, "name": mid}],
            }
        st, body, _ = _http(port, "POST", "/api/models/config", body={
            "action": "save", "providers": {"a": prov("a"), "b": prov("b")},
            "defaultModel": {"provider": "a", "model": "m"},
        })
        assert st == 200, body
        st, body, _ = _http(port, "POST", "/api/models/config", body={
            "action": "save", "providers": {"a": prov("a")},
        })
        assert st == 200, body
        wcodes = {w.get("code") for w in body.get("warnings") or []}
        assert {"providers_replaced", "default_model_dropped"}.issubset(wcodes), body.get("warnings")
        wrep = next(w for w in body["warnings"] if w["code"] == "providers_replaced")
        assert wrep.get("removed") == ["b"]
        assert "upsert_provider" in json.dumps(wrep).lower()
        # upsert_provider preserves existing providers + defaultModel and emits no data-loss warning.
        st, body, _ = _http(port, "POST", "/api/models/config", body={
            "action": "save", "providers": {"a": prov("a")},
            "defaultModel": {"provider": "a", "model": "m"},
        })
        assert st == 200, body
        st, body, _ = _http(port, "POST", "/api/models/config", body={
            "action": "upsert_provider", "provider": "c", "config": prov("c"),
        })
        assert st == 200 and body.get("action") == "upsert_provider", body
        disk = json.loads(overlay_path.read_text(encoding="utf-8"))
        assert set(disk["providers"]) == {"a", "c"}
        assert disk["defaultModel"]["provider"] == "a"
        assert "providers_replaced" not in {w.get("code") for w in body.get("warnings") or []}

        # CLI stdin edges: invalid UTF-8, trailing junk, empty, >128KB -> exit 2 guided stderr JSON, no writes.
        before = overlay_path.read_bytes()
        for name, data, expected_codes in (
            ("trailing", b'{"providers":{}} trailing', {"invalid_json"}),
            ("invalid_utf8", b"\xff\xfe{\"providers\":{}}", {"invalid_json"}),
            ("empty", b"", {"invalid_json"}),
            ("oversize", b'{"providers":{}}' + b" " * 140000, {"cap_exceeded"}),
        ):
            r = _cli_raw(home, dsh_home, "validate", "--file", "-", "--json", data=data)
            assert r.returncode == 2, f"{name}: rc={r.returncode} stderr={r.stderr[:200]}"
            assert not r.stdout.strip(), f"{name}: error JSON must be on stderr only"
            err = json.loads(r.stderr.decode("utf-8"))
            assert err.get("ok") is False and err.get("fieldErrors"), (name, err)
            assert {e.get("code") for e in err["fieldErrors"]} & expected_codes, (name, err["fieldErrors"])
            assert err.get("hint") and err.get("nextSteps")
        assert overlay_path.read_bytes() == before
    finally:
        _teardown(server, thread)
