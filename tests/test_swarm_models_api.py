"""Backend route + regression tests for provider/model overlay configs UI API.

Covers watch.py routes (/api/models, /api/models/config, /api/models/switch),
the provider_models.json overlay, manager catalog/patch integration, redaction,
Host/Origin mutation guards, and regression of existing watch endpoints.
All fixtures live in temp dirs; live board config is never touched.
"""

from __future__ import annotations

import http.client
import json
import os
import stat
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
from swarm.models import discover_models, parse_cordis_yaml, public_models_view
from swarm.store import SwarmStore
from swarm.watch import create_watch_server

SECRET_OC = "sk-OC-SECRET-VALUE"
SECRET_MARIN = "sk-MARIN-SECRET-VALUE"
SECRET_LITERAL = "sk-REJECTED-LITERAL-SECRET"
SECRET_HEADER = "sk-PROFILE-HEADER-SECRET"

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
        headers:
          Authorization: Bearer {SECRET_HEADER}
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


def _write_profile(dsh_home: Path, profile: str = "headless") -> None:
    pdir = dsh_home / "profiles" / profile
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "cordis.patch.yml").write_text(PROFILE_PATCH, encoding="utf-8")


def _overlay_providers() -> dict:
    return {
        "localmock": {
            "displayName": "Local Mock",
            "api": "openai-completions",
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
    }


def _overlay_disk() -> dict:
    return {"version": 1, "providers": _overlay_providers()}


def _save_body(**extra) -> dict:
    return {"action": "save", "providers": _overlay_providers(), **extra}


def _walk_keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield str(k)
            yield from _walk_keys(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_keys(v)


def _assert_redacted(data, *secrets: str) -> None:
    text = json.dumps(data)
    for secret in secrets:
        assert secret not in text, f"secret leaked in response: {secret}"
    keys = set(_walk_keys(data))
    assert "providerConfigs" not in keys
    assert "apiKey" not in keys
    assert "headers" not in keys


def _http(port: int, method: str, path: str, *, raw: bytes | None = None, body: dict | None = None,
          headers: dict[str, str] | None = None):
    data = raw if raw is not None else (json.dumps(body).encode("utf-8") if body is not None else None)
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw_body = exc.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw_body)
        except Exception:
            parsed = {"raw": raw_body}
        return exc.code, parsed


def _raw_http_status(port: int, request: bytes) -> tuple[int, str]:
    import socket
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(request)
        sock.shutdown(socket.SHUT_WR)
        chunks = []
        while True:
            data = sock.recv(4096)
            if not data:
                break
            chunks.append(data)
    text = b"".join(chunks).decode("utf-8", "replace")
    first = text.splitlines()[0] if text else ""
    parts = first.split()
    return (int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0), text


def _setup(tmp_path: Path):
    dsh_home = tmp_path / "dsh-home"
    _write_profile(dsh_home)
    store = SwarmStore(tmp_path / "swarm-home")
    mgr = SwarmManager(
        store,
        dsh_home=dsh_home,
        launcher=lambda sid, w, p, pay: os.getpid(),
    )
    mgr.reset(title="Models API Test", cwd=str(tmp_path))
    mgr.add(name="w1", brief="worker one")
    mgr.add(name="w2", brief="worker two")
    server = create_watch_server(store, host="127.0.0.1", port=0, manager=mgr)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return store, mgr, server, port, thread, dsh_home


def _teardown(server, thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=2.0)


def _board_head(store: SwarmStore, mgr: SwarmManager) -> int:
    swarm = store.load_swarm(mgr.active_swarm_id, normalize=False)
    assert swarm is not None
    return int(swarm["board"].get("headSeq", 0))


def _worker_models(store: SwarmStore, mgr: SwarmManager) -> dict[str, str]:
    swarm = store.load_swarm(mgr.active_swarm_id, normalize=False)
    assert swarm is not None
    return {name: str(w.get("model") or "") for name, w in swarm["workers"].items()}


def test_models_get_merges_overlay_redacts_and_host_guard(tmp_path: Path) -> None:
    store, mgr, server, port, thread, _dsh_home = _setup(tmp_path)
    try:
        status, data = _http(port, "GET", "/api/models")
        assert status == 200 and data.get("ok") is True
        _assert_redacted(data, SECRET_OC, SECRET_MARIN, SECRET_HEADER)
        assert data["defaultModel"]["spec"] == "opencode-go/deepseek-v4.1-flash:low"
        by_id = {p["id"]: p for p in data["providers"]}
        assert {"opencode-go", "marin"}.issubset(by_id)
        assert by_id["opencode-go"]["source"] == "profile"
        model_ids = {m["id"] for m in data["models"]}
        assert "opencode-go/deepseek-v4.1-flash" in model_ids
        assert "marin/deepseek-v4.1-flash-1214" in model_ids
        assert {w["name"] for w in data["workers"]} == {"w1", "w2"}
        assert data["overlay"].get("providers") == {} and data["overlay"].get("valid") is True
        # GET never creates/mutates the overlay file.
        assert not (store.home_dir / "provider_models.json").exists()

        # Overlay provider/model appears in GET; custom source is marked clearly.
        (store.home_dir / "provider_models.json").write_text(
            json.dumps(_overlay_disk()), encoding="utf-8"
        )
        status, data = _http(port, "GET", "/api/models")
        assert status == 200
        _assert_redacted(data, SECRET_OC, SECRET_MARIN, SECRET_HEADER)
        by_id = {p["id"]: p for p in data["providers"]}
        assert by_id["localmock"]["source"] == "custom"
        assert by_id["localmock"]["overridden"] is False
        assert by_id["localmock"]["apiKeyEnv"] == "LOCALMOCK_API_KEY"
        assert {m["id"] for m in by_id["localmock"]["models"]} == {"m1", "m2"}
        model_ids = {m["id"] for m in data["models"]}
        assert {"localmock/m1", "localmock/m2"}.issubset(model_ids)
        assert set(data["overlay"]["providers"]) == {"localmock"}
        overlay_models = {m["id"]: m for m in data["overlay"]["providers"]["localmock"]["models"]}
        assert set(overlay_models) == {"m1", "m2"}
        assert all("reasoningEfforts" not in m for m in overlay_models.values())
        assert overlay_models["m1"]["efforts"] == ["low", "high"]
        assert overlay_models["m2"].get("efforts", []) == []

        # Host allowlist on GET (DNS-rebinding fence); cross-site GET is safe/read-only.
        for host in ("evil.example", f"evil.example:{port}", f"127.0.0.1:{port + 1}", "0.0.0.0"):
            st, body = _http(port, "GET", "/api/models", headers={"Host": host})
            assert st == 403 and "host" in body.get("error", ""), f"Host {host}: {st} {body}"
        for host in (f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"):
            st, body = _http(port, "GET", "/api/models", headers={"Host": host})
            assert st == 200 and body.get("ok") is True, f"Host {host}: {st} {body}"
        st, body = _http(port, "GET", "/api/models", headers={"Origin": "http://evil.example"})
        assert st == 200 and body.get("ok") is True
    finally:
        _teardown(server, thread)


def test_models_config_crud_validation_atomic_and_secret_redaction(tmp_path: Path) -> None:
    store, mgr, server, port, thread, _dsh_home = _setup(tmp_path)
    overlay_path = store.home_dir / "provider_models.json"
    try:
        # Save: create overlay file atomically with 0600 permissions.
        status, data = _http(port, "POST", "/api/models/config", body=_save_body())
        assert status == 200 and data.get("ok") is True and data.get("action") == "save", data
        assert data["providerCount"] == 1 and data["modelCount"] == 2
        assert data["catalog"]["ok"] is True
        _assert_redacted(data, SECRET_OC, SECRET_MARIN, SECRET_LITERAL, SECRET_HEADER)
        assert overlay_path.is_file()
        assert stat.S_IMODE(overlay_path.stat().st_mode) == 0o600
        disk = json.loads(overlay_path.read_text(encoding="utf-8"))
        assert disk["version"] == 1 and disk["defaultModel"] is None
        assert set(disk["providers"]) == {"localmock"}
        assert not list(store.home_dir.glob(".provider_models-*.tmp"))

        # Save replaces the full provider set; editing p2 keeps localmock when included.
        p2 = {
            "displayName": "Second", "apiKeyEnv": "P2_API_KEY",
            "baseURL": "https://p2.example.invalid/v1",
            "models": [{"id": "x1", "name": "X1", "efforts": ["low"]}],
        }
        status, data = _http(port, "POST", "/api/models/config",
                             body={"action": "save", "providers": {"p2": p2}})
        assert status == 200 and data["providerCount"] == 1
        disk = json.loads(overlay_path.read_text(encoding="utf-8"))
        assert set(disk["providers"]) == {"p2"}
        p2_edited = {**p2, "displayName": "Second Edited",
                     "models": [{"id": "x1", "name": "X1", "efforts": ["low", "high"]}]}
        status, data = _http(port, "POST", "/api/models/config",
                             body={"action": "save", "providers": {"localmock": _overlay_providers()["localmock"], "p2": p2_edited}})
        assert status == 200 and data["providerCount"] == 2
        disk = json.loads(overlay_path.read_text(encoding="utf-8"))
        assert set(disk["providers"]) == {"localmock", "p2"}
        assert disk["providers"]["p2"]["displayName"] == "Second Edited"
        assert disk["providers"]["p2"]["models"][0]["efforts"] == ["low", "high"]

        # delete_provider removes one; reset deletes the overlay file entirely.
        status, data = _http(port, "POST", "/api/models/config",
                             body={"action": "delete_provider", "provider": "p2"})
        assert status == 200 and data["action"] == "delete_provider" and data["providerCount"] == 1
        disk = json.loads(overlay_path.read_text(encoding="utf-8"))
        assert set(disk["providers"]) == {"localmock"}
        status, data = _http(port, "POST", "/api/models/config", body={"action": "reset"})
        assert status == 200 and data["action"] == "reset" and data["providerCount"] == 0
        assert not overlay_path.exists()
        status, data = _http(port, "GET", "/api/models")
        assert status == 200
        by_id = {p["id"]: p for p in data["providers"]}
        assert "localmock" not in by_id and "opencode-go" in by_id
        assert data["overlay"].get("providers") == {} and data["overlay"].get("valid") is True

        # Overlay defaultModel overrides the profile default in GET.
        status, data = _http(
            port, "POST", "/api/models/config",
            body=_save_body(defaultModel={"provider": "localmock", "model": "m1", "reasoningEffort": "high"}),
        )
        assert status == 200
        assert data["catalog"]["defaultModel"]["spec"] == "localmock/m1:high"
        assert data["catalog"]["defaultModel"]["profile"] == "overlay"
        disk = json.loads(overlay_path.read_text(encoding="utf-8"))
        assert disk["defaultModel"] == {"provider": "localmock", "model": "m1", "reasoningEffort": "high"}

        # Localhost http:// is allowed for local mocks; https is the default.
        local_provider = {
            "displayName": "Localhost Mock", "apiKeyEnv": "LOCALHOST_API_KEY",
            "baseURL": "http://127.0.0.1:8080/v1",
            "models": [{"id": "lm1", "name": "Localhost One"}],
        }
        st, body = _http(port, "POST", "/api/models/config",
                         body={"action": "save", "providers": {"localonly": local_provider}})
        assert st == 200 and body.get("providerCount") == 1
        st, cat = _http(port, "GET", "/api/models")
        by_id = {p["id"]: p for p in cat["providers"]}
        assert by_id["localonly"]["baseURL"] == "http://127.0.0.1:8080/v1"

        # Restore valid overlay without defaultModel, snapshot, then verify every
        # bad payload is rejected with 400, does not mutate the file, and never
        # echoes secrets. Errors carry fieldErrors paths.
        status, _ = _http(port, "POST", "/api/models/config", body=_save_body())
        assert status == 200
        before = overlay_path.read_bytes()
        bad_payloads = [
            {},
            {"action": "nope"},
            {"action": "save"},
            {"action": "save", "providers": _overlay_providers(), "unexpected": True},
            {"action": "save", "providers": _overlay_providers(), "apiKey": SECRET_LITERAL},
            {"action": "save", "providers": _overlay_providers(), "headers": {"Authorization": SECRET_LITERAL}},
            {"action": "delete_provider"},
            {"action": "delete_provider", "provider": "bad name!"},
            {"action": "delete_provider", "provider": "p", "extra": 1},
            {"action": "save", "providers": []},
            {"action": "save", "providers": {"bad name!": {}}},
            {"action": "save", "providers": {"p": {"apiKey": SECRET_LITERAL, "models": [{"id": "x"}]}}},
            {"action": "save", "providers": {"p": {"headers": {"Authorization": f"Bearer {SECRET_LITERAL}"}, "models": [{"id": "x"}]}}},
            {"action": "save", "providers": {"p": {"apiKeyEnv": SECRET_LITERAL, "models": [{"id": "x"}]}}},
            {"action": "save", "providers": {"p": {"baseURL": "https://user:pass@example.invalid/v1", "models": [{"id": "x"}]}}},
            {"action": "save", "providers": {"p": {"baseURL": "https://example.invalid/v1?key=abc", "models": [{"id": "x"}]}}},
            {"action": "save", "providers": {"p": {"baseURL": "http://example.invalid/v1", "models": [{"id": "x"}]}}},
            {"action": "save", "providers": {"p": {"baseURL": "ftp://example.invalid/v1", "models": [{"id": "x"}]}}},
            {"action": "save", "providers": {"p": {"unknownField": 1, "models": [{"id": "x"}]}}},
            {"action": "save", "providers": {"p": {"models": []}}},
            {"action": "save", "providers": {"p": {"models": "nope"}}},
            {"action": "save", "providers": {"p": {"models": [{"id": "x"}, {"id": "x"}]}}},
            {"action": "save", "providers": {"p": {"models": [{"id": "x", "contextWindow": -1}]}}},
            {"action": "save", "providers": {"p": {"models": [{"id": "x", "maxTokens": True}]}}},
            {"action": "save", "providers": {"p": {"models": [{"id": "x", "efforts": [123]}]}}},
            {"action": "save", "providers": {"p": {"models": [{"id": ""}]}}},
            {"action": "save", "providers": {"p": {"models": [{"id": "bad:model"}]}}},
            {"action": "save", "providers": _overlay_providers(),
             "defaultModel": {"provider": "localmock", "model": "missing"}},
            {"action": "save", "providers": _overlay_providers(),
             "defaultModel": {"provider": "localmock", "model": "m1", "reasoningEffort": "max"}},
            {"action": "save", "providers": _overlay_providers(),
             "defaultModel": {"provider": "localmock", "model": "m1", "extra": 1}},
            {"action": "save", "providers": _overlay_providers(), "defaultModel": "not-an-object"},
            {"action": "save", "providers": {"p": {"apiKeyEnv": "BAD=NAME", "models": [{"id": "x"}]}}},
            {"action": "save", "providers": {"p": {"apiKeyEnv": "BAD\nNAME", "models": [{"id": "x"}]}}},
            {"action": "save", "providers": {"p": {"baseURL": "file:///etc/passwd", "models": [{"id": "x"}]}}},
            {"action": "save", "providers": {"p": {"baseURL": "javascript:alert(1)", "models": [{"id": "x"}]}}},
            {"action": "save", "providers": {"p": {"baseURL": "data:text/plain,hi", "models": [{"id": "x"}]}}},
            {"action": "save", "providers": {"p": {"baseURL": "https://example.invalid/v1#frag", "models": [{"id": "x"}]}}},
            {"action": "save", "providers": {"p": {"models": [{"id": "x", "apiKey": SECRET_LITERAL}]}}},
            {"action": "save", "providers": {"p": {"models": [{"id": "x"}, {"id": "y", "headers": SECRET_LITERAL}]}}},
            {"action": "save", "providers": {"p": {"models": [{"id": "bad id"}]}}},
            {"action": "save", "providers": {"p": {"models": [{"id": "bad\x00id"}]}}},
            {"action": "save", "providers": {"p": {"models": [{"id": "x", "name": "ok", "authorization": SECRET_LITERAL}]}}},
            {"action": "save", "providers": {"p": {"models": [{"id": "x", "contextWindow": 10**10}]}}},
            {"action": "save", "providers": {"..": {"models": [{"id": "x"}]}}},
            {"action": "save", "providers": {f"p{i}": {"models": [{"id": "x"}]} for i in range(65)}},
            {"action": "save", "providers": {"p": {"models": [{"id": f"m{i}"} for i in range(129)]}}},
        ]
        for payload in bad_payloads:
            st, body = _http(port, "POST", "/api/models/config", body=payload)
            assert st == 400, f"expected 400 for {payload}: {st} {body}"
            assert body.get("fieldErrors"), f"missing fieldErrors for {payload}: {body}"
            _assert_redacted(body, SECRET_OC, SECRET_MARIN, SECRET_LITERAL, SECRET_HEADER)
            assert overlay_path.read_bytes() == before, f"overlay mutated by rejected payload {payload}"

        # Content-Type required; malformed/empty/non-object/oversize bodies rejected.
        st, body = _http(port, "POST", "/api/models/config", body=_save_body(),
                         headers={"Content-Type": "text/plain"})
        assert st == 415
        for raw in (b"{not json", b"[]", b"", b"null"):
            st, body = _http(port, "POST", "/api/models/config", raw=raw)
            assert st == 400, f"raw {raw!r}: {st} {body}"
            assert overlay_path.read_bytes() == before
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.putrequest("POST", "/api/models/config")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", "140000")
        conn.endheaders()
        resp = conn.getresponse()
        assert resp.status == 400
        resp.read()
        conn.close()
        assert overlay_path.read_bytes() == before

        # Transfer-Encoding (chunked) is rejected outright, never parsed.
        st, raw = _raw_http_status(
            port,
            (f"POST /api/models/config HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
             "Content-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n"
             "2\r\n{}\r\n0\r\n\r\n").encode("ascii"),
        )
        assert st == 400 and "transfer-encoding" in raw.lower(), f"TE response: {st} {raw[:200]}"
        assert overlay_path.read_bytes() == before

        # Non-POST on config/switch is explicitly 405 and mutation-free.
        for path in ("/api/models/config", "/api/models/switch"):
            st, body = _http(port, "GET", path)
            assert st == 405, f"GET {path}: {st} {body}"
            assert overlay_path.read_bytes() == before

        # Host/Origin mutation guard rejects cross-origin without writing.
        for headers in (
            {"Origin": "http://evil.example"},
            {"Sec-Fetch-Site": "cross-site"},
            {"Origin": f"http://127.0.0.1:{port + 1}"},
            {"Host": "evil.example"},
        ):
            st, body = _http(port, "POST", "/api/models/config", body=_save_body(), headers=headers)
            assert st == 403 and ("origin" in body.get("error", "") or "host" in body.get("error", "")), body
            assert overlay_path.read_bytes() == before
        st, body = _http(
            port, "POST", "/api/models/config", body=_save_body(),
            headers={"Origin": f"http://127.0.0.1:{port}", "Sec-Fetch-Site": "same-origin"},
        )
        assert st == 200 and body.get("action") == "save"
    finally:
        _teardown(server, thread)


def test_models_switch_workers_overlay_patch_and_no_wakes(tmp_path: Path) -> None:
    store, mgr, server, port, thread, _dsh_home = _setup(tmp_path)
    overlay_path = store.home_dir / "provider_models.json"
    overlay_path.write_text(json.dumps(_overlay_disk()), encoding="utf-8")
    try:
        head_before = _board_head(store, mgr)
        models_before = _worker_models(store, mgr)
        swarm_before = store.load_swarm(mgr.active_swarm_id, normalize=False)
        assert swarm_before is not None
        states_before = {n: w.get("state") for n, w in swarm_before["workers"].items()}
        sessions_before = {n: w.get("sessionId") for n, w in swarm_before["workers"].items()}
        runs_dir = store.home_dir / "runs"
        runs_before = sorted(p.name for p in runs_dir.glob("*")) if runs_dir.exists() else []
        launch_queue_before = list(swarm_before.get("launchQueue") or [])

        # Switch one worker to an overlay provider/model + effort.
        status, data = _http(
            port, "POST", "/api/models/switch",
            body={"selector": "w1", "model": "localmock/m1:high"},
        )
        assert status == 200 and data.get("ok") is True, data
        assert data["switched"] == [{"name": "w1", "model": "localmock/m1:high"}]
        assert data["resumed"] == []
        _assert_redacted(data, SECRET_OC, SECRET_MARIN, SECRET_LITERAL, SECRET_HEADER)
        st, catalog = _http(port, "GET", "/api/models")
        assert st == 200
        workers_now = {w["name"]: w for w in catalog["workers"]}
        assert workers_now["w1"]["model"] == "localmock/m1:high"
        assert workers_now["w2"]["model"] == models_before["w2"]
        assert "backend" in workers_now["w1"]

        # No synthetic wakes / board posts / run payloads.
        assert _board_head(store, mgr) == head_before
        after_swarm = store.load_swarm(mgr.active_swarm_id, normalize=False)
        assert after_swarm is not None
        assert {n: w.get("state") for n, w in after_swarm["workers"].items()} == states_before
        assert {n: w.get("sessionId") for n, w in after_swarm["workers"].items()} == sessions_before
        runs_after = sorted(p.name for p in runs_dir.glob("*")) if runs_dir.exists() else []
        assert runs_after == runs_before
        assert list(after_swarm.get("launchQueue") or []) == launch_queue_before

        # Patch carries the selected model AND merged overlay + profile providers.
        patch_path = store.patches_dir / f"{mgr.active_swarm_id}-w1.patch.yml"
        assert patch_path.is_file()
        parsed = parse_cordis_yaml(patch_path.read_text(encoding="utf-8"))
        assert isinstance(parsed, list)
        entries = {e.get("id"): e for e in parsed if isinstance(e, dict)}
        assert entries["agent-default-model"]["config"] == {
            "provider": "localmock", "model": "m1", "reasoningEffort": "high",
        }
        merged = entries["llm-pi-ai"]["config"]["providers"]
        assert set(merged) >= {"localmock", "opencode-go", "marin"}
        assert merged["localmock"]["apiKeyEnv"] == "LOCALMOCK_API_KEY"
        assert merged["localmock"]["baseURL"] == "https://mock.example.invalid/v1"
        assert {m["id"] for m in merged["localmock"]["models"]} == {"m1", "m2"}
        patch_text = patch_path.read_text(encoding="utf-8")
        assert SECRET_LITERAL not in patch_text
        assert "LOCALMOCK_API_KEY" in patch_text

        # Switch all workers to a profile provider/model.
        status, data = _http(
            port, "POST", "/api/models/switch",
            body={"selector": "all", "model": "opencode-go/deepseek-v4.1-flash:low"},
        )
        assert status == 200 and data.get("ok") is True
        assert {s["name"] for s in data["switched"]} == {"w1", "w2"}
        assert _worker_models(store, mgr) == {
            "w1": "opencode-go/deepseek-v4.1-flash:low",
            "w2": "opencode-go/deepseek-v4.1-flash:low",
        }
        assert _board_head(store, mgr) == head_before

        # Comma-separated selector list works, dedupes, and supports model without effort.
        status, data = _http(
            port, "POST", "/api/models/switch",
            body={"selector": "w1, w2, w1", "model": "localmock/m2"},
        )
        assert status == 200 and data.get("ok") is True
        assert {s["model"] for s in data["switched"]} == {"localmock/m2"}
        assert {s["name"] for s in data["switched"]} == {"w1", "w2"}
        assert _worker_models(store, mgr) == {"w1": "localmock/m2", "w2": "localmock/m2"}

        # Error cases: no mutation, no secret echo, structured fieldErrors.
        models_snapshot = _worker_models(store, mgr)
        error_payloads = [
            {"selector": "ghost", "model": "localmock/m1"},
            {"selector": "w1", "model": "localmock/does-not-exist"},
            {"selector": "w1", "model": "unknownprov/m1"},
            {"selector": "w1", "model": "localmock/m1:max"},
            {"selector": "w1"},
            {"model": "localmock/m1"},
            {"selector": "w1", "model": "not-a-spec"},
            {"selector": "w1,ghost", "model": "localmock/m1"},
            {"selector": ["w1"], "model": "localmock/m1"},
            {"selector": "w1", "model": "localmock/m1", "apiKey": SECRET_LITERAL},
            {"selector": "w1", "model": "localmock/m1", "resume": True},
            {"selector": "w1", "model": "localmock/m1", "wake": True},
            {"selector": "w1", "model": "localmock/m1", "workers": ["w1"]},
            {"selector": "w1", "model": "localmock/m1", "provider": "localmock"},
        ]
        for payload in error_payloads:
            st, body = _http(port, "POST", "/api/models/switch", body=payload)
            assert st == 400, f"expected 400 for {payload}: {st} {body}"
            assert body.get("fieldErrors"), f"missing fieldErrors for {payload}: {body}"
            _assert_redacted(body, SECRET_OC, SECRET_MARIN, SECRET_LITERAL, SECRET_HEADER)
            assert _worker_models(store, mgr) == models_snapshot, f"mutated on rejected {payload}"

        # Killed worker cannot be switched (and w3's model stays unchanged).
        mgr.add(name="w3", brief="killed worker")
        mgr.kill("w3")
        snapshot_with_w3 = _worker_models(store, mgr)
        st, body = _http(port, "POST", "/api/models/switch",
                         body={"selector": "w3", "model": "localmock/m1"})
        assert st == 400 and body.get("fieldErrors")
        assert _worker_models(store, mgr) == snapshot_with_w3

        for headers in (
            {"Origin": "http://evil.example"},
            {"Sec-Fetch-Site": "cross-site"},
            {"Host": "evil.example"},
        ):
            st, body = _http(
                port, "POST", "/api/models/switch",
                body={"selector": "w1", "model": "localmock/m1"},
                headers=headers,
            )
            assert st == 403 and ("origin" in body.get("error", "") or "host" in body.get("error", "")), body
        assert _worker_models(store, mgr) == snapshot_with_w3
    finally:
        _teardown(server, thread)


def test_models_overlay_malformed_and_shadowing(tmp_path: Path) -> None:
    store, mgr, server, port, thread, _dsh_home = _setup(tmp_path)
    overlay_path = store.home_dir / "provider_models.json"
    try:
        # Malformed overlay is treated as absent (safe fallback to profile catalog).
        overlay_path.write_text("{not valid json", encoding="utf-8")
        status, data = _http(port, "GET", "/api/models")
        assert status == 200 and data.get("ok") is True
        _assert_redacted(data, SECRET_OC, SECRET_MARIN, SECRET_HEADER)
        by_id = {p["id"]: p for p in data["providers"]}
        assert {"opencode-go", "marin"}.issubset(by_id)
        assert "localmock" not in by_id
        # Switch still works for profile models despite malformed overlay.
        st, body = _http(
            port, "POST", "/api/models/switch",
            body={"selector": "w1", "model": "opencode-go/deepseek-v4.1-flash:high"},
        )
        assert st == 200 and body.get("ok") is True

        # Overlay provider with same name shadows the profile provider entirely.
        shadow = {
            "version": 1,
            "providers": {
                "opencode-go": {
                    "displayName": "Overlay OpenCode",
                    "apiKeyEnv": "OC_OVERLAY_KEY",
                    "baseURL": "https://overlay.example.invalid/v1",
                    "models": [{"id": "shadow-model", "name": "Shadow", "efforts": ["low"]}],
                }
            },
        }
        overlay_path.write_text(json.dumps(shadow), encoding="utf-8")
        status, data = _http(port, "GET", "/api/models")
        assert status == 200
        _assert_redacted(data, SECRET_OC, SECRET_MARIN, SECRET_HEADER)
        by_id = {p["id"]: p for p in data["providers"]}
        assert by_id["opencode-go"]["source"] == "overlay"
        assert by_id["opencode-go"]["overridden"] is True
        assert by_id["opencode-go"]["displayName"] == "Overlay OpenCode"
        assert {m["id"] for m in by_id["opencode-go"]["models"]} == {"shadow-model"}
        model_ids = {m["id"] for m in data["models"]}
        assert "opencode-go/shadow-model" in model_ids
        assert "opencode-go/deepseek-v4.1-flash" not in model_ids
        assert "marin/deepseek-v4.1-flash-1214" in model_ids

        # Deleting the overlay entry reverts the provider to the profile base.
        st, body = _http(port, "POST", "/api/models/config",
                         body={"action": "delete_provider", "provider": "opencode-go"})
        assert st == 200 and body.get("action") == "delete_provider"
        st, data = _http(port, "GET", "/api/models")
        assert st == 200
        by_id = {p["id"]: p for p in data["providers"]}
        assert by_id["opencode-go"]["source"] == "profile"
        assert by_id["opencode-go"]["overridden"] is False
        assert any(m["id"] == "deepseek-v4.1-flash" for m in by_id["opencode-go"]["models"])
        assert "opencode-go" not in data["overlay"]["providers"]

        # Full-replace save recovers from a malformed overlay file.
        st, body = _http(port, "POST", "/api/models/config", body=_save_body())
        assert st == 200 and body.get("action") == "save"
        disk = json.loads(overlay_path.read_text(encoding="utf-8"))
        assert set(disk["providers"]) == {"localmock"}
    finally:
        _teardown(server, thread)


def test_models_routes_regression_and_runner_config_untouched(tmp_path: Path) -> None:
    store, mgr, server, port, thread, _dsh_home = _setup(tmp_path)
    runner_cfg = store.home_dir / "runner_backend.json"
    runner_bytes = json.dumps({"default": "dsh", "workers": {"w1": "native"}}).encode("utf-8")
    runner_cfg.write_bytes(runner_bytes)
    try:
        # Existing read endpoints keep working before/after model API calls.
        for path, key in (("/api/health", "ok"), ("/api/boot", "version"), ("/api/swarms", "swarms"),
                          ("/api/swarm", "workers")):
            st, body = _http(port, "GET", path)
            assert st == 200, f"{path}: {st} {body}"
            assert key in body

        st, body = _http(port, "POST", "/api/models/config", body=_save_body())
        assert st == 200 and body.get("action") == "save"
        st, body = _http(port, "POST", "/api/models/switch", body={"selector": "w1", "model": "localmock/m1:low"})
        assert st == 200 and body.get("ok") is True
        st, models = _http(port, "GET", "/api/models")
        assert st == 200 and any(p["id"] == "localmock" for p in models["providers"])

        for path, key in (("/api/health", "ok"), ("/api/boot", "version"), ("/api/swarms", "swarms"),
                          ("/api/swarm", "workers")):
            st, body = _http(port, "GET", path)
            assert st == 200, f"{path}: {st} {body}"
            assert key in body

        # Existing chat post endpoint still posts; model APIs never touch runner backend config.
        head_before = _board_head(store, mgr)
        st, body = _http(port, "POST", "/api/post", body={"text": "plain regression message"})
        assert st == 200 and body.get("ok") is True
        assert _board_head(store, mgr) == head_before + 1
        assert runner_cfg.read_bytes() == runner_bytes

        # UI shell still served (built dist or build hint) and old watch routes intact.
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
                assert resp.status in (200, 503)
        except urllib.error.HTTPError as exc:
            assert exc.code == 503
    finally:
        _teardown(server, thread)


def test_manager_catalog_overlay_and_new_worker_patch(tmp_path: Path) -> None:
    store, mgr, server, port, thread, dsh_home = _setup(tmp_path)
    overlay_path = store.home_dir / "provider_models.json"
    overlay_path.write_text(json.dumps(_overlay_disk()), encoding="utf-8")
    try:
        catalog = mgr.list_models()
        _assert_redacted(catalog, SECRET_OC, SECRET_MARIN, SECRET_HEADER)
        model_ids = {m["id"] for m in catalog.get("models") or []}
        assert {"localmock/m1", "localmock/m2", "opencode-go/deepseek-v4.1-flash"}.issubset(model_ids)
        assert catalog.get("defaultModel", {}).get("spec") == "opencode-go/deepseek-v4.1-flash:low"
        assert "localmock" in (catalog.get("overlayProviderIds") or [])

        # Direct manager switch writes the merged overlay + profile provider patch.
        res = mgr.switch_model(name="w1", model="localmock/m1:high", resume=False)
        assert res["switched"] == [{"name": "w1", "model": "localmock/m1:high"}]
        patch = store.patches_dir / f"{mgr.active_swarm_id}-w1.patch.yml"
        parsed = parse_cordis_yaml(patch.read_text(encoding="utf-8"))
        entries = {e.get("id"): e for e in parsed if isinstance(e, dict)}
        assert entries["agent-default-model"]["config"]["provider"] == "localmock"
        providers = entries["llm-pi-ai"]["config"]["providers"]
        assert set(providers) >= {"localmock", "opencode-go", "marin"}
        assert providers["localmock"]["apiKeyEnv"] == "LOCALMOCK_API_KEY"

        # New worker created with an overlay model gets a merged patch too.
        added = mgr.add(name="w3", brief="overlay worker", model="localmock/m1:low")
        assert any(w.get("name") == "w3" for w in added.get("added", []))
        w3_patch = store.patches_dir / f"{mgr.active_swarm_id}-w3.patch.yml"
        assert w3_patch.is_file()
        parsed3 = parse_cordis_yaml(w3_patch.read_text(encoding="utf-8"))
        entries3 = {e.get("id"): e for e in parsed3 if isinstance(e, dict)}
        assert entries3["agent-default-model"]["config"]["provider"] == "localmock"
        assert "localmock" in entries3["llm-pi-ai"]["config"]["providers"]

        # Overlay defaultModel overrides the catalog default for manager paths.
        overlay_path.write_text(
            json.dumps({
                "version": 1,
                "defaultModel": {"provider": "localmock", "model": "m1", "reasoningEffort": "high"},
                "providers": _overlay_providers(),
            }),
            encoding="utf-8",
        )
        catalog_dm = mgr.list_models()
        assert catalog_dm.get("defaultModel", {}).get("spec") == "localmock/m1:high"
        assert catalog_dm.get("defaultModel", {}).get("provider") == "localmock"
        added_default = mgr.add(name="w4", brief="overlay default worker")
        w4 = next(w for w in added_default.get("added", []) if w.get("name") == "w4")
        assert w4.get("model") == "localmock/m1:high"
        w4_patch = store.patches_dir / f"{mgr.active_swarm_id}-w4.patch.yml"
        parsed4 = parse_cordis_yaml(w4_patch.read_text(encoding="utf-8"))
        entries4 = {e.get("id"): e for e in parsed4 if isinstance(e, dict)}
        assert entries4["agent-default-model"]["config"]["provider"] == "localmock"
        assert entries4["agent-default-model"]["config"]["reasoningEffort"] == "high"
        assert "localmock" in entries4["llm-pi-ai"]["config"]["providers"]

        # Malformed overlay does not crash the manager catalog or switch path.
        overlay_path.write_text("{bad json", encoding="utf-8")
        catalog2 = mgr.list_models()
        _assert_redacted(catalog2, SECRET_OC, SECRET_MARIN, SECRET_HEADER)
        assert any(m["id"] == "opencode-go/deepseek-v4.1-flash" for m in catalog2.get("models") or [])
        res2 = mgr.switch_model(name="w2", model="opencode-go/deepseek-v4.1-flash:low", resume=False)
        assert res2["switched"][0]["name"] == "w2"

        # Public view never exposes internal provider configs / credentials.
        raw_catalog = discover_models(dsh_home)
        pub = public_models_view(raw_catalog)
        assert "providerConfigs" not in pub
        assert SECRET_OC not in json.dumps(pub) and SECRET_MARIN not in json.dumps(pub)
        assert SECRET_HEADER not in json.dumps(pub)
    finally:
        _teardown(server, thread)
