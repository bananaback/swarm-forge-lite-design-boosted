"""Pure-stdlib Cordis YAML reader/writer, model catalog discovery, and patch builder.

Zero third-party dependencies. Never prints, logs, or returns API keys from public
model catalog views.
"""

from __future__ import annotations

import copy
import difflib
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

_YAML_BOOL_TRUE = {"true", "True", "TRUE"}
_YAML_BOOL_FALSE = {"false", "False", "FALSE"}
_YAML_NULL = {"null", "Null", "NULL", "~"}
_INT_RE = re.compile(r"^-?(?:0|[1-9][0-9]*)$")
_FLOAT_RE = re.compile(r"^-?(?:0|[1-9][0-9]*)\.[0-9]+(?:[eE][+-]?[0-9]+)?$")
_KEY_VAL_RE = re.compile(r"""^("(?:\\.|[^"\\])*"|'(?:''|[^'])*'|[^:#\s"'][^:]*?)\s*:(?:\s+(.*)|\s*)$""")
_SAFE_PLAIN_STR_RE = re.compile(r"^[A-Za-z0-9_./+-][A-Za-z0-9_./+@ -]*$")

OVERLAY_FILENAME = "provider_models.json"
OVERLAY_VERSION = 1
_PROVIDER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_PROVIDER_ALLOWED_FIELDS = frozenset(
    {"displayName", "api", "baseURL", "apiKeyEnv", "reasoning", "models"}
)
_MODEL_ALLOWED_FIELDS = frozenset(
    {"id", "name", "contextWindow", "maxTokens", "efforts", "reasoningEfforts", "input"}
)
_SECRET_KEY_HINTS = (
    "apikey",
    "api_key",
    "api-key",
    "secret",
    "password",
    "passwd",
    "token",
    "authorization",
    "auth",
    "credential",
    "headers",
    "header",
    "private_key",
    "privatekey",
    "cookie",
)
_MODEL_ID_RE = re.compile(r"^[^\s:\x00-\x1f\x7f]{1,128}$")
PROVIDER_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
MODEL_ID_RULE = "1..128 chars; no whitespace, control/NUL, or ':' (slashes allowed)"
API_KEY_ENV_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]{0,127}$"
URL_RULE = (
    "https://host/... (or http://localhost / http://127.0.0.1 for local mocks); "
    "trimmed; no userinfo, query string, fragment, or control/NUL"
)
KNOWN_PROVIDER_APIS = (
    "openai-completions",
)
PROVIDER_ALLOWED_FIELDS = tuple(sorted(_PROVIDER_ALLOWED_FIELDS))
MODEL_ALLOWED_FIELDS = tuple(sorted(_MODEL_ALLOWED_FIELDS))
OVERLAY_LIMITS = {
    "providersMax": 64,
    "modelsPerProviderMax": 128,
    "bodyMaxBytes": 131072,
    "providerIdMaxLength": 64,
    "providerIdPattern": PROVIDER_ID_PATTERN,
    "modelIdMaxLength": 128,
    "modelIdRule": MODEL_ID_RULE,
    "effortsMax": 32,
    "effortMaxLength": 32,
    "displayNameMaxLength": 120,
    "nameMaxLength": 120,
    "apiMaxLength": 64,
    "apiKeyEnvMaxLength": 128,
    "apiKeyEnvPattern": API_KEY_ENV_PATTERN,
    "reasoningMaxLength": 32,
    "baseURLMaxLength": 500,
    "urlRule": URL_RULE,
    "contextWindowMax": 10**9,
    "maxTokensMax": 10**9,
}


def default_dsh_home() -> Path:
    env = os.environ.get("DSH_HOME")
    return Path(env).expanduser() if env else Path.home() / ".dsh"


def _strip_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_double and ch == "\\":
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx].rstrip()
    return line.rstrip()


def _split_flow_items(inner: str) -> list[str]:
    items: list[str] = []
    buf: list[str] = []
    depth = 0
    in_single = False
    in_double = False
    escaped = False
    for ch in inner:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if in_double and ch == "\\":
            buf.append(ch)
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if ch in "[{":
                depth += 1
            elif ch in "]}":
                depth = max(0, depth - 1)
            elif ch == "," and depth == 0:
                item = "".join(buf).strip()
                if item:
                    items.append(item)
                buf = []
                continue
        buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        items.append(tail)
    return items


def _parse_scalar(raw: str) -> Any:
    text = raw.strip()
    if not text:
        return None
    if text.startswith("!!js ") or text.startswith("!js "):
        inner = text.split(" ", 1)[1].strip()
        return _parse_scalar(inner)
    if text in _YAML_NULL:
        return None
    if text in _YAML_BOOL_TRUE:
        return True
    if text in _YAML_BOOL_FALSE:
        return False
    if text.startswith('"') and text.endswith('"') and len(text) >= 2:
        inner = text[1:-1]
        out: list[str] = []
        i = 0
        while i < len(inner):
            ch = inner[i]
            if ch == "\\" and i + 1 < len(inner):
                nxt = inner[i + 1]
                mapping = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}
                out.append(mapping.get(nxt, nxt))
                i += 2
            else:
                out.append(ch)
                i += 1
        return "".join(out)
    if text.startswith("'") and text.endswith("'") and len(text) >= 2:
        return text[1:-1].replace("''", "'")
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(item) for item in _split_flow_items(inner)]
    if text.startswith("{") and text.endswith("}"):
        inner = text[1:-1].strip()
        if not inner:
            return {}
        obj: dict[str, Any] = {}
        for item in _split_flow_items(inner):
            m = _KEY_VAL_RE.match(item)
            if m:
                k = str(_parse_scalar(m.group(1)))
                obj[k] = _parse_scalar(m.group(2) or "")
        return obj
    if _INT_RE.match(text):
        try:
            return int(text)
        except ValueError:
            return text
    if _FLOAT_RE.match(text):
        try:
            return float(text)
        except ValueError:
            return text
    return text


def _collect_block_scalar(
    lines: list[tuple[int, str]], idx: int, base_indent: int, folded: bool
) -> tuple[str, int]:
    chunks: list[str] = []
    block_indent: int | None = None
    while idx < len(lines):
        indent, content = lines[idx]
        if content == "":
            chunks.append("")
            idx += 1
            continue
        if indent <= base_indent:
            break
        if block_indent is None:
            block_indent = indent
        pad = max(0, indent - block_indent)
        chunks.append((" " * pad) + content)
        idx += 1
    while chunks and chunks[-1] == "":
        chunks.pop()
    return (" ".join(chunks) if folded else "\n".join(chunks)), idx


def _parse_block(lines: list[tuple[int, str]], idx: int, min_indent: int) -> tuple[Any, int]:
    while idx < len(lines) and lines[idx][1] == "":
        idx += 1
    if idx >= len(lines):
        return None, idx
    indent, text = lines[idx]
    if indent < min_indent:
        return None, idx
    if text == "-" or text.startswith("- "):
        return _parse_seq(lines, idx, indent)
    return _parse_map(lines, idx, indent)


def _parse_seq(lines: list[tuple[int, str]], idx: int, seq_indent: int) -> tuple[list[Any], int]:
    items: list[Any] = []
    while idx < len(lines):
        indent, text = lines[idx]
        if text == "":
            idx += 1
            continue
        if indent < seq_indent:
            break
        if indent > seq_indent or not (text == "-" or text.startswith("- ")):
            break

        rest = "" if text == "-" else text[2:].lstrip()
        idx += 1
        if not rest:
            val, idx = _parse_block(lines, idx, seq_indent + 1)
            items.append(val)
            continue

        if rest in {"|", "|-", "|+", ">", ">-", ">+"}:
            val, idx = _collect_block_scalar(lines, idx, seq_indent, folded=rest.startswith(">"))
            items.append(val)
            continue

        m = _KEY_VAL_RE.match(rest)
        if m:
            key = str(_parse_scalar(m.group(1)))
            raw_val = (m.group(2) or "").strip()
            entry: dict[str, Any] = {}
            if not raw_val:
                val, idx = _parse_block(lines, idx, seq_indent + 1)
                entry[key] = val
            elif raw_val in {"|", "|-", "|+", ">", ">-", ">+"}:
                val, idx = _collect_block_scalar(lines, idx, seq_indent + 1, folded=raw_val.startswith(">"))
                entry[key] = val
            else:
                entry[key] = _parse_scalar(raw_val)

            # Parse continuation keys belonging to the same sequence mapping item.
            next_idx = idx
            while next_idx < len(lines) and lines[next_idx][1] == "":
                next_idx += 1
            if next_idx < len(lines) and lines[next_idx][0] > seq_indent:
                child_indent = lines[next_idx][0]
                if not (lines[next_idx][1] == "-" or lines[next_idx][1].startswith("- ")):
                    extra, idx = _parse_map(lines, next_idx, child_indent)
                    entry.update(extra)
            items.append(entry)
            continue

        items.append(_parse_scalar(rest))
    return items, idx


def _parse_map(lines: list[tuple[int, str]], idx: int, map_indent: int) -> tuple[dict[str, Any], int]:
    mapping: dict[str, Any] = {}
    while idx < len(lines):
        indent, text = lines[idx]
        if text == "":
            idx += 1
            continue
        if indent < map_indent:
            break
        if indent > map_indent:
            # Unexpected over-indented line; skip gracefully.
            idx += 1
            continue
        if text == "-" or text.startswith("- "):
            break

        m = _KEY_VAL_RE.match(text)
        if not m:
            idx += 1
            continue
        key = str(_parse_scalar(m.group(1)))
        raw_val = (m.group(2) or "").strip()
        idx += 1
        if not raw_val:
            next_idx = idx
            while next_idx < len(lines) and lines[next_idx][1] == "":
                next_idx += 1
            if next_idx < len(lines) and (
                lines[next_idx][0] > map_indent
                or (
                    lines[next_idx][0] == map_indent
                    and (lines[next_idx][1] == "-" or lines[next_idx][1].startswith("- "))
                )
            ):
                child_min = lines[next_idx][0]
                val, idx = _parse_block(lines, next_idx, child_min)
                mapping[key] = val
            else:
                mapping[key] = None
        elif raw_val in {"|", "|-", "|+", ">", ">-", ">+"}:
            val, idx = _collect_block_scalar(lines, idx, map_indent, folded=raw_val.startswith(">"))
            mapping[key] = val
        else:
            mapping[key] = _parse_scalar(raw_val)
    return mapping, idx


def parse_cordis_yaml(raw: str) -> Any:
    """Parse a subset of YAML sufficient for Cordis ``cordis.patch.yml`` files."""
    prepared: list[tuple[int, str]] = []
    for raw_line in raw.splitlines():
        expanded = raw_line.replace("\t", "  ")
        stripped = _strip_comment(expanded)
        content = stripped.lstrip(" ")
        if not content:
            prepared.append((0, ""))
            continue
        if content in {"---", "..."}:
            continue
        indent = len(stripped) - len(content)
        prepared.append((indent, content))
    parsed, _ = _parse_block(prepared, 0, 0)
    return parsed


def load_cordis_patch(file_path: Path | str) -> list[dict[str, Any]]:
    path = Path(file_path)
    if not path.is_file():
        return []
    try:
        raw = path.read_text(encoding="utf-8")
        parsed = parse_cordis_yaml(raw)
        return [e for e in parsed if isinstance(e, dict)] if isinstance(parsed, list) else []
    except OSError:
        return []


def _yaml_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    if not text:
        return "''"
    lowered = text.lower()
    if (
        lowered in {"true", "false", "null", "yes", "no", "on", "off", "~"}
        or _INT_RE.match(text)
        or _FLOAT_RE.match(text)
        or not _SAFE_PLAIN_STR_RE.match(text)
        or ": " in text
        or text.endswith(":")
    ):
        escaped = (
            text.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", "\\n")
            .replace("\r", "\\r")
            .replace("\t", "\\t")
        )
        return f'"{escaped}"'
    return text


def _yaml_key(key: Any) -> str:
    s = str(key)
    if re.match(r"^[A-Za-z0-9_.-]+$", s) and s.lower() not in {"true", "false", "null", "yes", "no"}:
        return s
    return _yaml_scalar(s)


def _dump_node(obj: Any, indent: int) -> list[str]:
    pad = " " * indent
    if isinstance(obj, dict):
        if not obj:
            return [f"{pad}{{}}"]
        lines: list[str] = []
        for k, v in obj.items():
            key_str = _yaml_key(k)
            if isinstance(v, dict) and v:
                lines.append(f"{pad}{key_str}:")
                lines.extend(_dump_node(v, indent + 2))
            elif isinstance(v, list) and v:
                lines.append(f"{pad}{key_str}:")
                lines.extend(_dump_node(v, indent + 2))
            elif isinstance(v, dict):
                lines.append(f"{pad}{key_str}: {{}}")
            elif isinstance(v, list):
                lines.append(f"{pad}{key_str}: []")
            else:
                lines.append(f"{pad}{key_str}: {_yaml_scalar(v)}")
        return lines
    if isinstance(obj, list):
        if not obj:
            return [f"{pad}[]"]
        lines = []
        for item in obj:
            if isinstance(item, dict) and item:
                sub = _dump_node(item, indent + 2)
                first = sub[0].lstrip(" ")
                lines.append(f"{pad}- {first}")
                lines.extend(sub[1:])
            elif isinstance(item, list) and item:
                lines.append(f"{pad}-")
                lines.extend(_dump_node(item, indent + 2))
            elif isinstance(item, dict):
                lines.append(f"{pad}- {{}}")
            elif isinstance(item, list):
                lines.append(f"{pad}- []")
            else:
                lines.append(f"{pad}- {_yaml_scalar(item)}")
        return lines
    return [f"{pad}{_yaml_scalar(obj)}"]


def dump_yaml(obj: Any) -> str:
    return "\n".join(_dump_node(obj, 0)) + "\n"


def discover_models(
    dsh_home: Path | str | None = None,
    *,
    board_home: Path | str | None = None,
    overlay_path: Path | str | None = None,
) -> dict[str, Any]:
    """Scan ``$DSH_HOME/profiles/{web,headless}/cordis.patch.yml`` for models/providers.

    Headless entries take precedence over web entries. ``providerConfigs`` is for
    internal patch generation only — call :func:`public_models_view` before printing
    or returning over CLI/JSON so credentials are never exposed.

    When ``board_home`` or ``overlay_path`` is given, the board's
    ``provider_models.json`` overlay is merged over the profile catalog
    (overlay providers win per provider id).
    """
    home = Path(dsh_home) if dsh_home is not None else default_dsh_home()
    models_map: dict[str, dict[str, Any]] = {}
    provider_configs: dict[str, dict[str, Any]] = {}
    default_model: dict[str, Any] | None = None
    profiles_scanned: list[str] = []

    for profile in ("web", "headless"):
        patch_path = home / "profiles" / profile / "cordis.patch.yml"
        if not patch_path.is_file():
            continue
        profiles_scanned.append(profile)
        entries = load_cordis_patch(patch_path)

        for entry in entries:
            entry_id = entry.get("id")
            cfg = entry.get("config")
            if not isinstance(cfg, dict):
                continue

            if entry_id == "agent-default-model":
                provider = cfg.get("provider")
                model = cfg.get("model")
                effort = cfg.get("reasoningEffort")
                if (profile == "headless" or default_model is None) and provider and model:
                    spec = f"{provider}/{model}" + (f":{effort}" if effort else "")
                    default_model = {
                        "provider": str(provider),
                        "model": str(model),
                        **({"reasoningEffort": str(effort)} if effort else {}),
                        "spec": spec,
                        "profile": profile,
                    }

            if entry_id == "llm-deepseek" and isinstance(cfg.get("models"), list):
                provider_configs["deepseek-official"] = {
                    "kind": "llm-deepseek",
                    "config": cfg,
                    "sourceProfile": profile,
                }
                for m in cfg["models"]:
                    if not isinstance(m, dict) or not m.get("id"):
                        continue
                    key = f"deepseek-official/{m['id']}"
                    models_map[key] = {
                        "id": key,
                        "provider": "deepseek-official",
                        "model": str(m["id"]),
                        "name": str(m.get("name") or m["id"]),
                        "contextWindow": m.get("contextWindow", cfg.get("defaultContextWindow")),
                        "maxTokens": m.get("maxTokens", cfg.get("maxTokens")),
                        "efforts": ["off", "low", "high", "max"],
                        "sourceProfile": profile,
                    }

            if entry_id == "llm-pi-ai" and isinstance(cfg.get("providers"), dict):
                for provider_name, p_cfg in cfg["providers"].items():
                    if not isinstance(p_cfg, dict):
                        continue
                    provider_configs[str(provider_name)] = {
                        "kind": "llm-pi-ai",
                        "config": p_cfg,
                        "sourceProfile": profile,
                    }
                    models_list = p_cfg.get("models")
                    if not isinstance(models_list, list):
                        continue
                    for m in models_list:
                        if not isinstance(m, dict) or not m.get("id"):
                            continue
                        key = f"{provider_name}/{m['id']}"
                        efforts_obj = m.get("reasoningEfforts")
                        efforts = (
                            list(efforts_obj.keys())
                            if isinstance(efforts_obj, dict)
                            else []
                        )
                        models_map[key] = {
                            "id": key,
                            "provider": str(provider_name),
                            "model": str(m["id"]),
                            "name": str(m.get("name") or m["id"]),
                            "contextWindow": m.get("contextWindow"),
                            "maxTokens": m.get("maxTokens"),
                            "efforts": efforts,
                            **({"input": [str(x) for x in m["input"]]} if isinstance(m.get("input"), list) else {}),
                            "sourceProfile": profile,
                        }

            # Custom adapter bundles with inline provider + models list
            if (
                entry_id != "llm-deepseek"
                and cfg.get("provider")
                and isinstance(cfg.get("models"), list)
            ):
                provider_name = str(cfg["provider"])
                for m in cfg["models"]:
                    if not isinstance(m, dict) or not m.get("id"):
                        continue
                    key = f"{provider_name}/{m['id']}"
                    efforts_obj = m.get("reasoningEfforts")
                    efforts = (
                        list(efforts_obj.keys())
                        if isinstance(efforts_obj, dict)
                        else []
                    )
                    models_map[key] = {
                        "id": key,
                        "provider": provider_name,
                        "model": str(m["id"]),
                        "name": str(m.get("name") or m["id"]),
                        "contextWindow": m.get("contextWindow"),
                        "maxTokens": m.get("maxTokens"),
                        "efforts": efforts,
                        **({"input": [str(x) for x in m["input"]]} if isinstance(m.get("input"), list) else {}),
                        "sourceProfile": profile,
                    }

    catalog = {
        "dshHome": str(home),
        "profilesScanned": profiles_scanned,
        "defaultModel": default_model,
        "models": list(models_map.values()),
        "providerConfigs": provider_configs,
        "overlayProviderIds": [],
    }
    if board_home is not None or overlay_path is not None:
        overlay = load_provider_overlay(path=overlay_path, board_home=board_home)
        catalog = merge_overlay_catalog(catalog, overlay)
    return catalog


def public_models_view(catalog: dict[str, Any]) -> dict[str, Any]:
    """Strip internal providerConfigs (which may contain credentials) before output."""
    overlay_ids = set(catalog.get("overlayProviderIds") or [])
    providers: list[dict[str, Any]] = []
    provider_configs = catalog.get("providerConfigs")
    if isinstance(provider_configs, dict):
        for pname in sorted(provider_configs):
            entry = provider_configs[pname]
            if not isinstance(entry, dict):
                continue
            cfg = entry.get("config") if isinstance(entry.get("config"), dict) else {}
            prov: dict[str, Any] = {
                "name": str(pname),
                "source": "overlay" if pname in overlay_ids else "profile",
            }
            display = cfg.get("displayName") or cfg.get("display_name") or pname
            if isinstance(display, str) and display:
                prov["displayName"] = display
            api = cfg.get("api")
            prov["api"] = api if isinstance(api, str) and api else KNOWN_PROVIDER_APIS[0]
            base_url = _public_url(cfg.get("baseURL") or cfg.get("base_url"))
            if base_url:
                prov["baseURL"] = base_url
            api_key_env = cfg.get("apiKeyEnv") or cfg.get("api_key_env")
            if isinstance(api_key_env, str) and api_key_env:
                prov["apiKeyEnv"] = api_key_env
            reasoning = cfg.get("reasoning")
            if isinstance(reasoning, str) and reasoning:
                prov["reasoning"] = reasoning
            prov_models: list[dict[str, Any]] = []
            for item in cfg.get("models") or []:
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                efforts_obj = item.get("reasoningEfforts")
                if isinstance(efforts_obj, dict):
                    efforts = [str(key) for key in efforts_obj.keys()]
                elif isinstance(item.get("efforts"), list):
                    efforts = [str(value) for value in item["efforts"]]
                else:
                    efforts = []
                model_view: dict[str, Any] = {
                    "id": str(item["id"]),
                    "name": str(item.get("name") or item["id"]),
                    "efforts": efforts,
                }
                if item.get("contextWindow") is not None:
                    model_view["contextWindow"] = item.get("contextWindow")
                if item.get("maxTokens") is not None:
                    model_view["maxTokens"] = item.get("maxTokens")
                if isinstance(item.get("input"), list):
                    model_view["input"] = [str(x) for x in item["input"]]
                prov_models.append(model_view)
            prov["models"] = prov_models
            providers.append(prov)
    public_models: list[dict[str, Any]] = []
    for model in catalog.get("models") or []:
        if not isinstance(model, dict):
            continue
        view: dict[str, Any] = {}
        for key in (
            "id",
            "provider",
            "model",
            "name",
            "contextWindow",
            "maxTokens",
            "sourceProfile",
            "source",
            "input",
        ):
            if key in model:
                view[key] = model[key]
        efforts = model.get("efforts")
        view["efforts"] = (
            [str(value) for value in efforts] if isinstance(efforts, list) else []
        )
        public_models.append(view)
    return {
        "dshHome": catalog.get("dshHome"),
        "profilesScanned": list(catalog.get("profilesScanned") or []),
        "defaultModel": catalog.get("defaultModel"),
        "providers": providers,
        "models": public_models,
        "overlayProviderIds": sorted(overlay_ids),
    }


def parse_model_spec(spec: str | None, default_provider: str = "opencode-go") -> dict[str, str] | None:
    if not spec or not isinstance(spec, str):
        return None
    rest = spec.strip()
    if not rest:
        return None

    effort: str | None = None
    colon_idx = rest.rfind(":")
    if colon_idx > 0 and "/" not in rest[colon_idx + 1 :]:
        effort = rest[colon_idx + 1 :].strip()
        rest = rest[:colon_idx].strip()

    provider = default_provider
    model = rest
    slash_idx = rest.find("/")
    if slash_idx > 0:
        provider = rest[:slash_idx].strip()
        model = rest[slash_idx + 1 :].strip()

    if not provider or not model:
        raise ValueError(f'Invalid model spec "{spec}". Expected provider/model[:effort].')

    resolved: dict[str, str] = {"provider": provider, "model": model}
    if effort:
        resolved["reasoningEffort"] = effort
    return resolved


# ---------------------------------------------------------------------------
# Provider/model overlay ($SWARM_BOARD_HOME/provider_models.json)
# ---------------------------------------------------------------------------


def _default_board_home() -> Path:
    env_home = os.environ.get("SWARM_BOARD_HOME")
    if env_home:
        return Path(env_home).expanduser().resolve()
    return Path(__file__).resolve().parents[2] / "tmp" / "swarm"


def provider_overlay_path(
    board_home: Path | str | None = None,
    *,
    path: Path | str | None = None,
) -> Path:
    """Resolve ``provider_models.json`` under the board home (or an explicit path)."""
    if path is not None:
        return Path(path).expanduser()
    base = Path(board_home).expanduser() if board_home is not None else _default_board_home()
    return base / OVERLAY_FILENAME


def _reject_unknown_fields(
    cfg: dict[str, Any],
    allowed: frozenset[str],
    context: str,
) -> None:
    for key in cfg:
        if key in allowed:
            continue
        lowered = str(key).lower()
        if any(hint in lowered for hint in _SECRET_KEY_HINTS):
            raise ValueError(
                f"{context}: field {key!r} is not allowed; store only apiKeyEnv references, "
                "never literal keys/headers"
            )
        raise ValueError(f"{context}: unsupported field {key!r}")


def _safe_overlay_url(value: Any, *, field: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if len(text) > 500 or any(ch.isspace() or ord(ch) < 32 for ch in text):
        raise ValueError(f"{field} must be a single-line URL of at most 500 chars")
    parts = urlsplit(text)
    if parts.username is not None or parts.password is not None:
        raise ValueError(f"{field} must not embed credentials; use apiKeyEnv")
    if parts.query or text.endswith("?") or "#" in text:
        raise ValueError(f"{field} must not include a query string or fragment")
    host = (parts.hostname or "").lower()
    if parts.scheme == "https" and host:
        pass
    elif parts.scheme == "http" and host in {"localhost", "127.0.0.1"}:
        pass
    else:
        raise ValueError(
            f"{field} must use https:// (http://localhost or http://127.0.0.1 allowed for local mocks)"
        )
    try:
        _ = parts.port
    except ValueError as exc:
        raise ValueError(f"{field} has an invalid port") from exc
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))[:500]


def _public_url(value: Any) -> str:
    """Sanitize a URL for public catalog responses (strip userinfo/credential query)."""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parts = urlsplit(text)
        netloc = parts.netloc
        if parts.username is not None or parts.password is not None:
            host = parts.hostname or ""
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            netloc = host + (f":{parts.port}" if parts.port is not None else "")
        query = "" if any(
            hint in parts.query.lower()
            for hint in ("key=", "token=", "secret=", "password=", "auth=")
        ) else parts.query
        return urlunsplit((parts.scheme, netloc, parts.path, query, ""))
    except ValueError:
        return text.split("?", 1)[0].split("#", 1)[0]


def _json_type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _suggest_name(value: Any, choices: tuple[str, ...] | list[str]) -> str | None:
    try:
        matches = difflib.get_close_matches(str(value), [str(c) for c in choices], n=1, cutoff=0.55)
    except Exception:
        return None
    return matches[0] if matches else None


def _field_error(
    path: str,
    code: str,
    message: str,
    *,
    hint: str | None = None,
    expected: Any = None,
    allowed: Any = None,
    example: Any = None,
    suggestion: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "path": path,
        "code": code,
        "message": message,
        "hint": hint if hint is not None else field_error_hint(path, message, code),
    }
    if expected is not None:
        out["expected"] = expected
    if allowed is not None:
        out["allowed"] = allowed
    if example is not None:
        out["example"] = example
    if suggestion is not None:
        out["suggestion"] = suggestion
    return out


def _strict_string(
    value: Any,
    path: str,
    label: str,
    errors: list[dict[str, Any]],
) -> str | None:
    if not isinstance(value, str):
        errors.append(
            _field_error(
                path,
                "invalid_type",
                f"must be a string (got {_json_type_name(value)})",
                hint="Use a JSON string; see `python3 tools/sf.py swarm models schema --json`.",
            )
        )
        return None
    return value


def _validate_url_value(
    value: Any,
    path: str,
    errors: list[dict[str, Any]],
) -> str | None:
    text = _strict_string(value, path, "baseURL", errors)
    if text is None:
        return None
    stripped = text.strip()
    if stripped == "":
        return ""
    if len(stripped) > 500 or any(ord(ch) < 32 or ord(ch) == 127 for ch in stripped):
        errors.append(
            _field_error(
                path,
                "url_scheme",
                "must be a single-line URL of at most 500 chars without control/NUL characters",
            )
        )
        return None
    try:
        parts = urlsplit(stripped)
    except ValueError:
        errors.append(_field_error(path, "url_scheme", "invalid URL"))
        return None
    if parts.username is not None or parts.password is not None:
        errors.append(
            _field_error(
                path,
                "url_credentials_or_query",
                "must not embed credentials; use apiKeyEnv",
            )
        )
        return None
    if parts.query or stripped.endswith("?") or "#" in stripped:
        errors.append(
            _field_error(
                path,
                "url_credentials_or_query",
                "must not include a query string or fragment",
            )
        )
        return None
    host = (parts.hostname or "").lower()
    if parts.scheme == "https" and host:
        pass
    elif parts.scheme == "http" and host in {"localhost", "127.0.0.1"}:
        pass
    else:
        errors.append(
            _field_error(
                path,
                "url_scheme",
                "must use https:// (http://localhost or http://127.0.0.1 allowed for local mocks)",
            )
        )
        return None
    try:
        _ = parts.port
    except ValueError:
        errors.append(_field_error(path, "url_scheme", "invalid port"))
        return None
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))[:500]


def _validate_efforts(
    raw: Any,
    path: str,
    errors: list[dict[str, Any]],
) -> list[str]:
    efforts: list[str] = []
    if raw is None:
        return efforts
    if isinstance(raw, dict):
        for key, value in raw.items():
            if not isinstance(key, str):
                errors.append(
                    _field_error(path, "bad_effort", "effort keys must be strings")
                )
                continue
            if value is not None and not isinstance(value, str):
                errors.append(
                    _field_error(
                        path,
                        "invalid_type",
                        f"efforts values must be strings or null (got {_json_type_name(value)})",
                    )
                )
                continue
            efforts.append(key)
    elif isinstance(raw, list):
        for item in raw:
            if not isinstance(item, str):
                errors.append(
                    _field_error(
                        path,
                        "invalid_type",
                        f"efforts entries must be strings (got {_json_type_name(item)})",
                    )
                )
                continue
            efforts.append(item)
    else:
        errors.append(
            _field_error(
                path,
                "invalid_type",
                f"efforts must be a list of strings or an object (got {_json_type_name(raw)})",
            )
        )
        return []
    if len(efforts) > 32:
        errors.append(
            _field_error(
                path,
                "cap_exceeded",
                "too many efforts (max 32)",
            )
        )
        return []
    cleaned: list[str] = []
    for effort in efforts:
        text = effort.strip()
        if not text or len(text) > 32 or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
            errors.append(
                _field_error(
                    path,
                    "bad_effort",
                    "effort must be a non-empty string <=32 chars",
                )
            )
            continue
        if text not in cleaned:
            cleaned.append(text)
    return cleaned


def _validate_overlay_model(
    provider_id: str,
    idx: int,
    item: Any,
    errors: list[dict[str, Any]],
) -> dict[str, Any]:
    base_path = f"providers.{provider_id}.models[{idx}]"
    if not isinstance(item, dict):
        errors.append(
            _field_error(base_path, "invalid_type", "model entry must be an object")
        )
        return {}
    for key in item:
        if key in _MODEL_ALLOWED_FIELDS:
            continue
        lowered = str(key).lower()
        if any(hint in lowered for hint in _SECRET_KEY_HINTS):
            errors.append(
                _field_error(
                    f"{base_path}.{key}",
                    "secret_field_forbidden",
                    "secret-bearing field not allowed; use apiKeyEnv reference",
                )
            )
        else:
            suggestion = _suggest_name(key, sorted(_MODEL_ALLOWED_FIELDS))
            errors.append(
                _field_error(
                    f"{base_path}.{key}",
                    "unknown_field",
                    f"unsupported field; allowed model fields: {', '.join(sorted(_MODEL_ALLOWED_FIELDS))}",
                    allowed=sorted(_MODEL_ALLOWED_FIELDS),
                    suggestion=suggestion,
                )
            )
    entry: dict[str, Any] = {}
    raw_id = item.get("id")
    if not isinstance(raw_id, str):
        errors.append(
            _field_error(
                f"{base_path}.id",
                "invalid_type" if raw_id is not None else "invalid_id",
                f"id is required and must be a string (got {_json_type_name(raw_id)})"
                if raw_id is not None
                else "id is required (1-128 chars, no whitespace/control/colon)",
                expected="string id 1..128 chars, no ':'/whitespace",
                example="my-model",
            )
        )
        mid = ""
    else:
        mid = raw_id.strip()
        if not mid or not _MODEL_ID_RE.match(mid) or ".." in mid or ":" in mid:
            errors.append(
                _field_error(
                    f"{base_path}.id",
                    "invalid_id",
                    "id is required (1-128 chars, no whitespace/control/colon)",
                    expected="1-128 chars, no whitespace/control/NUL/':' (slashes allowed)",
                    example="org/model-a",
                )
            )
            mid = ""
    if mid:
        entry["id"] = mid
    if "name" in item:
        raw_name = _strict_string(item.get("name"), f"{base_path}.name", "name", errors)
        if raw_name is not None:
            name = raw_name.strip()
            if not name or len(name) > 120 or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
                errors.append(
                    _field_error(
                        f"{base_path}.name",
                        "invalid_type",
                        "name must be a single-line string <=120 chars",
                    )
                )
            else:
                entry["name"] = name
    if "name" not in item and mid:
        entry["name"] = mid
    for int_field in ("contextWindow", "maxTokens"):
        val = item.get(int_field)
        if val is None or val == "":
            continue
        if (
            isinstance(val, bool)
            or not isinstance(val, (int, float))
            or int(val) != val
            or val <= 0
            or val > 10**9
        ):
            errors.append(
                _field_error(
                    f"{base_path}.{int_field}",
                    "invalid_type",
                    "must be a positive integer <= 1e9",
                    expected="positive integer",
                    example=128000,
                )
            )
        else:
            entry[int_field] = int(val)
    if "input" in item:
        raw_input = item.get("input")
        if raw_input is None:
            pass
        elif not isinstance(raw_input, list):
            errors.append(
                _field_error(
                    f"{base_path}.input",
                    "invalid_type",
                    "input must be a list of modalities (e.g. [\"text\", \"image\"])",
                    allowed=["text", "image"],
                    example=["text", "image"],
                )
            )
        else:
            modalities: list[str] = []
            bad = False
            for value in raw_input:
                if not isinstance(value, str) or not value.strip():
                    errors.append(
                        _field_error(
                            f"{base_path}.input",
                            "invalid_type",
                            "input entries must be non-empty strings (allowed: text, image)",
                            allowed=["text", "image"],
                            example=["text", "image"],
                        )
                    )
                    bad = True
                    continue
                mod = value.strip().lower()
                if mod not in {"text", "image"}:
                    errors.append(
                        _field_error(
                            f"{base_path}.input",
                            "invalid_value",
                            f"unsupported input modality {value.strip()!r}; allowed values are text, image",
                            allowed=["text", "image"],
                            suggestion="text" if "text" in mod else "image",
                        )
                    )
                    bad = True
                elif mod in modalities:
                    errors.append(
                        _field_error(
                            f"{base_path}.input",
                            "invalid_value",
                            f"duplicate input modality {mod!r}",
                            allowed=["text", "image"],
                        )
                    )
                    bad = True
                else:
                    modalities.append(mod)
            if not bad and modalities:
                entry["input"] = modalities
    efforts_raw = item.get("efforts", item.get("reasoningEfforts"))
    if "efforts" in item and "reasoningEfforts" in item and item.get("efforts") != item.get("reasoningEfforts"):
        # Accept either spelling; list form takes precedence, still validate both.
        _validate_efforts(item.get("reasoningEfforts"), f"{base_path}.efforts", errors)
    efforts = _validate_efforts(efforts_raw, f"{base_path}.efforts", errors)
    entry["efforts"] = efforts
    return entry


def _validate_overlay_provider(
    provider_id: str,
    cfg: Any,
    errors: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    base_path = f"providers.{provider_id}"
    if not _PROVIDER_NAME_RE.match(provider_id) or ".." in provider_id:
        errors.append(
            _field_error(
                base_path,
                "invalid_id",
                "invalid provider id (letters/digits/._-; max 64; no '..')",
                expected=PROVIDER_ID_PATTERN,
                example="my-provider",
            )
        )
        return {}
    if not isinstance(cfg, dict):
        errors.append(
            _field_error(base_path, "invalid_type", "provider config must be an object")
        )
        return {}
    for key in cfg:
        if key in _PROVIDER_ALLOWED_FIELDS:
            continue
        lowered = str(key).lower()
        if any(hint in lowered for hint in _SECRET_KEY_HINTS):
            errors.append(
                _field_error(
                    f"{base_path}.{key}",
                    "secret_field_forbidden",
                    "secret-bearing field not allowed; use apiKeyEnv reference",
                )
            )
        else:
            suggestion = _suggest_name(key, sorted(_PROVIDER_ALLOWED_FIELDS))
            errors.append(
                _field_error(
                    f"{base_path}.{key}",
                    "unknown_field",
                    f"unsupported field; allowed provider fields: {', '.join(sorted(_PROVIDER_ALLOWED_FIELDS))}",
                    allowed=sorted(_PROVIDER_ALLOWED_FIELDS),
                    suggestion=suggestion,
                )
            )
    out: dict[str, Any] = {}
    if "displayName" in cfg:
        raw_display = _strict_string(cfg.get("displayName"), f"{base_path}.displayName", "displayName", errors)
        if raw_display is not None:
            display = raw_display.strip()
            if len(display) > 120 or any(ord(ch) < 32 or ord(ch) == 127 for ch in display):
                errors.append(
                    _field_error(
                        f"{base_path}.displayName",
                        "invalid_type",
                        "displayName must be a single-line string <=120 chars",
                    )
                )
            elif display:
                out["displayName"] = display
    api_value: str | None = "openai-completions"
    if "api" in cfg:
        raw_api = cfg.get("api")
        if not isinstance(raw_api, str):
            errors.append(
                _field_error(
                    f"{base_path}.api",
                    "invalid_type",
                    f"api must be a string (got {_json_type_name(raw_api)})",
                    allowed=list(KNOWN_PROVIDER_APIS),
                    example="openai-completions",
                )
            )
            api_value = None
        else:
            api_text = raw_api.strip()
            if api_text == "":
                api_value = "openai-completions"
            elif api_text not in KNOWN_PROVIDER_APIS:
                errors.append(
                    _field_error(
                        f"{base_path}.api",
                        "api_unsupported",
                        "unsupported provider api; only openai-completions is supported",
                        hint=(
                            "Only OpenAI-compatible chat completions is supported; omit api or set "
                            "openai-completions, and point baseURL at any OpenAI-compatible endpoint "
                            "(e.g. https://api.fireworks.ai/inference/v1 or "
                            "https://bananaback.cloud.run/b/marin/v1)."
                        ),
                        allowed=list(KNOWN_PROVIDER_APIS),
                        example="openai-completions",
                        suggestion="openai-completions",
                    )
                )
                api_value = None
            else:
                api_value = api_text
    if api_value is not None:
        out["api"] = api_value
    if "baseURL" in cfg:
        url = _validate_url_value(cfg.get("baseURL"), f"{base_path}.baseURL", errors)
        if url:
            out["baseURL"] = url
    if "apiKeyEnv" in cfg:
        raw_env = cfg.get("apiKeyEnv")
        if not isinstance(raw_env, str):
            errors.append(
                _field_error(
                    f"{base_path}.apiKeyEnv",
                    "invalid_type",
                    f"apiKeyEnv must be a string (got {_json_type_name(raw_env)})",
                    hint="Use a JSON string for apiKeyEnv (the NAME of an environment variable).",
                    expected=API_KEY_ENV_PATTERN,
                    example="MY_PROVIDER_API_KEY",
                )
            )
        else:
            env_name = raw_env.strip()
            if not env_name:
                errors.append(
                    _field_error(
                        f"{base_path}.apiKeyEnv",
                        "invalid_api_key_env",
                        "apiKeyEnv must be an environment variable NAME; omit apiKeyEnv for keyless providers",
                        hint=(
                            "omit apiKeyEnv for keyless providers or use an env NAME like "
                            "MY_PROVIDER_API_KEY; never paste the key."
                        ),
                        expected=API_KEY_ENV_PATTERN,
                        example="MY_PROVIDER_API_KEY",
                    )
                )
            elif len(env_name) > 128 or not _ENV_VAR_RE.match(env_name):
                errors.append(
                    _field_error(
                        f"{base_path}.apiKeyEnv",
                        "invalid_api_key_env",
                        "apiKeyEnv must be an environment variable NAME (letters/digits/_), not a literal key",
                        expected=API_KEY_ENV_PATTERN,
                        example="MY_PROVIDER_API_KEY",
                    )
                )
            else:
                out["apiKeyEnv"] = env_name
    if "reasoning" in cfg:
        raw_reasoning = _strict_string(cfg.get("reasoning"), f"{base_path}.reasoning", "reasoning", errors)
        if raw_reasoning is not None:
            reasoning = raw_reasoning.strip()
            if len(reasoning) > 32 or any(ord(ch) < 32 or ord(ch) == 127 for ch in reasoning):
                errors.append(
                    _field_error(
                        f"{base_path}.reasoning",
                        "invalid_type",
                        "reasoning must be a short string <=32 chars",
                    )
                )
            elif reasoning:
                out["reasoning"] = reasoning
    raw_models = cfg.get("models")
    if not isinstance(raw_models, list) or not raw_models:
        errors.append(
            _field_error(
                f"{base_path}.models",
                "invalid_type",
                "models must be a non-empty list",
                expected="array of 1..128 model objects",
                example=[{"id": "my-model", "name": "My Model"}],
            )
        )
        raw_models = []
    elif len(raw_models) > 128:
        errors.append(
            _field_error(
                f"{base_path}.models",
                "cap_exceeded",
                "too many models (max 128)",
            )
        )
        raw_models = raw_models[:128]
    models: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_models):
        model = _validate_overlay_model(provider_id, idx, item, errors)
        mid = str(model.get("id") or "")
        if mid and mid in seen_ids:
            errors.append(
                _field_error(
                    f"{base_path}.models[{idx}].id",
                    "duplicate_model_id",
                    "duplicate model id",
                )
            )
            continue
        if mid:
            seen_ids.add(mid)
        if model:
            models.append(model)
    out["models"] = models
    env_name = out.get("apiKeyEnv")
    if isinstance(env_name, str) and env is not None and env_name not in env:
        warnings.append(
            {
                "code": "api_key_env_unset",
                "path": f"{base_path}.apiKeyEnv",
                "message": (
                    f"Environment variable {env_name} is not set in the current process environment; "
                    "set it before switching workers to this provider."
                ),
                "suggestion": (
                    f"Export {env_name} in the watcher/CLI environment (or choose an existing apiKeyEnv name)."
                ),
            }
        )
    return out


def _validate_overlay_default_model(
    raw: Any,
    errors: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        errors.append(
            _field_error("defaultModel", "invalid_type", "defaultModel must be an object or null")
        )
        return None
    for key in raw:
        if key not in {"provider", "model", "reasoningEffort"}:
            lowered = str(key).lower()
            if any(hint in lowered for hint in _SECRET_KEY_HINTS):
                errors.append(
                    _field_error(
                        f"defaultModel.{key}",
                        "secret_field_forbidden",
                        "secret-bearing field not allowed",
                    )
                )
            else:
                allowed = ["provider", "model", "reasoningEffort"]
                errors.append(
                    _field_error(
                        f"defaultModel.{key}",
                        "unknown_field",
                        f"unsupported field; allowed defaultModel fields: {', '.join(allowed)}",
                        allowed=allowed,
                        suggestion=_suggest_name(key, allowed),
                    )
                )
    provider_raw = raw.get("provider")
    provider = _strict_string(provider_raw, "defaultModel.provider", "provider", errors)
    if provider is not None:
        provider = provider.strip()
        if not _PROVIDER_NAME_RE.match(provider) or ".." in provider:
            errors.append(
                _field_error(
                    "defaultModel.provider",
                    "invalid_id",
                    "invalid provider id",
                    expected=PROVIDER_ID_PATTERN,
                    example="my-provider",
                )
            )
            provider = None
    model_raw = raw.get("model")
    model = _strict_string(model_raw, "defaultModel.model", "model", errors)
    if model is not None:
        model = model.strip()
        if not model or not _MODEL_ID_RE.match(model) or ".." in model or ":" in model:
            errors.append(
                _field_error(
                    "defaultModel.model",
                    "invalid_id",
                    "invalid model id",
                    expected=MODEL_ID_RULE,
                    example="my-model",
                )
            )
            model = None
    out: dict[str, Any] = {}
    if provider:
        out["provider"] = provider
    if model:
        out["model"] = model
    if "reasoningEffort" in raw and raw.get("reasoningEffort") is not None:
        raw_effort = raw.get("reasoningEffort")
        if not isinstance(raw_effort, str):
            errors.append(
                _field_error(
                    "defaultModel.reasoningEffort",
                    "invalid_type",
                    f"reasoningEffort must be a string (got {_json_type_name(raw_effort)})",
                    example="high",
                )
            )
        else:
            effort = raw_effort.strip()
            if effort:
                if len(effort) > 32 or any(ord(ch) < 32 or ord(ch) == 127 for ch in effort):
                    errors.append(
                        _field_error(
                            "defaultModel.reasoningEffort",
                            "bad_effort",
                            "reasoningEffort must be a short string <=32 chars",
                        )
                    )
                else:
                    out["reasoningEffort"] = effort
    return out


def validate_provider_overlay_document(
    raw: Any,
    *,
    env: Mapping[str, str] | None = None,
    catalog: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Single shared strict validator for overlay documents (HTTP + CLI + manager).

    Returns ``{ok, valid, normalized, fieldErrors, warnings, providerCount,
    modelCount, defaultModel}``. Never mutates files or echoes rejected secret
    values.
    """
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    if raw is None:
        raw = {"providers": {}}
    if not isinstance(raw, dict):
        errors.append(_field_error("", "invalid_type", "body must be a JSON object"))
        return {
            "ok": False,
            "valid": False,
            "normalized": None,
            "fieldErrors": errors,
            "warnings": warnings,
            "providerCount": 0,
            "modelCount": 0,
            "defaultModel": None,
        }
    for key in raw:
        if key in {"version", "defaultModel", "providers"}:
            continue
        if key == "action":
            # Allow the validate/config route envelopes to pass through directly.
            if raw.get("action") in {"validate", "save"}:
                continue
            errors.append(
                _field_error(
                    "action",
                    "bad_action",
                    "action must be validate or save for document validation",
                    allowed=["validate", "save"],
                )
            )
            continue
        lowered = str(key).lower()
        if any(hint in lowered for hint in _SECRET_KEY_HINTS):
            errors.append(
                _field_error(
                    str(key),
                    "secret_field_forbidden",
                    "secret-bearing field not allowed; store only apiKeyEnv references",
                )
            )
        else:
            allowed = ["version", "defaultModel", "providers"]
            errors.append(
                _field_error(
                    str(key),
                    "unknown_field",
                    f"unsupported top-level field; allowed: {', '.join(allowed)}",
                    allowed=allowed,
                    suggestion=_suggest_name(key, allowed),
                )
            )
    if "version" in raw and raw.get("version") != OVERLAY_VERSION:
        errors.append(
            _field_error("version", "invalid_type", "version must be 1", example=1)
        )
    if "providers" not in raw:
        errors.append(
            _field_error(
                "providers",
                "missing_field",
                "providers is required (object keyed by provider id)",
                expected="object",
                example={},
            )
        )
        providers_raw: Any = {}
    else:
        providers_raw = raw.get("providers")
    if not isinstance(providers_raw, dict):
        errors.append(
            _field_error(
                "providers",
                "invalid_type",
                "providers must be an object keyed by provider id",
            )
        )
        providers_raw = {}
    if len(providers_raw) > 64:
        errors.append(
            _field_error("providers", "cap_exceeded", "too many providers (max 64)")
        )
        providers_raw = dict(list(providers_raw.items())[:64])
    providers: dict[str, Any] = {}
    for pid, cfg in providers_raw.items():
        pname = str(pid or "").strip()
        provider = _validate_overlay_provider(pname, cfg, errors, warnings, env=env)
        if provider:
            providers[pname] = provider
    default_model = _validate_overlay_default_model(raw.get("defaultModel"), errors)
    if default_model is not None and isinstance(catalog, Mapping):
        models = catalog.get("models") if isinstance(catalog.get("models"), list) else []
        provider_models: dict[str, list[dict[str, Any]]] = {}
        for item in models:
            if not isinstance(item, dict):
                continue
            p = str(item.get("provider") or "")
            if p:
                provider_models.setdefault(p, []).append(item)
        # defaultModel may reference a provider/model declared in the same
        # overlay document being validated (not only the profile catalog).
        for p, cfg in providers.items():
            for item in cfg.get("models") or []:
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                provider_models.setdefault(str(p), []).append(
                    {
                        "provider": str(p),
                        "model": str(item.get("id")),
                        "id": f"{p}/{item.get('id')}",
                        "efforts": list(item.get("efforts") or []),
                    }
                )
        dm_provider = str(default_model.get("provider") or "")
        dm_model = str(default_model.get("model") or "")
        if dm_provider and dm_model:
            available_providers = sorted(set(provider_models) | set(providers))
            if dm_provider not in available_providers:
                errors.append(
                    _field_error(
                        "defaultModel.provider",
                        "unknown_provider",
                        "unknown provider in merged catalog",
                        allowed=available_providers,
                        suggestion=_suggest_name(dm_provider, available_providers),
                    )
                )
            else:
                candidates = provider_models.get(dm_provider, [])
                matched = next(
                    (m for m in candidates if str(m.get("model") or m.get("id")) == dm_model),
                    None,
                )
                if matched is None:
                    available_models = [
                        f"{dm_provider}/{m.get('model') or m.get('id')}" for m in candidates
                    ]
                    errors.append(
                        _field_error(
                            "defaultModel.model",
                            "unknown_model",
                            "unknown default model in merged catalog",
                            allowed=available_models,
                            suggestion=_suggest_name(f"{dm_provider}/{dm_model}", available_models),
                        )
                    )
                else:
                    efforts = [str(e) for e in (matched.get("efforts") or [])]
                    effort = default_model.get("reasoningEffort")
                    if effort and efforts and str(effort) not in efforts:
                        errors.append(
                            _field_error(
                                "defaultModel.reasoningEffort",
                                "bad_effort",
                                "unsupported reasoning effort for default model",
                                allowed=efforts,
                                suggestion=_suggest_name(str(effort), efforts),
                            )
                        )
    ok = len(errors) == 0
    normalized = (
        {
            "version": OVERLAY_VERSION,
            "defaultModel": default_model,
            "providers": providers,
        }
        if ok
        else None
    )
    return {
        "ok": ok,
        "valid": ok,
        "normalized": normalized,
        "fieldErrors": errors,
        "warnings": warnings,
        "providerCount": len(providers),
        "modelCount": sum(len(p.get("models") or []) for p in providers.values()),
        "defaultModel": default_model,
    }


def normalize_provider_overlay(raw: Any) -> dict[str, Any]:
    """Validate and normalize a provider overlay document; raises ValueError on invalid input."""
    result = validate_provider_overlay_document(raw)
    if not result["ok"] or result["normalized"] is None:
        first = (result["fieldErrors"] or [{}])[0]
        path = str(first.get("path") or "")
        message = str(first.get("message") or "invalid overlay")
        raise ValueError(f"{path}: {message}" if path else message)
    return result["normalized"]


def overlay_diff(current: Any, new: Any) -> dict[str, Any]:
    """Summarize provider/defaultModel changes between two overlay documents."""
    cur = normalize_provider_overlay(current) if current is not None else normalize_provider_overlay({"providers": {}})
    nxt = normalize_provider_overlay(new) if new is not None else normalize_provider_overlay({"providers": {}})
    cur_p = cur.get("providers") or {}
    new_p = nxt.get("providers") or {}
    return {
        "providersAdded": sorted(set(new_p) - set(cur_p)),
        "providersRemoved": sorted(set(cur_p) - set(new_p)),
        "providersUpdated": sorted(k for k in set(cur_p) & set(new_p) if cur_p.get(k) != new_p.get(k)),
        "defaultModelChanged": (cur.get("defaultModel") or None) != (nxt.get("defaultModel") or None),
    }


def overlay_save_warnings(current: Any, new: Any, *, env: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    """Non-blocking warnings for full-replace save (never includes values)."""
    warnings: list[dict[str, Any]] = []
    cur = normalize_provider_overlay(current) if current is not None else normalize_provider_overlay({"providers": {}})
    nxt = normalize_provider_overlay(new)
    cur_p = cur.get("providers") or {}
    new_p = nxt.get("providers") or {}
    removed = sorted(set(cur_p) - set(new_p))
    overwritten = sorted(
        k for k in set(cur_p) & set(new_p) if cur_p.get(k) != new_p.get(k)
    )
    if removed or overwritten:
        parts = []
        if removed:
            parts.append(f"removed: {', '.join(removed)}")
        if overwritten:
            parts.append(f"overwritten: {', '.join(overwritten)}")
        warnings.append(
            {
                "code": "providers_replaced",
                "path": "providers",
                "message": "Full save replaces overlay providers (" + "; ".join(parts) + ")",
                "hint": "Use upsert_provider/set-provider to modify one provider without removing others.",
                "removed": removed,
                "overwritten": overwritten,
            }
        )
    old_default = cur.get("defaultModel")
    new_default = nxt.get("defaultModel")
    if old_default is not None and old_default != new_default:
        warnings.append(
            {
                "code": "default_model_dropped",
                "path": "defaultModel",
                "message": "Full save cleared or changed the overlay defaultModel",
                "hint": "Include defaultModel in the save body or use upsert_provider/set-provider.",
            }
        )
    if env is not None:
        for pid, cfg in new_p.items():
            env_name = cfg.get("apiKeyEnv")
            if isinstance(env_name, str) and env_name and env_name not in env:
                warnings.append(
                    {
                        "code": "api_key_env_unset",
                        "path": f"providers.{pid}.apiKeyEnv",
                        "message": (
                            f"Environment variable {env_name} is not set in the current process environment; "
                            "set it before switching workers to this provider."
                        ),
                    }
                )
    return warnings


def load_provider_overlay(
    path: Path | str | None = None,
    *,
    board_home: Path | str | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    """Load the board provider overlay (tolerant by default: missing/malformed => empty)."""
    overlay_path = provider_overlay_path(board_home=board_home, path=path)
    if not overlay_path.is_file():
        return {"version": OVERLAY_VERSION, "defaultModel": None, "providers": {}}
    try:
        raw = json.loads(overlay_path.read_text(encoding="utf-8"))
        return normalize_provider_overlay(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        if strict:
            raise ValueError(f"invalid provider overlay {overlay_path}: {exc}") from exc
        return {"version": OVERLAY_VERSION, "defaultModel": None, "providers": {}}


def provider_overlay_revision(
    path: Path | str | None = None,
    *,
    board_home: Path | str | None = None,
) -> str:
    """Stable revision token for the overlay file contents (missing file = hash of empty bytes)."""
    overlay_path = provider_overlay_path(board_home=board_home, path=path)
    try:
        raw = overlay_path.read_bytes()
    except OSError:
        raw = b""
    return hashlib.sha256(raw).hexdigest()


def inspect_provider_overlay(
    path: Path | str | None = None,
    *,
    board_home: Path | str | None = None,
    catalog: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Inspect the overlay without mutating it.

    Returns ``{exists, valid, errors, revision, overlay}`` where ``overlay`` is
    always normalized (empty providers on a malformed file) and ``errors``
    carries ``{path, message}`` entries when the on-disk file is invalid. This
    lets GET/status/CLI surface a broken overlay instead of silently treating it
    as empty.
    """
    overlay_path = provider_overlay_path(board_home=board_home, path=path)
    revision = provider_overlay_revision(path=path, board_home=board_home)
    empty = {"version": OVERLAY_VERSION, "defaultModel": None, "providers": {}}
    if not overlay_path.is_file():
        return {
            "exists": False,
            "valid": True,
            "errors": [],
            "revision": revision,
            "overlay": empty,
        }
    try:
        raw = json.loads(overlay_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {
            "exists": True,
            "valid": False,
            "errors": [{"path": "", "code": "invalid_json", "message": str(exc)}],
            "revision": revision,
            "overlay": empty,
        }
    structural = validate_provider_overlay_document(raw)
    if not structural["ok"] or structural["normalized"] is None:
        return {
            "exists": True,
            "valid": False,
            "errors": structural["fieldErrors"],
            "revision": revision,
            "overlay": empty,
        }
    normalized = structural["normalized"]
    semantic_errors: list[dict[str, Any]] = []
    if catalog is not None:
        semantic_errors = validate_provider_overlay_document(
            raw, catalog=catalog
        )["fieldErrors"]
    elif normalized.get("defaultModel") is not None:
        # Without a base catalog, still validate a defaultModel that references
        # an overlay-defined provider/model/effort.
        dm = normalized["defaultModel"]
        provider = normalized["providers"].get(str(dm.get("provider") or ""))
        if provider is not None:
            match = next(
                (
                    m
                    for m in provider.get("models") or []
                    if isinstance(m, dict) and m.get("id") == dm.get("model")
                ),
                None,
            )
            if match is None:
                semantic_errors.append(
                    _field_error(
                        "defaultModel.model",
                        "unknown_model",
                        "unknown default model in overlay providers",
                        allowed=[
                            f"{dm.get('provider')}/{m.get('id')}"
                            for m in provider.get("models") or []
                            if isinstance(m, dict)
                        ],
                    )
                )
            else:
                efforts = [str(e) for e in (match.get("efforts") or [])]
                effort = dm.get("reasoningEffort")
                if effort and efforts and str(effort) not in efforts:
                    semantic_errors.append(
                        _field_error(
                            "defaultModel.reasoningEffort",
                            "bad_effort",
                            "unsupported reasoning effort for default model",
                            allowed=efforts,
                            suggestion=_suggest_name(str(effort), efforts),
                        )
                    )
    if semantic_errors:
        overlay = copy.deepcopy(normalized)
        if any(str(e.get("path") or "").startswith("defaultModel") for e in semantic_errors):
            overlay["defaultModel"] = None
        return {
            "exists": True,
            "valid": False,
            "errors": semantic_errors,
            "revision": revision,
            "overlay": overlay,
        }
    return {
        "exists": True,
        "valid": True,
        "errors": [],
        "revision": revision,
        "overlay": normalized,
    }


def save_provider_overlay(
    overlay: Any,
    path: Path | str | None = None,
    *,
    board_home: Path | str | None = None,
) -> dict[str, Any]:
    """Validate and atomically save the provider overlay (0600, no literal secrets)."""
    normalized = normalize_provider_overlay(overlay)
    target = provider_overlay_path(board_home=board_home, path=path)
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(normalized, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=".provider_models-", suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return normalized


def upsert_overlay_provider(
    overlay: Any,
    provider_id: str,
    config: Any,
) -> dict[str, Any]:
    """Return a normalized overlay with one provider added/updated (does not save)."""
    current = normalize_provider_overlay(overlay)
    providers = dict(current["providers"])
    pname = str(provider_id or "").strip()
    providers[pname] = config
    return normalize_provider_overlay(
        {
            "version": OVERLAY_VERSION,
            "defaultModel": current.get("defaultModel"),
            "providers": providers,
        }
    )


def remove_overlay_provider(overlay: Any, provider_id: str) -> dict[str, Any]:
    """Return a normalized overlay with one provider removed (does not save)."""
    current = normalize_provider_overlay(overlay)
    providers = dict(current["providers"])
    providers.pop(str(provider_id or "").strip(), None)
    return normalize_provider_overlay(
        {
            "version": OVERLAY_VERSION,
            "defaultModel": current.get("defaultModel"),
            "providers": providers,
        }
    )


# ---------------------------------------------------------------------------
# Agent-facing schema, guide, and guided-error helpers
# ---------------------------------------------------------------------------

_SECRET_FIELD_HINT = (
    "Use `apiKeyEnv` with the NAME of an environment variable "
    "(e.g. OPENCODE_API_KEY); never store the key/header value itself."
)

MODEL_CONFIG_HINTS: dict[str, str] = {
    "secret_field_forbidden": _SECRET_FIELD_HINT,
    "invalid_api_key_env": (
        "apiKeyEnv must be an environment variable NAME like MY_PROVIDER_API_KEY "
        "(letters/digits/underscore, starting with a letter or underscore); omit apiKeyEnv for "
        "keyless providers; never paste the key."
    ),
    "api_unsupported": (
        "Only OpenAI-compatible chat completions is supported; omit api or set "
        "openai-completions, and point baseURL at any OpenAI-compatible endpoint "
        "(e.g. https://api.fireworks.ai/inference/v1 or https://bananaback.cloud.run/b/marin/v1)."
    ),
    "url_scheme": (
        "baseURL must use https://host/... (http://localhost or http://127.0.0.1 is allowed "
        "for local mocks only); no file:/javascript:/data: URLs."
    ),
    "url_credentials_or_query": (
        "baseURL must not contain userinfo (user:pass@), a query string, or a fragment; "
        "put credentials in an env var referenced by apiKeyEnv."
    ),
    "unknown_field": (
        "Remove the field. Allowed provider fields: displayName, api, baseURL, apiKeyEnv, "
        "reasoning, models. Allowed model fields: id, name, contextWindow, maxTokens, efforts. "
        "Allowed defaultModel fields: provider, model, reasoningEffort."
    ),
    "invalid_id": (
        "Provider id: letters/digits/._- starting with a letter/digit, max 64, no '..'. "
        "Model id: 1..128 chars, no whitespace/control/NUL/':' (slashes allowed)."
    ),
    "duplicate_model_id": "Model ids must be unique within one provider; rename or remove the duplicate.",
    "cap_exceeded": (
        "Caps: at most 64 providers, 128 models per provider, 32 efforts per model, "
        "128 KB request body; shorten or split the config."
    ),
    "missing_field": "Add the required field; see `python3 tools/sf.py swarm models schema --json` for examples.",
    "invalid_type": (
        "Use the expected JSON type (strings for names/env/ids, positive integers for "
        "contextWindow/maxTokens, arrays for models/efforts); see `python3 tools/sf.py swarm models schema --json`."
    ),
    "invalid_value": "Use the expected value/type; see `python3 tools/sf.py swarm models schema --json`.",
    "bad_action": (
        "Use action `save` (full overlay replace), `upsert_provider` (one provider), "
        "`delete_provider`, `reset`, or `validate`."
    ),
    "unknown_provider": (
        "Run `python3 tools/sf.py swarm models list --json` and use an existing provider id "
        "or add it with `set-provider` first."
    ),
    "unknown_model": (
        "Run `python3 tools/sf.py swarm models list --json` and pick an existing provider/model "
        "(add `:effort` only when the model lists that effort)."
    ),
    "bad_effort": (
        "Pick an effort listed in that model's `efforts`, or omit `:effort`; "
        "check `python3 tools/sf.py swarm models list --json`."
    ),
    "unknown_worker": (
        "Run `GET /api/models` or `python3 tools/sf.py swarm models list --json` to see selectable "
        "workers; use selector `all` for every non-killed worker."
    ),
    "conflict": (
        "The overlay changed since you read it; GET /api/models (or `swarm models list --json`), "
        "reapply your change, and retry with the new revision."
    ),
    "bad_selector": (
        "Selector must be one worker name, a comma-separated list of worker names, or `all`."
    ),
    "invalid_spec": "Model spec must be `provider/model[:effort]` (example: my-provider/my-model:high).",
    "invalid_json": "Send a valid JSON object (UTF-8) with Content-Type: application/json.",
    "unsupported_media_type": "Set `Content-Type: application/json` on POST requests.",
    "overlay_invalid": (
        "The on-disk provider_models.json is invalid; fix it with `models apply`/`set-provider` "
        "or `models reset` to remove the overlay."
    ),
    "providers_replaced": (
        "Use `models set-provider` (or action upsert_provider) to modify one provider without "
        "removing others; `save`/`apply` replaces the whole overlay provider map."
    ),
    "default_model_dropped": (
        "Include defaultModel in the save body or use `models set-provider` to preserve it."
    ),
}


def field_error_code(path: str, message: str = "") -> str:
    """Best-effort stable error code from a validation path/message (for CLI/HTTP fieldErrors)."""
    low_path = str(path or "").lower()
    text = f"{path} {message}".lower()
    if "unsupported provider api" in text or "api_unsupported" in text:
        return "api_unsupported"
    if (
        "must be a string" in text
        or "must be a json object" in text
        or "must be an object" in text
        or "efforts values must be" in text
        or "efforts entries must be" in text
        or "efforts must be" in text
    ):
        return "invalid_type"
    if "apikeyenv" in low_path or "environment variable name" in text:
        return "invalid_api_key_env"
    if "baseurl" in low_path or "url" in low_path:
        if (
            "must not embed credentials" in text
            or "must not include a query" in text
            or "query string or fragment" in text
            or "userinfo" in text
            or "query" in text
            or "fragment" in text
        ):
            return "url_credentials_or_query"
        if "https" in text or "invalid url" in text or "single-line url" in text:
            return "url_scheme"
        if "port" in text:
            return "url_scheme"
    if any(
        hint in text
        for hint in (
            "secret-bearing",
            "secret",
            "literal key",
            "literal api",
            "literal credential",
            "not allowed; store only",
        )
    ) or any(
        key in low_path for key in ("apikey", "api_key", "header", "authorization", "token", "password", "secret", "cookie")
    ):
        return "secret_field_forbidden"
    if "duplicate model id" in text:
        return "duplicate_model_id"
    if "too many providers" in text or "too many models" in text or "too many efforts" in text:
        return "cap_exceeded"
    if "effort" in low_path:
        return "bad_effort"
    if "unsupported field" in text or "unsupported top-level field" in text or "unknown field" in text:
        return "unknown_field"
    if "unsupported reasoning effort" in text or "effort" in text and (
        "not allowed" in text or "unsupported" in text or "must be strings" in text
    ):
        return "bad_effort"
    if "unknown model" in text:
        return "unknown_model"
    if "unknown provider" in text or "unknown default model" in text:
        return "unknown_provider"
    if "unknown worker" in text or "worker" in text and "unknown" in text:
        return "unknown_worker"
    if "selector" in low_path or "selector" in text:
        return "bad_selector"
    if "action" in low_path or "action" in text:
        return "bad_action"
    if "model spec" in text or "invalid model spec" in text:
        return "invalid_spec"
    if "model id" in text:
        return "invalid_id"
    if "invalid provider" in text or "invalid provider name" in text or "model id" in text and (
        "required" in text or "invalid" in text or "colon" in text or "duplicate" in text
    ) or "id is required" in text or "provider id" in text and "invalid" in text:
        return "invalid_id"
    if "models must be" in text or "model entry" in text or "must be an object" in text:
        return "invalid_type"
    if "is required" in text or "must be" in text and "required" in text:
        return "missing_field"
    return "validation_error"


def field_error_hint(path: str, message: str = "", code: str | None = None) -> str:
    """Actionable hint for one validation error (never echoes the offending value)."""
    resolved = code or field_error_code(path, message)
    hint = MODEL_CONFIG_HINTS.get(resolved)
    if hint is None:
        hint = (
            "Fix the field value and rerun; see `python3 tools/sf.py swarm models schema --json` "
            "for field rules and valid examples."
        )
    # Path-specific refinements when the generic code is broad.
    low_path = str(path).lower()
    if low_path.endswith("baseurl") or ".baseurl" in low_path:
        if resolved in {"url_scheme", "url_credentials_or_query"}:
            hint = MODEL_CONFIG_HINTS["url_credentials_or_query"] + " " + MODEL_CONFIG_HINTS["url_scheme"]
    if low_path.endswith("apikeyenv") or ".apikeyenv" in low_path:
        hint = MODEL_CONFIG_HINTS["invalid_api_key_env"]
    return hint


def next_steps_for_error(code_or_message: str = "") -> list[str]:
    """Short ordered next steps shown by CLI/HTTP guided errors."""
    text = str(code_or_message or "").lower()
    docs = "python3 tools/sf.py swarm models schema --json"
    steps = [f"Inspect the schema and valid examples: `{docs}`."]
    if any(k in text for k in ("unknown model", "unknown_model", "bad_effort", "effort", "unknown provider", "unknown_provider")):
        steps.insert(
            0,
            "List existing providers/models and efforts: `python3 tools/sf.py swarm models list --json`.",
        )
    elif "unknown worker" in text or "unknown_worker" in text or "selector" in text:
        steps.insert(
            0,
            "List selectable workers via `GET /api/models` (workers[]) or `python3 tools/sf.py swarm models list --json`.",
        )
    elif any(k in text for k in ("secret", "apikeyenv", "api_key_env")):
        steps.insert(
            0,
            "Put the credential in an environment variable and reference its NAME with apiKeyEnv.",
        )
    elif any(k in text for k in ("conflict", "revision")):
        steps.insert(
            0,
            "Read the current overlay/revision (`python3 tools/sf.py swarm models list --json`) and reapply.",
        )
    elif any(k in text for k in ("overlay", "invalid json", "malformed")):
        steps.insert(
            0,
            "Repair the overlay with `python3 tools/sf.py swarm models apply --file cfg.json` or `models reset`.",
        )
    steps.append("Validate before writing: `python3 tools/sf.py swarm models validate --file cfg.json --json`.")
    return steps


def model_config_schema() -> dict[str, Any]:
    """Self-describing schema/rules/examples for agent-facing provider/model config."""
    valid_examples = [
        {
            "version": 1,
            "providers": {
                "my-provider": {
                    "displayName": "My Provider",
                    "api": "openai-completions",
                    "baseURL": "https://api.example.com/v1",
                    "apiKeyEnv": "MY_PROVIDER_API_KEY",
                    "reasoning": "low",
                    "models": [
                        {
                            "id": "my-model",
                            "name": "My Model",
                            "contextWindow": 128000,
                            "maxTokens": 32000,
                            "efforts": ["low", "high"],
                        }
                    ],
                }
            },
            "defaultModel": {
                "provider": "my-provider",
                "model": "my-model",
                "reasoningEffort": "high",
            },
        },
        {
            "version": 1,
            "providers": {
                "local-mock": {
                    "displayName": "Local Mock",
                    "api": "openai-completions",
                    "baseURL": "http://127.0.0.1:8000/v1",
                    "apiKeyEnv": "LOCAL_MOCK_API_KEY",
                    "models": [
                        {"id": "mock-model", "name": "Mock Model", "contextWindow": 65536, "maxTokens": 8192}
                    ],
                }
            },
            "defaultModel": None,
        },
        {
            "version": 1,
            "providers": {
                "namespaced": {
                    "displayName": "Namespaced Models",
                    "api": "openai-completions",
                    "baseURL": "https://models.example.org/v1",
                    "apiKeyEnv": "NAMESPACED_API_KEY",
                    "models": [
                        {
                            "id": "org/model-a",
                            "name": "Model A",
                            "contextWindow": 200000,
                            "maxTokens": 16384,
                            "efforts": ["off", "low", "high"],
                        },
                        {
                            "id": "org/model-b",
                            "name": "Model B",
                            "contextWindow": 200000,
                            "maxTokens": 16384,
                            "efforts": ["low"],
                        },
                    ],
                }
            },
            "defaultModel": {"provider": "namespaced", "model": "org/model-a"},
        },
        {
            "version": 1,
            "providers": {
                "second-provider": {
                    "displayName": "Second Provider",
                    "api": "openai-completions",
                    "baseURL": "https://second.example.net/v1",
                    "apiKeyEnv": "SECOND_PROVIDER_API_KEY",
                    "reasoning": "high",
                    "models": [
                        {
                            "id": "second-model",
                            "name": "Second Model",
                            "contextWindow": 512000,
                            "maxTokens": 64000,
                            "efforts": ["low", "high"],
                        }
                    ],
                }
            },
            "defaultModel": None,
        },
    ]
    invalid_examples = [
        {
            "description": "Literal API key instead of apiKeyEnv reference",
            "payload": {
                "version": 1,
                "providers": {
                    "p": {
                        "apiKey": "literal-key-not-allowed",
                        "models": [{"id": "m"}],
                    }
                },
            },
            "expectedErrorCodes": ["secret_field_forbidden"],
        },
        {
            "description": "apiKeyEnv holds a literal key instead of an env var NAME",
            "payload": {
                "version": 1,
                "providers": {
                    "p": {
                        "apiKeyEnv": "not-an-env-name",
                        "models": [{"id": "m"}],
                    }
                },
            },
            "expectedErrorCodes": ["invalid_api_key_env"],
        },
        {
            "description": "baseURL with embedded credentials or query",
            "payload": {
                "version": 1,
                "providers": {
                    "p": {
                        "baseURL": "https://user:pass@example.com/v1?foo=bar",
                        "models": [{"id": "m"}],
                    }
                },
            },
            "expectedErrorCodes": ["url_credentials_or_query", "url_scheme"],
        },
        {
            "description": "Model id contains a colon (ambiguous in provider/model[:effort])",
            "payload": {
                "version": 1,
                "providers": {
                    "p": {
                        "models": [{"id": "bad:model"}],
                    }
                },
            },
            "expectedErrorCodes": ["invalid_id"],
        },
        {
            "description": "Unknown/secret-looking provider field",
            "payload": {
                "version": 1,
                "providers": {
                    "p": {
                        "headers": {"Authorization": "literal-header-not-allowed"},
                        "models": [{"id": "m"}],
                    }
                },
            },
            "expectedErrorCodes": ["secret_field_forbidden"],
        },
        {
            "description": "Empty models list",
            "payload": {
                "version": 1,
                "providers": {
                    "p": {
                        "models": [],
                    }
                },
            },
            "expectedErrorCodes": ["invalid_value", "invalid_type", "cap_exceeded"],
        },
        {
            "description": "Unsupported provider api value (only openai-completions is supported)",
            "payload": {
                "version": 1,
                "providers": {
                    "p": {
                        "api": "unsupported-api",
                        "models": [{"id": "m"}],
                    }
                },
            },
            "expectedErrorCodes": ["api_unsupported"],
        },
    ]
    return {
        "schemaVersion": 1,
        "docs": "python3 tools/sf.py swarm models schema --json",
        "summary": (
            "Provider/model overlay config API: validate with `models validate` (or POST /api/models/validate) "
            "then apply atomically with `models apply`/`set-provider` (or POST /api/models/config). "
            "No secret values are accepted; reference credentials only by env var NAME in apiKeyEnv."
        ),
        "limits": dict(OVERLAY_LIMITS),
        "fields": {
            "provider": {
                "allowedKeys": list(PROVIDER_ALLOWED_FIELDS),
                "required": ["models"],
                "descriptions": {
                    "displayName": "Human-friendly label shown in the UI/GET catalog.",
                    "api": "Wire protocol; one of apiValues (defaults to openai-completions for new providers).",
                    "baseURL": URL_RULE,
                    "apiKeyEnv": "Environment variable NAME holding the API key; never the key value.",
                    "reasoning": "Default reasoning effort label (e.g. low/high).",
                    "models": "Non-empty list of model objects (max 128).",
                },
                "rules": {
                    "id": {
                        "pattern": PROVIDER_ID_PATTERN,
                        "maxLength": 64,
                        "note": "Provider map key; no '/', ':', whitespace, control, or '..'.",
                        "example": "my-provider",
                    },
                    "displayName": {"maxLength": 120, "singleLine": True, "example": "My Provider"},
                    "api": {
                        "allowed": list(KNOWN_PROVIDER_APIS),
                        "defaultForNewProviders": "openai-completions",
                        "note": "Must be `openai-completions`; omitted defaults to it; any other value is rejected with `api_unsupported`.",
                    },
                    "baseURL": {"rule": URL_RULE, "example": "https://api.example.com/v1"},
                    "apiKeyEnv": {
                        "pattern": API_KEY_ENV_PATTERN,
                        "maxLength": 128,
                        "example": "MY_PROVIDER_API_KEY",
                    },
                    "reasoning": {"maxLength": 32, "example": "low"},
                    "models": {"minItems": 1, "maxItems": 128},
                },
            },
            "model": {
                "allowedKeys": list(MODEL_ALLOWED_FIELDS),
                "required": ["id"],
                "descriptions": {
                    "id": "Model id sent to the provider; unique within the provider; no ':'/whitespace.",
                    "name": "Display name (defaults to id).",
                    "contextWindow": "Positive integer token context window (<= 1e9).",
                    "maxTokens": "Positive integer max output tokens (<= 1e9).",
                    "input": "Optional input modalities: [\"text\"] or [\"text\",\"image\"] (vision support); omitted inherits profile/default text.",
                    "efforts": "Optional ordered list of allowed reasoning efforts (max 32; unique strings).",
                },
                "rules": {
                    "id": {"rule": MODEL_ID_RULE, "maxLength": 128, "example": "my-model"},
                    "name": {"maxLength": 120, "singleLine": True, "example": "My Model"},
                    "contextWindow": {"type": "positive integer", "max": 10**9, "example": 128000},
                    "maxTokens": {"type": "positive integer", "max": 10**9, "example": 32000},
                    "input": {"type": "array of \"text\"|\"image\"", "example": ["text", "image"], "note": "Controls vision capability; omitted light text-only; UI checkbox toggles image."},
                    "efforts": {
                        "type": "array of strings",
                        "maxItems": 32,
                        "itemMaxLength": 32,
                        "unique": True,
                        "example": ["low", "high"],
                        "note": "reasoningEfforts is accepted as an input alias and normalized to efforts.",
                    },
                },
            },
            "defaultModel": {
                "allowedKeys": ["provider", "model", "reasoningEffort"],
                "required": ["provider", "model"],
                "rules": {
                    "provider": {"note": "Must exist in merged catalog (profile + overlay)."},
                    "model": {"note": "Must exist under provider in merged catalog."},
                    "reasoningEffort": {
                        "note": "When the model lists efforts, this value must be one of them."
                    },
                },
            },
        },
        "actions": {
            "save": {
                "required": ["action", "providers"],
                "optional": ["defaultModel"],
                "description": "Full replace of overlay providers/defaultModel; omitted providers are removed from overlay (reverting to profile base or deleting custom providers).",
                "example": {
                    "action": "save",
                    "providers": valid_examples[0]["providers"],
                    "defaultModel": valid_examples[0]["defaultModel"],
                },
            },
            "upsert_provider": {
                "required": ["action", "provider", "config"],
                "description": "Read-modify-write one overlay provider while preserving other overlay providers and defaultModel.",
                "example": {
                    "action": "upsert_provider",
                    "provider": "my-provider",
                    "config": valid_examples[0]["providers"]["my-provider"],
                },
            },
            "delete_provider": {
                "required": ["action", "provider"],
                "description": "Remove one overlay provider (reverts to profile base or removes custom provider); no file is created if none exists.",
                "example": {"action": "delete_provider", "provider": "my-provider"},
            },
            "reset": {
                "required": ["action"],
                "description": "Remove the overlay file entirely; profile catalog remains unchanged.",
                "example": {"action": "reset"},
            },
            "validate": {
                "required": ["providers"],
                "optional": ["version", "defaultModel"],
                "description": "Dry-run validation of a full overlay document; never creates or mutates the overlay.",
                "example": valid_examples[0],
            },
        },
        "switch": {
            "selectorGrammar": "worker name | comma-separated worker names | all | *",
            "modelSpec": "provider/model[:effort]",
            "example": {"selector": "all", "model": "my-provider/my-model:high"},
            "rules": [
                "provider/model must exist in the merged catalog (profile + overlay).",
                "When the model lists efforts, :effort must be one of them (omit to use provider/model default).",
                "`all` selects every non-killed worker and rejects when none exist; killed/unknown workers are rejected.",
                "Switching writes worker model patches only: no board post, no wake/spawn, no runner backend change.",
            ],
        },
        "apiValues": list(KNOWN_PROVIDER_APIS),
        "warningsLegend": {
            "api_key_env_unset": "Overlay provider apiKeyEnv NAME is not set in the watcher environment; set it before switching workers.",
            "api_unsupported": "Provider `api` must be `openai-completions`; other protocols are not supported.",
            "overwriting_profile_provider": "Overlay provider overrides fields/models of an existing profile provider.",
            "unused_overlay_provider": "Overlay provider has no models or is not referenced by workers/defaultModel.",
            "defaultmodel_effort_not_allowed": "Overlay defaultModel reasoningEffort is not listed in that model's efforts.",
            "worker_busy_next_turn": "Worker is currently working; the model switch takes effect on its next turn.",
        },
        "examples": {
            "valid": valid_examples,
            "invalid": invalid_examples,
        },
        "commonErrors": [
            {"code": code, "message": code.replace("_", " "), "hint": hint}
            for code, hint in MODEL_CONFIG_HINTS.items()
        ],
        "cli": {
            "list": "python3 tools/sf.py swarm models list --json",
            "schema": "python3 tools/sf.py swarm models schema --json",
            "guide": "python3 tools/sf.py swarm models guide",
            "validate": "python3 tools/sf.py swarm models validate --file cfg.json --json",
            "apply": "python3 tools/sf.py swarm models apply --file cfg.json --json",
            "set_provider": "python3 tools/sf.py swarm models set-provider my-provider --file provider.json --json",
            "delete_provider": "python3 tools/sf.py swarm models delete-provider my-provider --json",
            "reset": "python3 tools/sf.py swarm models reset --json",
            "switch": "python3 tools/sf.py swarm models switch --selector all --model my-provider/my-model:high --json",
            "docs": "python3 tools/sf.py swarm models schema --json",
            "exitCodes": {"0": "ok", "2": "validation error", "3": "revision conflict", "1": "runtime error"},
        },
        "http": {
            "list": "GET /api/models",
            "schema": "GET /api/models/schema",
            "validate": "POST /api/models/validate",
            "config": "POST /api/models/config",
            "switch": "POST /api/models/switch",
            "headers": {
                "contentType": "application/json required on POST (415 otherwise)",
                "revision": "Optional If-Match / X-Overlay-Revision on write actions; stale revision -> 409",
            },
        },
        "errorContract": {
            "httpStatus": 400,
            "cliExitCode": 2,
            "shape": {
                "ok": False,
                "error": "summary string",
                "fieldErrors": [{"path": "providers.p.baseURL", "message": "...", "hint": "..."}],
                "nextSteps": ["..."],
                "docs": ["python3 tools/sf.py swarm models schema"],
            },
            "note": "Validation errors never echo rejected secret values.",
        },
    }


def model_config_guide() -> str:
    """Short plain-text guide for agents using the provider/model config CLI/API."""
    return """Providers & Models config guide (agents)

1) Discover what exists and the exact rules:
   python3 tools/sf.py swarm models list --json
   python3 tools/sf.py swarm models schema --json

2) Add or edit one provider safely (read-modify-write, preserves other providers):
   python3 tools/sf.py swarm models set-provider my-provider --file provider.json --json
   provider.json is just the provider object:
   {"displayName":"My Provider","api":"openai-completions",
    "baseURL":"https://api.example.com/v1","apiKeyEnv":"MY_PROVIDER_API_KEY",
    "models":[{"id":"my-model","name":"My Model","contextWindow":128000,
               "maxTokens":32000,"efforts":["low","high"]}]}

3) Validate any change before writing (never mutates):
   python3 tools/sf.py swarm models validate --file overlay.json --json
   CLI exits: 0 ok, 2 validation error, 3 revision conflict, 1 runtime error.

4) Full overlay replace (overwrites the whole providers/defaultModel map):
   python3 tools/sf.py swarm models apply --file overlay.json --json
   Prefer set-provider for single-provider edits; use --dry-run to preview.

5) Remove/reset:
   python3 tools/sf.py swarm models delete-provider my-provider --json
   python3 tools/sf.py swarm models reset --json

6) Switch worker model (validated; no wake/spawn; takes effect next turn):
   python3 tools/sf.py swarm models switch --selector all --model my-provider/my-model:high --json

Rules that prevent silent bad configs:
- Never store API keys/headers; use apiKeyEnv with the NAME of an env var (e.g. MY_PROVIDER_API_KEY).
- baseURL must be https:// (http://localhost or http://127.0.0.1 only for local mocks), no userinfo/query/fragment.
- Provider id: letters/digits/._- (max 64, no '..'). Model id: 1..128 chars, no ':'/whitespace.
- models must be non-empty; ids unique per provider; caps: 64 providers, 128 models/provider, 128 KB body.
- Errors return fieldErrors[{path,message,hint}] + nextSteps; fix the hinted field and rerun validate.
- HTTP equivalents: GET /api/models, GET /api/models/schema, POST /api/models/validate,
  POST /api/models/config (actions save|upsert_provider|delete_provider|reset), POST /api/models/switch.
- Malformed on-disk overlays are surfaced (overlay.valid=false/errors) and fall back to profile defaults;
  repair with apply/set-provider or reset.
"""


def _dsh_provider_from_overlay(
    provider_id: str,
    cfg: dict[str, Any],
    base_cfg: dict[str, Any] | None,
) -> dict[str, Any]:
    merged: dict[str, Any] = copy.deepcopy(base_cfg) if isinstance(base_cfg, dict) else {}
    for key in ("displayName", "api", "baseURL", "apiKeyEnv", "reasoning"):
        if key in cfg:
            merged[key] = cfg[key]
    if not isinstance(base_cfg, dict) and not merged.get("api"):
        merged["api"] = "openai-completions"
    base_models: dict[str, dict[str, Any]] = {}
    if isinstance(merged.get("models"), list):
        for item in merged["models"]:
            if isinstance(item, dict) and item.get("id"):
                base_models[str(item["id"])] = item
    if "models" in cfg:
        merged_models: list[dict[str, Any]] = []
        for overlay_model in cfg["models"]:
            model_id = str(overlay_model["id"])
            model = copy.deepcopy(base_models.get(model_id, {}))
            model["id"] = model_id
            model["name"] = overlay_model.get("name") or model.get("name") or model_id
            if "contextWindow" in overlay_model:
                model["contextWindow"] = overlay_model["contextWindow"]
            if "maxTokens" in overlay_model:
                model["maxTokens"] = overlay_model["maxTokens"]
            if isinstance(overlay_model.get("input"), list):
                model["input"] = [str(x) for x in overlay_model["input"]]
            efforts = overlay_model.get("efforts") or []
            if efforts:
                model["reasoningEfforts"] = {
                    str(effort): (None if str(effort).lower() == "off" else str(effort))
                    for effort in efforts
                }
            else:
                model.pop("reasoningEfforts", None)
            merged_models.append(model)
        merged["models"] = merged_models
    return merged


def merge_overlay_catalog(catalog: dict[str, Any], overlay: Any) -> dict[str, Any]:
    """Merge overlay providers over a discovered catalog (overlay wins per provider)."""
    normalized = normalize_provider_overlay(overlay)
    result = copy.deepcopy(catalog)
    provider_configs = dict(result.get("providerConfigs") or {})
    overlay_ids = list(normalized["providers"].keys())
    for pname, cfg in normalized["providers"].items():
        existing = provider_configs.get(pname)
        base_cfg = None
        if (
            isinstance(existing, dict)
            and existing.get("kind") == "llm-pi-ai"
            and isinstance(existing.get("config"), dict)
        ):
            base_cfg = existing["config"]
        merged_cfg = _dsh_provider_from_overlay(pname, cfg, base_cfg)
        provider_configs[pname] = {
            "kind": "llm-pi-ai",
            "config": merged_cfg,
            "sourceProfile": "overlay",
        }
    overlay_set = set(overlay_ids)
    kept_models = [
        model
        for model in (result.get("models") or [])
        if isinstance(model, dict) and model.get("provider") not in overlay_set
    ]
    overlay_models: list[dict[str, Any]] = []
    for pname in overlay_ids:
        cfg = provider_configs[pname]["config"]
        for model in cfg.get("models") or []:
            if not isinstance(model, dict) or not model.get("id"):
                continue
            efforts_obj = model.get("reasoningEfforts")
            efforts = (
                list(efforts_obj.keys())
                if isinstance(efforts_obj, dict)
                else list(model.get("efforts") or [])
                if isinstance(model.get("efforts"), list)
                else []
            )
            overlay_models.append(
                {
                    "id": f"{pname}/{model['id']}",
                    "provider": pname,
                    "model": str(model["id"]),
                    "name": str(model.get("name") or model["id"]),
                    "contextWindow": model.get("contextWindow"),
                    "maxTokens": model.get("maxTokens"),
                    "efforts": efforts,
                    **({"input": [str(x) for x in model["input"]]} if isinstance(model.get("input"), list) else {}),
                    "sourceProfile": "overlay",
                    "source": "overlay",
                }
            )
    result["models"] = kept_models + overlay_models
    result["providerConfigs"] = provider_configs
    result["overlayProviderIds"] = overlay_ids
    overlay_default = normalized.get("defaultModel")
    if isinstance(overlay_default, dict) and overlay_default.get("provider") and overlay_default.get("model"):
        provider = str(overlay_default["provider"])
        model = str(overlay_default["model"])
        match = next(
            (
                item
                for item in result["models"]
                if isinstance(item, dict)
                and item.get("provider") == provider
                and item.get("model") == model
            ),
            None,
        )
        effort = overlay_default.get("reasoningEffort")
        match_efforts = (
            [str(value) for value in match.get("efforts") or []]
            if isinstance(match, dict)
            else []
        )
        effort_ok = (
            not effort
            or not match_efforts
            or str(effort) in match_efforts
        )
        if match is not None and effort_ok:
            spec = f"{provider}/{model}" + (f":{effort}" if effort else "")
            result["defaultModel"] = {
                "provider": provider,
                "model": model,
                **({"reasoningEffort": str(effort)} if effort else {}),
                "spec": spec,
                "profile": "overlay",
            }
    return result


def write_model_patch(
    patches_dir: Path | str,
    swarm_id: str,
    worker_name: str,
    model_spec: str | None,
    *,
    default_provider: str = "opencode-go",
    dsh_home: Path | str | None = None,
    board_home: Path | str | None = None,
    overlay_path: Path | str | None = None,
) -> dict[str, Any] | None:
    parsed = parse_model_spec(model_spec, default_provider=default_provider)
    if not parsed:
        return None

    patch_content: list[dict[str, Any]] = [
        {
            "id": "agent-default-model",
            "name": "@deepseek-ai/dsh-agent-default-model",
            "config": parsed,
        }
    ]

    if dsh_home is not None or board_home is not None or overlay_path is not None:
        catalog = discover_models(
            dsh_home,
            board_home=board_home,
            overlay_path=overlay_path,
        )
        p_cfg = catalog.get("providerConfigs", {}).get(parsed["provider"])
        if isinstance(p_cfg, dict) and p_cfg.get("kind") == "llm-pi-ai" and p_cfg.get("config"):
            # Cordis replaces `config.providers` rather than deep-merging it, so carry
            # all discovered llm-pi-ai providers to preserve mid-session switching.
            merged_providers = {
                p_name: entry["config"]
                for p_name, entry in catalog.get("providerConfigs", {}).items()
                if isinstance(entry, dict) and entry.get("kind") == "llm-pi-ai" and entry.get("config")
            }
            patch_content.append(
                {
                    "id": "llm-pi-ai",
                    "name": "@deepseek-ai/dsh-llm-pi-ai",
                    "config": {"providers": merged_providers},
                }
            )
        elif isinstance(p_cfg, dict) and p_cfg.get("kind") == "llm-deepseek" and p_cfg.get("config"):
            patch_content.append(
                {
                    "id": "llm-deepseek",
                    "name": "@deepseek-ai/dsh-llm-deepseek-api-key",
                    "config": p_cfg["config"],
                }
            )

    pdir = Path(patches_dir)
    pdir.mkdir(parents=True, exist_ok=True)
    patch_path = pdir / f"{swarm_id}-{worker_name}.patch.yml"
    patch_path.write_text(dump_yaml(patch_content), encoding="utf-8")
    return {"patchPath": str(patch_path), "resolved": parsed}
