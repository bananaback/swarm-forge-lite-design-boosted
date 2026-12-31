"""Provider/model overlay API tests for watch.py (/api/models* contract v1)."""
from __future__ import annotations

import json
import os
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
from swarm.store import SwarmStore, now_iso
from swarm.watch import create_watch_server


def _profile(home: Path) -> None:
    pdir = home / "profiles" / "headless"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "cordis.patch.yml").write_text(
        """
- id: agent-default-model
  config:
    provider: opencode-go
    model: deepseek-v4.1-flash
    reasoningEffort: low
- id: llm-pi-ai
  config:
    providers:
      opencode-go:
        displayName: OpenCode Go
        baseURL: https://opencode.example.com/v1
        apiKeyEnv: OPENCODE_API_KEY
        reasoning: low
        headers:
          Authorization: Bearer hidden-secret
        models:
          - id: deepseek-v4.1-flash
            name: DeepSeek V4.1 Flash
            contextWindow: 1000000
            maxTokens: 384000
            reasoningEfforts:
              off: null
              low: low
              high: high
""",
        encoding="utf-8",
    )


def _server(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("SWARM_FILES_ROOTS", raising=False)
    dsh_home = tmp_path / "dsh"
    _profile(dsh_home)
    ws = tmp_path / "ws"
    ws.mkdir()
    store = SwarmStore(ws / "swarm")
    mgr = SwarmManager(store, dsh_home=dsh_home, launcher=lambda *a: None)
    mgr.reset(title="Models Test", cwd=str(ws))
    mgr.add(name="w1", brief="one")
    mgr.add(name="w2", brief="two")
    server = create_watch_server(store, host="127.0.0.1", port=0, manager=mgr)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port, store, mgr, thread


def _req(port: int, path: str, *, method: str = "GET", body: dict | None = None, headers: dict[str, str] | None = None, raw_body: bytes | None = None):
    data = raw_body
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw.decode("utf-8"))
        except Exception:
            return exc.code, {"raw": raw.decode("utf-8", "replace")}


PROVIDER_CFG = {
    "displayName": "Custom Wire",
    "api": "openai-completions",
    "baseURL": "https://api.example.com/v1",
    "apiKeyEnv": "CUSTOM_WIRE_API_KEY",
    "reasoning": "low",
    "models": [
        {"id": "wire-1", "name": "Wire One", "contextWindow": 128000, "maxTokens": 8192, "efforts": ["low", "high"]}
    ],
}


def test_models_get_save_delete_reset_redaction_and_switch(tmp_path: Path, monkeypatch) -> None:
    server, port, store, mgr, thread = _server(tmp_path, monkeypatch)
    overlay_file = store.home_dir / "provider_models.json"
    try:
        st, data = _req(port, "/api/models")
        assert st == 200 and data["ok"] is True
        assert "providerConfigs" not in data
        # Base profile provider metadata exposed; headers/literal secrets stripped.
        assert "hidden-secret" not in json.dumps(data)
        op = next(p for p in data["providers"] if p["id"] == "opencode-go")
        assert op["source"] == "profile" and op["overridden"] is False
        assert op["apiKeyEnv"] == "OPENCODE_API_KEY"
        assert {m["id"] for m in op["models"]} >= {"deepseek-v4.1-flash"}
        assert data["defaultModel"]["spec"] == "opencode-go/deepseek-v4.1-flash:low"
        assert any(w["name"] == "w1" and "model" in w for w in data["workers"])
        assert data["overlay"].get("providers") == {} and data["overlay"].get("valid") is True
        assert not overlay_file.exists()

        # Save overlay (replaces providers/defaultModel atomically) with custom defaultModel.
        st, saved = _req(port, "/api/models/config", method="POST", body={
            "action": "save",
            "providers": {"custom": PROVIDER_CFG},
            "defaultModel": {"provider": "custom", "model": "wire-1", "reasoningEffort": "high"},
        })
        assert st == 200 and saved["ok"] is True and saved["action"] == "save"
        assert saved["providerCount"] == 1 and saved["modelCount"] == 1
        cat = saved["catalog"]
        assert cat["defaultModel"]["spec"] == "custom/wire-1:high"
        assert any(p["id"] == "custom" and p["source"] == "custom" for p in cat["providers"])
        assert "custom/wire-1" in {m["id"] for m in cat["models"]}
        assert "custom" in cat["overlay"]["providers"]
        assert overlay_file.is_file() and (overlay_file.stat().st_mode & 0o777) == 0o600
        doc = json.loads(overlay_file.read_text())
        assert doc["version"] == 1 and doc["providers"]["custom"]["apiKeyEnv"] == "CUSTOM_WIRE_API_KEY"

        # Security/validation errors: fieldErrors without value echo; overlay unchanged.
        before = overlay_file.read_text()
        bad_bodies = [
            {"action": "save", "providers": {"badkey": {"apiKey": "sk-literal-secret", "models": []}}},
            {"action": "save", "providers": {"badheaders": {"headers": {"Authorization": "Bearer secret"}, "models": []}}},
            {"action": "save", "providers": {"badenv": {"apiKeyEnv": "sk-literal-secret", "models": []}}},
            {"action": "save", "providers": {"badurl": {"baseURL": "http://api.example.com/v1", "models": []}}},
            {"action": "save", "providers": {"baduserinfo": {"baseURL": "https://u:p@api.example.com/v1", "models": []}}},
            {"action": "save", "providers": {"badquery": {"baseURL": "https://api.example.com/v1?token=x", "models": []}}},
            {"action": "save", "providers": {"badurl2": {"baseURL": "file:///etc/passwd", "models": []}}},
            {"action": "save", "providers": {"bad id": {"models": []}}},
            {"action": "save", "providers": {"emptymodels": {"models": []}}},
            {"action": "save", "providers": {"dup": {"models": [{"id": "a"}, {"id": "a"}]}}},
            {"action": "save", "providers": {"colon": {"models": [{"id": "a:b"}]}}},
            {"action": "save", "providers": {"nested": {"models": [{"id": "a", "headers": {"x": "y"}}]}}},
            {"action": "save", "providers": {"custom": PROVIDER_CFG}, "extraField": 1},
            {"action": "save", "providers": {"custom": PROVIDER_CFG}, "defaultModel": {"provider": "custom", "model": "nope"}},
        ]
        for body in bad_bodies:
            st, err = _req(port, "/api/models/config", method="POST", body=body)
            assert st == 400, (body, st, err)
            assert err.get("fieldErrors"), err
            assert "sk-literal-secret" not in json.dumps(err)
            assert "Bearer secret" not in json.dumps(err)
        assert overlay_file.read_text() == before

        # Content-Type / size / method / Sec-Fetch-Site guards.
        st, _ = _req(port, "/api/models/config", method="POST", raw_body=json.dumps({"action": "reset"}).encode(), headers={"Content-Type": "text/plain"})
        assert st == 415
        st, _ = _req(port, "/api/models/config", method="POST", body={"action": "reset"}, headers={"Sec-Fetch-Site": "cross-site"})
        assert st == 403
        st, _ = _req(port, "/api/models/config", method="GET")
        assert st == 405
        big = json.dumps({"action": "save", "providers": {"x": {"models": [{"id": "m", "name": "n" * 100}] * 1}}}).encode()
        big += b" " * (128 * 1024 + 10)
        st, _ = _req(port, "/api/models/config", method="POST", raw_body=big, headers={"Content-Type": "application/json"})
        assert st == 400

        # Switch validation + no synthetic wake / no resume key.
        st, err = _req(port, "/api/models/switch", method="POST", body={"selector": "w1", "model": "custom/wire-1:high", "resume": True})
        assert st == 400 and err.get("fieldErrors")
        st, err = _req(port, "/api/models/switch", method="POST", body={"selector": "w1", "model": "custom/wire-1:ultra"})
        assert st == 400
        st, err = _req(port, "/api/models/switch", method="POST", body={"selector": "nope", "model": "custom/wire-1"})
        assert st == 400
        st, err = _req(port, "/api/models/switch", method="POST", body={"selector": "w1", "model": "custom/nope"})
        assert st == 400
        wake_before = mgr.read_board(since=0, channel="*")["headSeq"]
        st, switched = _req(port, "/api/models/switch", method="POST", body={"selector": "w1", "model": "custom/wire-1:high"})
        assert st == 200 and switched == {"ok": True, "switched": [{"name": "w1", "model": "custom/wire-1:high"}], "resumed": []}
        sw = store.load_swarm(mgr.active_swarm_id, normalize=False)
        w1 = sw["workers"]["w1"]
        assert w1["model"] == "custom/wire-1:high" and w1["patchPath"]
        assert w1["state"] != "working" and not w1.get("pendingWake") and not sw.get("launchQueue")
        assert mgr.read_board(since=0, channel="*")["headSeq"] == wake_before
        # Generated patch must include llm-pi-ai providers with overlay provider
        # config (apiKeyEnv reference, baseURL/models) while preserving base providers.
        patch_text = Path(w1["patchPath"]).read_text()
        assert "provider: custom" in patch_text and "model: wire-1" in patch_text
        assert "reasoningEffort: high" in patch_text
        assert "llm-pi-ai" in patch_text
        assert "CUSTOM_WIRE_API_KEY" in patch_text
        assert "opencode-go" in patch_text
        assert "sk-literal-secret" not in patch_text
        # Switch all works, killed excluded/rejected.
        st, switched = _req(port, "/api/models/switch", method="POST", body={"selector": "all", "model": "opencode-go/deepseek-v4.1-flash"})
        assert st == 200 and {x["name"] for x in switched["switched"]} >= {"w1", "w2"}

        # delete_provider reverts to profile / removes custom; reset removes file without creating.
        st, deleted = _req(port, "/api/models/config", method="POST", body={"action": "delete_provider", "provider": "custom"})
        assert st == 200 and deleted["action"] == "delete_provider"
        assert "custom" not in {p["id"] for p in deleted["catalog"]["providers"]}
        assert all(m["provider"] != "custom" for m in deleted["catalog"]["models"])
        st, saved2 = _req(port, "/api/models/config", method="POST", body={"action": "save", "providers": {"custom": PROVIDER_CFG}})
        assert st == 200 and overlay_file.is_file()
        st, reset = _req(port, "/api/models/config", method="POST", body={"action": "reset"})
        assert st == 200 and reset["providerCount"] == 0 and reset["modelCount"] == 0
        assert not overlay_file.exists()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_agent_schema_validate_errors_revision_warnings(tmp_path: Path, monkeypatch) -> None:
    server, port, store, mgr, thread = _server(tmp_path, monkeypatch)
    overlay_file = store.home_dir / "provider_models.json"
    monkeypatch.delenv("CUSTOM_WIRE_API_KEY", raising=False)
    try:
        # Schema self-description endpoint (shared models.model_config_schema).
        st, schema = _req(port, "/api/models/schema")
        assert st == 200 and schema["ok"] is True and "models schema" in str(schema.get("docs"))
        assert schema["limits"]["providersMax"] == 64 and schema["limits"]["modelsPerProviderMax"] == 128
        assert "apiKeyEnv" in schema["fields"]["provider"]["allowedKeys"]
        assert {"save", "upsert_provider", "delete_provider", "reset"} <= set(schema["actions"])
        assert schema["examples"]["valid"] and schema["examples"]["invalid"]
        assert schema["switch"]["example"]
        # Every schema valid example passes dry-run validation; invalid examples fail.
        for example in schema["examples"]["valid"]:
            st, res = _req(port, "/api/models/validate", method="POST", body=example)
            assert st == 200 and res["ok"] is True and res["valid"] is True, (example, res)
        for item in schema["examples"]["invalid"]:
            st, res = _req(port, "/api/models/validate", method="POST", body=item["payload"])
            assert st == 400 and res["ok"] is False, (item, st, res)
            codes = {e.get("code") for e in res.get("fieldErrors") or []}
            assert codes & set(item.get("expectedErrorCodes") or []), (item, res)

        # Validate is mutation-free and returns normalized + warnings + diff.
        save_body = {
            "providers": {"custom": PROVIDER_CFG},
            "defaultModel": {"provider": "custom", "model": "wire-1", "reasoningEffort": "high"},
        }
        st, val = _req(port, "/api/models/validate", method="POST", body=save_body)
        assert st == 200 and val["ok"] is True and val["valid"] is True
        assert val["normalized"]["providers"]["custom"]["apiKeyEnv"] == "CUSTOM_WIRE_API_KEY"
        assert not overlay_file.exists()
        codes = {w["code"] for w in val["warnings"]}
        assert "api_key_env_unset" in codes
        assert val["diff"]["providersAdded"] == ["custom"]

        # Validate invalid payload: structured codes/hints; no value echo, 400.
        bad = {"providers": {"badkey": {"apiKey": "sk-literal-secret", "models": []}}}
        st, val = _req(port, "/api/models/validate", method="POST", body=bad)
        assert st == 400 and val["ok"] is False and val["valid"] is False
        assert "sk-literal-secret" not in json.dumps(val)
        err = val["fieldErrors"][0]
        assert err["code"] == "secret_field_forbidden"
        assert "Use apiKeyEnv with the NAME" in err["message"]
        assert err.get("hint")
        assert val["hint"] and "models schema" in str(val["docs"])
        assert not overlay_file.exists()

        bad_env = {"providers": {"c": {"apiKeyEnv": "sk-literal-secret", "models": [{"id": "m"}]}}}
        st, val = _req(port, "/api/models/validate", method="POST", body=bad_env)
        assert st == 400 and val["fieldErrors"][0]["code"] == "invalid_api_key_env"
        assert val["fieldErrors"][0].get("hint")
        bad_url = {"providers": {"c": {"baseURL": "https://u:p@host/v1", "models": [{"id": "m"}]}}}
        st, val = _req(port, "/api/models/validate", method="POST", body=bad_url)
        assert st == 400 and val["fieldErrors"][0]["code"] == "url_credentials_or_query"
        bad_action = {"action": "save", "providers": {"c": {"models": [{"id": "m"}]}}}
        st, res = _req(port, "/api/models/validate", method="POST", body=bad_action)
        assert st == 400 and res["fieldErrors"][0]["code"] == "bad_action"

        # GET exposes revision + ETag header; If-Match protects against clobbering.
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/api/models")
        resp = conn.getresponse()
        data = json.loads(resp.read())
        etag = resp.getheader("ETag")
        rev = data["revision"]
        conn.close()
        assert etag == f'"{rev}"' and bool(rev)
        stale = "0" * len(rev)
        cfg_body = {"action": "save", **save_body}
        st, conflict = _req(port, "/api/models/config", method="POST", body=cfg_body, headers={"If-Match": f'"{stale}"'})
        assert st == 409 and conflict.get("code") == "revision_conflict" and conflict.get("revision") == rev
        assert not overlay_file.exists()
        st, saved = _req(port, "/api/models/config", method="POST", body=cfg_body, headers={"If-Match": f'"{rev}"'})
        assert st == 200 and saved["revision"] != rev
        rev2 = saved["revision"]
        assert overlay_file.exists()
        st, _ = _req(port, "/api/models/config", method="POST", body={"action": "reset"}, headers={"X-Overlay-Revision": rev2})
        assert st == 200 and not overlay_file.exists()
        st, _ = _req(port, "/api/models/config", method="POST", body=cfg_body,
                     headers={"If-Match": f'"{stale}"'})
        assert st == 409

        # Switch errors: unknown model/effort/worker suggestions & codes.
        st, saved = _req(port, "/api/models/config", method="POST", body=cfg_body)
        assert st == 200
        st, err = _req(port, "/api/models/switch", method="POST", body={"selector": "w1", "model": "custom/wire-2"})
        assert st == 400 and err["fieldErrors"][0]["code"] == "unknown_model"
        st, err = _req(port, "/api/models/switch", method="POST", body={"selector": "w1", "model": "custom/wire-1:ultra"})
        assert st == 400 and err["fieldErrors"][0]["code"] == "bad_effort"
        assert err["fieldErrors"][0]["allowed"] == ["low", "high"]
        st, err = _req(port, "/api/models/switch", method="POST", body={"selector": "ghost", "model": "custom/wire-1"})
        assert st == 400 and err["fieldErrors"][0]["code"] == "unknown_worker"

        # Warnings: overwrite profile/unset key/unused provider; working worker switch warning.
        overwrite_doc = {"providers": {
            "opencode-go": {"displayName": "My Override", "api": "openai-completions", "baseURL": "https://api.example.com/v1", "apiKeyEnv": "X_KEY",
                            "models": [{"id": "deepseek-v4.1-flash", "name": "x", "contextWindow": 1000, "maxTokens": 100}]},
            "unused": {"displayName": "Unused", "baseURL": "https://u.example.com/v1", "apiKeyEnv": "UNUSED_KEY",
                       "models": [{"id": "m", "name": "m"}]},
        }}
        st, val = _req(port, "/api/models/validate", method="POST", body=overwrite_doc)
        assert st == 200 and val["ok"] is True, val
        wcodes = {w["code"] for w in val["warnings"]}
        assert {"overwrite_profile_provider", "api_key_env_unset", "unused_overlay_provider"} <= wcodes
        st, saved = _req(port, "/api/models/config", method="POST", body={"action": "save", **overwrite_doc})
        assert st == 200 and saved.get("warnings"), saved
        sw = store.load_swarm(mgr.active_swarm_id, normalize=False)
        now = now_iso()
        sw["workers"]["w1"].update({
            "state": "working", "runnerPid": os.getpid(),
            "currentRunStartedAt": now, "lastActivityAt": now,
        })
        store.save_swarm(sw)
        st, sw_res = _req(port, "/api/models/switch", method="POST", body={"selector": "w1", "model": "unused/m:low"})
        assert st == 200 and sw_res["resumed"] == []
        assert any(w["code"] == "worker_busy_next_turn" for w in sw_res.get("warnings", [])), sw_res
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)
