"""Tests for the provider/model overlay (models.py) and manager catalog integration."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1]
TOOLS = PACK / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from swarm.manager import SwarmManager
from swarm.models import (
    MODEL_CONFIG_HINTS,
    discover_models,
    dump_yaml,
    field_error_code,
    field_error_hint,
    inspect_provider_overlay,
    load_provider_overlay,
    merge_overlay_catalog,
    model_config_guide,
    model_config_schema,
    next_steps_for_error,
    normalize_provider_overlay,
    parse_cordis_yaml,
    provider_overlay_path,
    provider_overlay_revision,
    public_models_view,
    remove_overlay_provider,
    save_provider_overlay,
    upsert_overlay_provider,
    validate_provider_overlay_document,
    write_model_patch,
)
from swarm.store import SwarmStore


def _write_profile(dsh_home: Path) -> None:
    patch = dsh_home / "profiles" / "headless" / "cordis.patch.yml"
    patch.parent.mkdir(parents=True, exist_ok=True)
    patch.write_text(
        """
- id: agent-default-model
  name: "@deepseek-ai/dsh-agent-default-model"
  config:
    provider: marin
    model: m1
    reasoningEffort: low
- id: llm-pi-ai
  name: "@deepseek-ai/dsh-llm-pi-ai"
  config:
    providers:
      marin:
        displayName: Marin
        apiKeyEnv: MARIN_API_KEY
        api: openai-completions
        baseURL: https://marin.example/v1
        reasoning: low
        models:
          - id: m1
            name: Marin M1
            contextWindow: 1000000
            maxTokens: 384000
            input:
              - text
              - image
            reasoningEfforts:
              low: low
              high: high
      opencode-go:
        displayName: OpenCode Go
        apiKeyEnv: OPENCODE_API_KEY
        models:
          - id: oc1
            name: OC1
            contextWindow: 200000
            maxTokens: 100000
            reasoningEfforts:
              off: null
              low: low
      secretprov:
        displayName: Secret Prov
        apiKey: sk-PROFILE-SECRET
        headers:
          Authorization: Bearer sk-HEADER-SECRET
        baseURL: https://user:pass@secret.example/v1?api_key=sk-QUERY-SECRET
        models:
          - id: s1
            name: S1
            contextWindow: 128000
            maxTokens: 16000
""".strip()
        + "\n",
        encoding="utf-8",
    )


def _custom_provider() -> dict:
    return {
        "displayName": "Custom",
        "api": "openai-completions",
        "baseURL": "https://custom.example/v1",
        "apiKeyEnv": "CUSTOM_API_KEY",
        "reasoning": "low",
        "models": [
            {
                "id": "c1",
                "name": "Custom C1",
                "contextWindow": 128000,
                "maxTokens": 32000,
                "efforts": ["low", "high"],
            }
        ],
    }


def test_overlay_validation_roundtrip_and_secret_rejection(tmp_path: Path):
    board_home = tmp_path / "board"
    overlay = {
        "providers": {
            "custom": _custom_provider(),
            "dict_efforts": {
                "displayName": "Dict Efforts",
                "baseURL": "https://dict.example/v1",
                "apiKeyEnv": "DICT_API_KEY",
                "models": [
                    {
                        "id": "d1",
                        "reasoningEfforts": {"off": None, "low": "low"},
                    }
                ],
            },
        }
    }
    saved = save_provider_overlay(overlay, board_home=board_home)
    path = provider_overlay_path(board_home=board_home)
    assert path == board_home / "provider_models.json"
    assert path.is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    raw_text = path.read_text(encoding="utf-8")
    assert "sk-" not in raw_text
    assert json.loads(raw_text)["providers"]["dict_efforts"]["models"][0]["efforts"] == [
        "off",
        "low",
    ]

    loaded = load_provider_overlay(board_home=board_home, strict=True)
    assert loaded["version"] == 1
    assert loaded["providers"]["custom"]["models"][0]["efforts"] == ["low", "high"]
    assert saved == loaded

    # upsert/remove helpers do not write until saved
    updated = upsert_overlay_provider(
        loaded, "extra", {"apiKeyEnv": "EXTRA_API_KEY", "models": [{"id": "e1"}]}
    )
    assert set(updated["providers"]) == {"custom", "dict_efforts", "extra"}
    assert load_provider_overlay(board_home=board_home)["providers"].keys() == {
        "custom",
        "dict_efforts",
    }
    removed = remove_overlay_provider(updated, "extra")
    assert "extra" not in removed["providers"]
    assert remove_overlay_provider(removed, "missing") == removed

    # Missing overlay is empty; malformed is tolerated unless strict.
    empty_home = tmp_path / "empty-board"
    assert load_provider_overlay(board_home=empty_home) == {"version": 1, "defaultModel": None, "providers": {}}
    empty_home.mkdir()
    (empty_home / "provider_models.json").write_text("{not json", encoding="utf-8")
    assert load_provider_overlay(board_home=empty_home) == {"version": 1, "defaultModel": None, "providers": {}}
    with pytest.raises(ValueError):
        load_provider_overlay(board_home=empty_home, strict=True)

    bad_payloads = [
        {"providers": {"p": {"apiKey": "sk-LITERAL", "models": []}}},
        {"providers": {"p": {"headers": {"Authorization": "Bearer x"}, "models": []}}},
        {"providers": {"p": {"baseURL": "https://user:pass@host/v1", "models": []}}},
        {"providers": {"p": {"baseURL": "https://host/v1?api_key=sk-X", "models": []}}},
        {"providers": {"p": {"apiKeyEnv": "sk-NOT-AN-ENV-NAME", "models": []}}},
        {"providers": {"p": {"models": [{"id": "m", "apiKey": "sk-X"}]}}},
        {"providers": {"p": {"models": [{"id": "m", "efforts": ["low"]}, {"id": "m"}]}}},
        {"providers": {"bad/name": {"models": []}}},
        {"providers": {"p": {"unknownField": 1, "models": []}}},
        {"providers": {"p": {"models": "nope"}}},
        {"apiKey": "sk-TOPLEVEL", "providers": {}},
        {"version": 99, "providers": {}},
    ]
    for payload in bad_payloads:
        with pytest.raises(ValueError):
            normalize_provider_overlay(payload)


def test_discover_models_merges_overlay_and_public_view_redacts(tmp_path: Path):
    dsh_home = tmp_path / "dsh"
    board_home = tmp_path / "board"
    _write_profile(dsh_home)
    save_provider_overlay(
        {
            "providers": {
                "marin": {
                    "displayName": "Marin Overlay",
                    "baseURL": "https://marin-overlay.example/v1",
                    "models": [
                        {
                            "id": "m1",
                            "name": "Marin M1",
                            "contextWindow": 1000000,
                            "maxTokens": 384000,
                            "efforts": ["low", "high"],
                        },
                        {
                            "id": "m2",
                            "name": "Marin M2",
                            "contextWindow": 500000,
                            "maxTokens": 100000,
                            "efforts": ["off", "low", "high"],
                        },
                    ],
                },
                "custom": _custom_provider(),
                "minimal": {
                    "displayName": "Minimal",
                    "apiKeyEnv": "MIN_API_KEY",
                    "models": [{"id": "x1", "efforts": []}],
                },
            }
        },
        board_home=board_home,
    )

    catalog = discover_models(dsh_home, board_home=board_home)
    assert catalog["defaultModel"]["spec"] == "marin/m1:low"
    assert set(catalog["overlayProviderIds"]) == {"marin", "custom", "minimal"}
    by_id = {m["id"]: m for m in catalog["models"]}
    assert "marin/m1" in by_id and "marin/m2" in by_id
    assert "custom/c1" in by_id and "minimal/x1" in by_id
    assert "opencode-go/oc1" in by_id and "secretprov/s1" in by_id
    assert by_id["custom/c1"]["efforts"] == ["low", "high"]
    assert by_id["custom/c1"]["source"] == "overlay"

    merged_marin = catalog["providerConfigs"]["marin"]["config"]
    assert merged_marin["displayName"] == "Marin Overlay"
    assert merged_marin["baseURL"] == "https://marin-overlay.example/v1"
    # Base fields not restated in the overlay are preserved.
    assert merged_marin["apiKeyEnv"] == "MARIN_API_KEY"
    assert merged_marin["api"] == "openai-completions"
    assert merged_marin["models"][1]["reasoningEfforts"] == {
        "off": None,
        "low": "low",
        "high": "high",
    }
    assert merged_marin["models"][0]["input"] == ["text", "image"]
    assert catalog["providerConfigs"]["minimal"]["config"]["api"] == "openai-completions"
    assert catalog["providerConfigs"]["minimal"]["sourceProfile"] == "overlay"

    # No overlay path given => legacy behavior, no overlay merge.
    plain = discover_models(dsh_home)
    assert plain["overlayProviderIds"] == []
    assert "custom/c1" not in {m["id"] for m in plain["models"]}
    assert plain["providerConfigs"]["marin"]["config"]["displayName"] == "Marin"

    public = public_models_view(catalog)
    assert "providerConfigs" not in public
    pub_text = str(public)
    for secret in (
        "sk-PROFILE-SECRET",
        "sk-HEADER-SECRET",
        "sk-QUERY-SECRET",
        "user:pass",
        "api_key",
        "Authorization",
        "Bearer",
    ):
        assert secret not in pub_text
    providers = {p["name"]: p for p in public["providers"]}
    assert providers["marin"]["source"] == "overlay"
    assert providers["marin"]["displayName"] == "Marin Overlay"
    assert providers["marin"]["apiKeyEnv"] == "MARIN_API_KEY"
    assert [m["id"] for m in providers["marin"]["models"]] == ["m1", "m2"]
    assert providers["marin"]["models"][1]["efforts"] == ["off", "low", "high"]
    assert providers["custom"]["source"] == "overlay"
    assert providers["opencode-go"]["source"] == "profile"
    assert providers["opencode-go"]["models"][0]["efforts"] == ["off", "low"]
    assert providers["secretprov"]["baseURL"] == "https://secret.example/v1"
    assert "apiKey" not in providers["secretprov"]
    assert "headers" not in providers["secretprov"]
    public_by_id = {m["id"]: m for m in public["models"]}
    assert public_by_id["custom/c1"]["efforts"] == ["low", "high"]
    assert "secretprov/s1" in public_by_id
    assert public["overlayProviderIds"] == ["custom", "marin", "minimal"]


def test_merge_overlay_catalog_pure_and_default_provider(tmp_path: Path):
    dsh_home = tmp_path / "dsh"
    _write_profile(dsh_home)
    catalog = discover_models(dsh_home)
    overlay = normalize_provider_overlay(
        {"providers": {"custom": _custom_provider()}}
    )
    merged = merge_overlay_catalog(catalog, overlay)
    assert "custom" in merged["providerConfigs"]
    assert "custom" not in catalog["providerConfigs"]
    assert any(m["id"] == "custom/c1" for m in merged["models"])
    assert not any(m["id"] == "custom/c1" for m in catalog["models"])
    # Saving the merged catalog's overlay again is idempotent.
    normalized_again = normalize_provider_overlay(
        {"providers": {"custom": overlay["providers"]["custom"]}}
    )
    assert normalized_again == overlay

    # Overlay defaultModel overrides the profile default in the merged catalog.
    overlay_with_default = normalize_provider_overlay(
        {
            "defaultModel": {"provider": "custom", "model": "c1", "reasoningEffort": "high"},
            "providers": {"custom": _custom_provider()},
        }
    )
    merged_default = merge_overlay_catalog(catalog, overlay_with_default)
    assert merged_default["defaultModel"] == {
        "provider": "custom",
        "model": "c1",
        "reasoningEffort": "high",
        "spec": "custom/c1:high",
        "profile": "overlay",
    }
    pub = public_models_view(merged_default)
    assert pub["defaultModel"]["spec"] == "custom/c1:high"


def test_write_model_patch_includes_overlay_providers(tmp_path: Path):
    dsh_home = tmp_path / "dsh"
    board_home = tmp_path / "board"
    _write_profile(dsh_home)
    save_provider_overlay({"providers": {"custom": _custom_provider()}}, board_home=board_home)

    written = write_model_patch(
        tmp_path / "patches",
        "sw-test",
        "w1",
        "custom/c1:high",
        dsh_home=dsh_home,
        board_home=board_home,
    )
    assert written is not None
    parsed = parse_cordis_yaml(Path(written["patchPath"]).read_text(encoding="utf-8"))
    assert isinstance(parsed, list)
    assert parsed[0]["id"] == "agent-default-model"
    assert parsed[0]["config"] == {
        "provider": "custom",
        "model": "c1",
        "reasoningEffort": "high",
    }
    providers = parsed[1]["config"]["providers"]
    assert set(providers) == {"marin", "opencode-go", "secretprov", "custom"}
    assert providers["custom"]["apiKeyEnv"] == "CUSTOM_API_KEY"
    assert providers["custom"]["models"][0]["reasoningEfforts"] == {
        "low": "low",
        "high": "high",
    }
    assert "CUSTOM_API_KEY" in Path(written["patchPath"]).read_text(encoding="utf-8")

    # dump_yaml round-trips the merged provider configs.
    reparsed = parse_cordis_yaml(dump_yaml(parsed))
    assert reparsed == parsed


def test_manager_catalog_and_switch_model_with_overlay(tmp_path: Path):
    dsh_home = tmp_path / "dsh"
    board_home = tmp_path / "board"
    _write_profile(dsh_home)
    save_provider_overlay({"providers": {"custom": _custom_provider()}}, board_home=board_home)

    store = SwarmStore(board_home)
    mgr = SwarmManager(
        store,
        dsh_home=dsh_home,
        launcher=lambda *args: os.getpid(),
    )
    mgr.set_title("Overlay Swarm")
    catalog = mgr.list_models()
    assert "providerConfigs" not in catalog
    assert any(m["id"] == "custom/c1" for m in catalog["models"])
    assert any(p["name"] == "custom" for p in catalog["providers"])
    assert "sk-PROFILE-SECRET" not in str(catalog)

    added = mgr.add(name="dev", brief="do work", model="custom/c1:high")
    worker = added["added"][0]
    assert worker["model"] == "custom/c1:high"
    swarm = store.load_swarm(mgr.active_swarm_id)
    patch_path = Path(swarm["workers"]["dev"]["patchPath"])
    assert patch_path.is_file()
    patch_text = patch_path.read_text(encoding="utf-8")
    parsed = parse_cordis_yaml(patch_text)
    assert parsed[0]["config"]["provider"] == "custom"
    assert "custom" in parsed[1]["config"]["providers"]

    switched = mgr.switch_model(name="dev", model="custom/c1:low")
    assert switched["switched"] == [{"name": "dev", "model": "custom/c1:low"}]
    parsed_switched = parse_cordis_yaml(patch_path.read_text(encoding="utf-8"))
    assert parsed_switched[0]["config"]["provider"] == "custom"
    assert parsed_switched[0]["config"]["reasoningEffort"] == "low"
    assert "custom" in parsed_switched[1]["config"]["providers"]


def test_overlay_default_model_validation_and_manager_default_patch(tmp_path: Path):
    dsh_home = tmp_path / "dsh"
    board_home = tmp_path / "board"
    _write_profile(dsh_home)
    saved = save_provider_overlay(
        {
            "defaultModel": {
                "provider": "custom",
                "model": "c1",
                "reasoningEffort": "high",
            },
            "providers": {"custom": _custom_provider()},
        },
        board_home=board_home,
    )
    assert saved["defaultModel"] == {
        "provider": "custom",
        "model": "c1",
        "reasoningEffort": "high",
    }
    loaded = load_provider_overlay(board_home=board_home, strict=True)
    assert loaded["defaultModel"] == saved["defaultModel"]

    for bad in (
        {"defaultModel": "custom/c1", "providers": {}},
        {"defaultModel": {"provider": "bad/name", "model": "c1"}, "providers": {}},
        {"defaultModel": {"provider": "custom", "model": "bad:model"}, "providers": {}},
        {"defaultModel": {"provider": "custom", "model": "c1", "apiKey": "sk-X"}, "providers": {}},
        {"providers": {"a..b": {"models": [{"id": "m"}]}}},
    ):
        with pytest.raises(ValueError):
            normalize_provider_overlay(bad)

    # An overlay defaultModel that names a model not in the catalog is ignored.
    base_catalog = discover_models(dsh_home)
    unknown_default = normalize_provider_overlay(
        {
            "defaultModel": {"provider": "custom", "model": "missing"},
            "providers": {"custom": _custom_provider()},
        }
    )
    merged_unknown = merge_overlay_catalog(base_catalog, unknown_default)
    assert merged_unknown["defaultModel"]["profile"] == "headless"
    assert merged_unknown["defaultModel"]["spec"] == "marin/m1:low"

    store = SwarmStore(board_home)
    mgr = SwarmManager(store, dsh_home=dsh_home, launcher=lambda *args: os.getpid())
    mgr.set_title("Default Overlay Swarm")
    catalog = mgr.list_models()
    assert catalog["defaultModel"]["spec"] == "custom/c1:high"
    assert catalog["defaultModel"]["profile"] == "overlay"
    added = mgr.add(name="dev", brief="do work")
    assert added["added"][0]["model"] == "custom/c1:high"
    swarm = store.load_swarm(mgr.active_swarm_id)
    patch_path = Path(swarm["workers"]["dev"]["patchPath"])
    assert patch_path.is_file()
    parsed = parse_cordis_yaml(patch_path.read_text(encoding="utf-8"))
    assert parsed[0]["config"] == {
        "provider": "custom",
        "model": "c1",
        "reasoningEffort": "high",
    }
    assert "custom" in parsed[1]["config"]["providers"]


def test_overlay_default_model_effort_must_match_model_efforts(tmp_path: Path):
    dsh_home = tmp_path / "dsh"
    _write_profile(dsh_home)
    base_catalog = discover_models(dsh_home)
    overlay = normalize_provider_overlay(
        {
            "defaultModel": {"provider": "custom", "model": "c1", "reasoningEffort": "xhigh"},
            "providers": {"custom": _custom_provider()},
        }
    )
    merged = merge_overlay_catalog(base_catalog, overlay)
    # Unsupported effort in a hand-edited overlay is ignored; base default stays.
    assert merged["defaultModel"]["profile"] == "headless"
    assert merged["defaultModel"]["spec"] == "marin/m1:low"

    valid = normalize_provider_overlay(
        {
            "defaultModel": {"provider": "custom", "model": "c1", "reasoningEffort": "high"},
            "providers": {"custom": _custom_provider()},
        }
    )
    merged_valid = merge_overlay_catalog(base_catalog, valid)
    assert merged_valid["defaultModel"]["spec"] == "custom/c1:high"
    assert merged_valid["defaultModel"]["profile"] == "overlay"


def test_model_config_schema_guide_hints_and_inspect(tmp_path: Path):
    schema = model_config_schema()
    for key in (
        "schemaVersion",
        "docs",
        "limits",
        "fields",
        "actions",
        "switch",
        "apiValues",
        "warningsLegend",
        "examples",
        "commonErrors",
        "cli",
        "http",
        "errorContract",
    ):
        assert key in schema
    assert schema["limits"]["providersMax"] == 64
    assert schema["limits"]["modelsPerProviderMax"] == 128
    assert schema["limits"]["bodyMaxBytes"] == 131072
    assert "openai-completions" in schema["apiValues"]
    assert set(schema["actions"]) == {
        "save",
        "upsert_provider",
        "delete_provider",
        "reset",
        "validate",
    }
    assert schema["examples"]["valid"]
    for example in schema["examples"]["valid"]:
        normalized = normalize_provider_overlay(example)
        assert normalized["providers"]
        # Round-trip through save/load on a temp board.
        save_provider_overlay(example, board_home=tmp_path / "schema-board")
        assert load_provider_overlay(board_home=tmp_path / "schema-board", strict=True) == normalized
    for example in schema["examples"]["invalid"]:
        with pytest.raises(ValueError):
            normalize_provider_overlay(example["payload"])
    # Schema/guide never embed credential-shaped sample strings.
    text = json.dumps(schema) + model_config_guide()
    for pattern in ("sk-", "Bearer "):
        assert pattern not in text
    assert "models schema --json" in schema["docs"]
    assert "set-provider" in model_config_guide()
    assert "fieldErrors" in model_config_guide()

    # Stable error-code mapping + actionable hints (no value echo).
    assert field_error_code("providers.p.apiKey", "secret-bearing field not allowed") == "secret_field_forbidden"
    assert field_error_code("providers.p.apiKeyEnv", "must be an environment variable NAME (letters/digits/_), not a literal key") == "invalid_api_key_env"
    assert field_error_code("providers.p.baseURL", "must not embed credentials; use apiKeyEnv") == "url_credentials_or_query"
    assert field_error_code("providers.p.baseURL", "must use https:// (http://localhost or http://127.0.0.1 allowed for local mocks)") == "url_scheme"
    assert field_error_code("providers.p.baseURL", "must not include query string or fragment") == "url_credentials_or_query"
    assert field_error_code("providers.p.unknown", "unsupported field") == "unknown_field"
    assert field_error_code("providers.p.models[0].id", "id is required (1-128 chars, no whitespace/control/colon)") == "invalid_id"
    assert field_error_code("providers.p.models[0].id", "model id must not contain ':'") == "invalid_id"
    assert field_error_code("providers.p.models[0].id", "duplicate model id") == "duplicate_model_id"
    assert field_error_code("providers", "too many providers (max 64)") == "cap_exceeded"
    assert field_error_code("providers.p.models[0].efforts", "too many efforts (max 32)") == "cap_exceeded"
    assert field_error_code("providers.p.models[0].efforts", "effort must be a non-empty string <=32 chars") == "bad_effort"
    assert field_error_code("model", "unknown model: p/m") == "unknown_model"
    assert field_error_code("defaultModel.model", "unknown default model in merged catalog") == "unknown_provider"
    assert field_error_code("model", "unsupported reasoning effort for model") == "bad_effort"
    assert field_error_code("selector", 'Unknown worker "x"') == "unknown_worker"
    assert field_error_code("selector", "selector is required") == "bad_selector"
    assert field_error_code("action", "action must be save, delete_provider, or reset") == "bad_action"
    assert field_error_code("model", "invalid model spec (expected provider/model[:effort])") == "invalid_spec"

    hint = field_error_hint("providers.p.apiKey", "secret-bearing field not allowed")
    assert "apiKeyEnv" in hint and "never store the key" in hint.lower()
    hint_env = field_error_hint("providers.p.apiKeyEnv", "must be an environment variable NAME")
    assert "MY_PROVIDER_API_KEY" in hint_env
    hint_url = field_error_hint("providers.p.baseURL", "must not embed credentials; use apiKeyEnv")
    assert "https://" in hint_url and "query" in hint_url
    assert "allowed provider fields" in MODEL_CONFIG_HINTS["unknown_field"].lower()
    unknown_hint = field_error_hint("providers.p.whatever", "unsupported field")
    assert "displayName" in unknown_hint and "efforts" in unknown_hint
    steps = next_steps_for_error("unknown model")
    assert any("models list --json" in step for step in steps)
    assert any("validate --file" in step for step in steps)

    # Inspect/revision surface malformed overlays without mutating anything.
    board = tmp_path / "inspect-board"
    inspected = inspect_provider_overlay(board_home=board)
    assert inspected == {
        "exists": False,
        "valid": True,
        "errors": [],
        "revision": provider_overlay_revision(board_home=board),
        "overlay": {"version": 1, "defaultModel": None, "providers": {}},
    }
    rev_empty = inspected["revision"]
    board.mkdir()
    (board / "provider_models.json").write_text("{broken", encoding="utf-8")
    bad = inspect_provider_overlay(board_home=board)
    assert bad["exists"] is True and bad["valid"] is False and bad["errors"]
    assert bad["overlay"]["providers"] == {}
    assert bad["revision"] != rev_empty
    save_provider_overlay({"providers": {"custom": _custom_provider()}}, board_home=board)
    good = inspect_provider_overlay(board_home=board)
    assert good["valid"] is True and "custom" in good["overlay"]["providers"]
    assert good["revision"] != bad["revision"]
    assert provider_overlay_revision(board_home=board) == good["revision"]


def test_shared_strict_validator_api_types_efforts_and_catalog_checks():
    # Omitted api defaults to openai-completions; only that protocol is accepted.
    ok = validate_provider_overlay_document(
        {"providers": {"p": {"models": [{"id": "m"}]}}}
    )
    assert ok["ok"] is True
    assert ok["normalized"]["providers"]["p"]["api"] == "openai-completions"

    for bad_api in (
        "chat-completions",
        "openai-responses",
        "anthropic-messages",
        "google-generative-ai",
        "made-up-protocol",
    ):
        res = validate_provider_overlay_document(
            {"providers": {"p": {"api": bad_api, "models": [{"id": "m"}]}}}
        )
        assert res["ok"] is False
        err = res["fieldErrors"][0]
        assert err["path"] == "providers.p.api"
        assert err["code"] == "api_unsupported"
        assert err["allowed"] == ["openai-completions"]
        assert err["suggestion"] == "openai-completions"
        assert "openai-completions" in err["hint"]
        assert bad_api not in json.dumps(res)

    # Strict types: no str()/bool coercion for string fields.
    type_cases = [
        ({"providers": {"p": {"displayName": 123, "models": [{"id": "m"}]}}}, "providers.p.displayName"),
        ({"providers": {"p": {"api": 42, "models": [{"id": "m"}]}}}, "providers.p.api"),
        ({"providers": {"p": {"baseURL": 42, "models": [{"id": "m"}]}}}, "providers.p.baseURL"),
        ({"providers": {"p": {"apiKeyEnv": 42, "models": [{"id": "m"}]}}}, "providers.p.apiKeyEnv"),
        ({"providers": {"p": {"reasoning": True, "models": [{"id": "m"}]}}}, "providers.p.reasoning"),
        ({"providers": {"p": {"models": [{"id": "m", "name": 123}]}}}, "providers.p.models[0].name"),
        ({"providers": {"p": {"models": [{"id": 123}]}}}, "providers.p.models[0].id"),
        ({"providers": {"p": {"models": [{"id": "m"}]}}, "defaultModel": {"provider": 1, "model": "m"}}, "defaultModel.provider"),
        ({"providers": {"p": {"models": [{"id": "m"}]}}, "defaultModel": {"provider": "p", "model": 1}}, "defaultModel.model"),
        ({"providers": {"p": {"models": [{"id": "m", "efforts": ["low"]}]}}, "defaultModel": {"provider": "p", "model": "m", "reasoningEffort": 42}}, "defaultModel.reasoningEffort"),
    ]
    for payload, path in type_cases:
        res = validate_provider_overlay_document(payload)
        assert res["ok"] is False, payload
        err = next(e for e in res["fieldErrors"] if e["path"] == path)
        assert err["code"] == "invalid_type", (path, err)
        assert "must be a string" in err["message"]

    # Empty/literal apiKeyEnv rejected; efforts dict values must be str/null.
    empty_env = validate_provider_overlay_document(
        {"providers": {"p": {"apiKeyEnv": "", "models": [{"id": "m"}]}}}
    )
    assert empty_env["fieldErrors"][0]["code"] == "invalid_api_key_env"
    assert "omit apiKeyEnv" in empty_env["fieldErrors"][0]["hint"]
    bad_efforts = validate_provider_overlay_document(
        {"providers": {"p": {"models": [{"id": "m", "efforts": {"low": {"x": 1}}}]}}}
    )
    assert bad_efforts["fieldErrors"][0]["code"] == "invalid_type"
    list_efforts = validate_provider_overlay_document(
        {"providers": {"p": {"models": [{"id": "m", "efforts": [1, "low"]}]}}}
    )
    assert list_efforts["fieldErrors"][0]["code"] == "invalid_type"
    good_efforts = validate_provider_overlay_document(
        {"providers": {"p": {"models": [{"id": "m", "efforts": {"off": None, "low": "low"}}]}}}
    )
    assert good_efforts["ok"] is True
    assert good_efforts["normalized"]["providers"]["p"]["models"][0]["efforts"] == ["off", "low"]

    # Unknown fields list allowed values + did-you-mean suggestions.
    typo = validate_provider_overlay_document(
        {"providers": {"p": {"baseUrl": "https://x.example/v1", "models": [{"id": "m", "context_window": 10}]}}}
    )
    assert typo["ok"] is False
    by_path = {e["path"]: e for e in typo["fieldErrors"]}
    assert by_path["providers.p.baseUrl"]["code"] == "unknown_field"
    assert "baseURL" in by_path["providers.p.baseUrl"]["allowed"]
    assert by_path["providers.p.baseUrl"]["suggestion"] == "baseURL"
    assert by_path["providers.p.models[0].context_window"]["suggestion"] == "contextWindow"

    # Duplicate model ids + provider/model caps.
    dup = validate_provider_overlay_document(
        {"providers": {"p": {"models": [{"id": "m"}, {"id": "m"}]}}}
    )
    assert dup["fieldErrors"][0]["code"] == "duplicate_model_id"
    many = {"providers": {f"p{i}": {"models": [{"id": "m"}]} for i in range(65)}}
    cap = validate_provider_overlay_document(many)
    assert cap["fieldErrors"][0]["code"] == "cap_exceeded"

    # Catalog checks for defaultModel provider/model/effort.
    catalog = {
        "models": [
            {"provider": "p", "model": "m", "efforts": ["low", "high"]},
            {"provider": "other", "model": "m2", "efforts": []},
        ]
    }
    unknown_provider = validate_provider_overlay_document(
        {"providers": {"p": {"models": [{"id": "m"}]}}, "defaultModel": {"provider": "nope", "model": "m"}},
        catalog=catalog,
    )
    assert unknown_provider["fieldErrors"][0]["code"] == "unknown_provider"
    assert "p" in unknown_provider["fieldErrors"][0]["allowed"]
    unknown_model = validate_provider_overlay_document(
        {"providers": {"p": {"models": [{"id": "m"}]}}, "defaultModel": {"provider": "p", "model": "nope"}},
        catalog=catalog,
    )
    assert unknown_model["fieldErrors"][0]["code"] == "unknown_model"
    assert "p/m" in unknown_model["fieldErrors"][0]["allowed"]
    bad_effort = validate_provider_overlay_document(
        {"providers": {"p": {"models": [{"id": "m"}]}}, "defaultModel": {"provider": "p", "model": "m", "reasoningEffort": "xhigh"}},
        catalog=catalog,
    )
    assert bad_effort["fieldErrors"][0]["code"] == "bad_effort"
    assert bad_effort["fieldErrors"][0]["allowed"] == ["low", "high"]

    # Warnings are non-blocking and name-only.
    warned = validate_provider_overlay_document(
        {"providers": {"p": {"apiKeyEnv": "UNSET_PROVIDER_KEY", "models": [{"id": "m"}]}}},
        env={},
    )
    assert warned["ok"] is True
    assert warned["warnings"][0]["code"] == "api_key_env_unset"
    assert "UNSET_PROVIDER_KEY" in warned["warnings"][0]["message"]
    assert "sk-" not in json.dumps(warned)


def test_inspect_overlay_semantic_default_model_validation(tmp_path: Path):
    board = tmp_path / "semantic-board"
    board.mkdir()
    overlay_path = board / "provider_models.json"
    overlay_path.write_text(
        json.dumps(
            {
                "version": 1,
                "defaultModel": {"provider": "ghost", "model": "nope"},
                "providers": {
                    "p1": {
                        "displayName": "P1",
                        "api": "openai-completions",
                        "baseURL": "https://p1.example/v1",
                        "models": [{"id": "m1", "efforts": ["low", "high"]}],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    catalog = {
        "models": [
            {"provider": "p1", "model": "m1", "efforts": ["low", "high"]},
            {"provider": "base", "model": "bm", "efforts": ["low"]},
        ]
    }
    res = inspect_provider_overlay(board_home=board, catalog=catalog)
    assert res["valid"] is False
    assert res["errors"][0]["code"] == "unknown_provider"
    assert res["overlay"]["defaultModel"] is None
    assert "p1" in res["overlay"]["providers"]

    # Bad effort against catalog model.
    overlay_path.write_text(
        json.dumps(
            {
                "version": 1,
                "defaultModel": {"provider": "p1", "model": "m1", "reasoningEffort": "extreme"},
                "providers": {"p1": {"models": [{"id": "m1", "efforts": ["low", "high"]}]}},
            }
        ),
        encoding="utf-8",
    )
    bad_effort = inspect_provider_overlay(board_home=board, catalog=catalog)
    assert bad_effort["valid"] is False
    assert bad_effort["errors"][0]["code"] == "bad_effort"
    assert bad_effort["errors"][0]["allowed"] == ["low", "high"]
    assert bad_effort["overlay"]["defaultModel"] is None

    # Without a base catalog, overlay-defined defaultModel is still checked.
    no_catalog = inspect_provider_overlay(board_home=board)
    assert no_catalog["valid"] is False
    assert no_catalog["errors"][0]["code"] == "bad_effort"

    # Valid overlay reports valid true and keeps defaultModel.
    overlay_path.write_text(
        json.dumps(
            {
                "version": 1,
                "defaultModel": {"provider": "p1", "model": "m1", "reasoningEffort": "high"},
                "providers": {"p1": {"models": [{"id": "m1", "efforts": ["low", "high"]}]}},
            }
        ),
        encoding="utf-8",
    )
    good = inspect_provider_overlay(board_home=board, catalog=catalog)
    assert good["valid"] is True
    assert good["errors"] == []
    assert good["overlay"]["defaultModel"]["reasoningEffort"] == "high"
