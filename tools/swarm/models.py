"""Pure-stdlib Cordis YAML reader/writer, model catalog discovery, and patch builder.

Zero third-party dependencies. Never prints, logs, or returns API keys from public
model catalog views.
"""

from __future__ import annotations

import copy
import json
import os
import re
import tempfile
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
    {"id", "name", "contextWindow", "maxTokens", "efforts", "reasoningEfforts"}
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
            if isinstance(api, str) and api:
                prov["api"] = api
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


def _normalize_overlay_model(provider_id: str, idx: int, item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise ValueError(f"provider {provider_id}: models[{idx}] must be an object")
    _reject_unknown_fields(
        item, _MODEL_ALLOWED_FIELDS, f"provider {provider_id}: models[{idx}]"
    )
    mid = str(item.get("id") or "").strip()
    if not mid or not _MODEL_ID_RE.match(mid) or ".." in mid or ":" in mid:
        raise ValueError(
            f"provider {provider_id}: models[{idx}].id is required "
            "(1-128 chars, no whitespace/control/colon)"
        )
    entry: dict[str, Any] = {"id": mid}
    mname = str(item.get("name") or mid).strip()
    if not mname or len(mname) > 120 or any(ord(ch) < 32 or ord(ch) == 127 for ch in mname):
        raise ValueError(f"provider {provider_id}: models[{idx}].name invalid")
    entry["name"] = mname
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
            raise ValueError(
                f"provider {provider_id}: models[{idx}].{int_field} must be a positive integer"
            )
        entry[int_field] = int(val)
    efforts_raw = item.get("efforts", item.get("reasoningEfforts"))
    efforts: list[str] = []
    if isinstance(efforts_raw, dict):
        efforts = [str(k).strip() for k in efforts_raw.keys() if str(k).strip()]
    elif isinstance(efforts_raw, list):
        for eff in efforts_raw:
            if (
                not isinstance(eff, str)
                or not eff.strip()
                or len(eff.strip()) > 32
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in eff)
            ):
                raise ValueError(
                    f"provider {provider_id}: models[{idx}].efforts must be strings"
                )
            efforts.append(eff.strip())
    elif efforts_raw is not None:
        raise ValueError(
            f"provider {provider_id}: models[{idx}].efforts must be a list or object"
        )
    if len(efforts) > 32:
        raise ValueError(f"provider {provider_id}: models[{idx}].efforts has too many entries")
    entry["efforts"] = list(dict.fromkeys(efforts))
    return entry


def _normalize_overlay_provider(name: Any, cfg: Any) -> dict[str, Any]:
    pname = str(name or "").strip()
    if not _PROVIDER_NAME_RE.match(pname) or ".." in pname:
        raise ValueError(
            f"invalid provider name {name!r} (use letters/digits/._-; max 64 chars)"
        )
    if not isinstance(cfg, dict):
        raise ValueError(f"provider {pname}: config must be an object")
    _reject_unknown_fields(cfg, _PROVIDER_ALLOWED_FIELDS, f"provider {pname}")
    out: dict[str, Any] = {}
    if "displayName" in cfg:
        text = str(cfg.get("displayName") or "").strip()
        if len(text) > 120 or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
            raise ValueError(
                f"provider {pname}: displayName must be a single-line string <=120 chars"
            )
        out["displayName"] = text
    if "api" in cfg:
        text = str(cfg.get("api") or "").strip()
        if len(text) > 64 or any(ord(ch) < 32 for ch in text):
            raise ValueError(f"provider {pname}: api must be a string <=64 chars")
        if text:
            out["api"] = text
    if "baseURL" in cfg:
        url = _safe_overlay_url(cfg.get("baseURL"), field=f"provider {pname}: baseURL")
        if url:
            out["baseURL"] = url
    if "apiKeyEnv" in cfg:
        env_name = str(cfg.get("apiKeyEnv") or "").strip()
        if env_name and not _ENV_VAR_RE.match(env_name):
            raise ValueError(
                f"provider {pname}: apiKeyEnv must be an environment variable NAME "
                "(letters/digits/_), not a literal key"
            )
        if env_name:
            out["apiKeyEnv"] = env_name
    if "reasoning" in cfg:
        text = str(cfg.get("reasoning") or "").strip()
        if len(text) > 32 or any(ord(ch) < 32 for ch in text):
            raise ValueError(f"provider {pname}: reasoning must be a short string")
        if text:
            out["reasoning"] = text
    raw_models = cfg.get("models", [])
    if raw_models is None:
        raw_models = []
    if not isinstance(raw_models, list):
        raise ValueError(f"provider {pname}: models must be a list")
    if not raw_models:
        raise ValueError(f"provider {pname}: models must be a non-empty list")
    if len(raw_models) > 128:
        raise ValueError(f"provider {pname}: too many models (max 128)")
    models: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_models):
        model = _normalize_overlay_model(pname, idx, item)
        if model["id"] in seen_ids:
            raise ValueError(f"provider {pname}: duplicate model id {model['id']!r}")
        seen_ids.add(model["id"])
        models.append(model)
    out["models"] = models
    return out


def _normalize_overlay_default_model(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("defaultModel must be an object or null")
    for key in raw:
        if key not in {"provider", "model", "reasoningEffort"}:
            lowered = str(key).lower()
            if any(hint in lowered for hint in _SECRET_KEY_HINTS):
                raise ValueError(
                    f"defaultModel.{key} is not allowed; store only safe provider/model fields"
                )
            raise ValueError(f"defaultModel: unsupported field {key!r}")
    provider = str(raw.get("provider") or "").strip()
    model = str(raw.get("model") or "").strip()
    if not _PROVIDER_NAME_RE.match(provider) or ".." in provider:
        raise ValueError("defaultModel.provider is invalid")
    if not model or not _MODEL_ID_RE.match(model) or ".." in model or ":" in model:
        raise ValueError("defaultModel.model is invalid")
    out: dict[str, Any] = {"provider": provider, "model": model}
    effort = raw.get("reasoningEffort")
    if effort is not None and effort != "":
        effort_s = str(effort).strip()
        if not effort_s or len(effort_s) > 32 or any(
            ord(ch) < 32 or ord(ch) == 127 for ch in effort_s
        ):
            raise ValueError("defaultModel.reasoningEffort must be a short string")
        out["reasoningEffort"] = effort_s
    return out


def normalize_provider_overlay(raw: Any) -> dict[str, Any]:
    """Validate and normalize a provider overlay document."""
    if raw is None:
        return {"version": OVERLAY_VERSION, "defaultModel": None, "providers": {}}
    if not isinstance(raw, dict):
        raise ValueError("provider overlay must be a JSON object")
    for key in raw:
        if key not in {"version", "defaultModel", "providers"}:
            lowered = str(key).lower()
            if any(hint in lowered for hint in _SECRET_KEY_HINTS):
                raise ValueError(
                    f"field {key!r} is not allowed; store only apiKeyEnv references"
                )
            raise ValueError(f"unsupported top-level field {key!r}")
    version = raw.get("version", OVERLAY_VERSION)
    if version != OVERLAY_VERSION:
        raise ValueError(f"unsupported provider overlay version {version!r}")
    providers_raw = raw.get("providers")
    if providers_raw is None:
        providers_raw = {}
    if not isinstance(providers_raw, dict):
        raise ValueError("providers must be an object keyed by provider name")
    if len(providers_raw) > 64:
        raise ValueError("too many providers (max 64)")
    providers = {
        str(name).strip(): _normalize_overlay_provider(name, cfg)
        for name, cfg in providers_raw.items()
    }
    default_model = _normalize_overlay_default_model(raw.get("defaultModel"))
    return {
        "version": OVERLAY_VERSION,
        "defaultModel": default_model,
        "providers": providers,
    }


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
    providers[pname] = _normalize_overlay_provider(pname, config)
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
