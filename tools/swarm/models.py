"""Pure-stdlib Cordis YAML reader/writer, model catalog discovery, and patch builder.

Zero third-party dependencies. Never prints, logs, or returns API keys from public
model catalog views.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

_YAML_BOOL_TRUE = {"true", "True", "TRUE"}
_YAML_BOOL_FALSE = {"false", "False", "FALSE"}
_YAML_NULL = {"null", "Null", "NULL", "~"}
_INT_RE = re.compile(r"^-?(?:0|[1-9][0-9]*)$")
_FLOAT_RE = re.compile(r"^-?(?:0|[1-9][0-9]*)\.[0-9]+(?:[eE][+-]?[0-9]+)?$")
_KEY_VAL_RE = re.compile(r"""^("(?:\\.|[^"\\])*"|'(?:''|[^'])*'|[^:#\s"'][^:]*?)\s*:(?:\s+(.*)|\s*)$""")
_SAFE_PLAIN_STR_RE = re.compile(r"^[A-Za-z0-9_./+-][A-Za-z0-9_./+@ -]*$")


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


def discover_models(dsh_home: Path | str | None = None) -> dict[str, Any]:
    """Scan ``$DSH_HOME/profiles/{web,headless}/cordis.patch.yml`` for models/providers.

    Headless entries take precedence over web entries. ``providerConfigs`` is for
    internal patch generation only — call :func:`public_models_view` before printing
    or returning over CLI/JSON so credentials are never exposed.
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

    return {
        "dshHome": str(home),
        "profilesScanned": profiles_scanned,
        "defaultModel": default_model,
        "models": list(models_map.values()),
        "providerConfigs": provider_configs,
    }


def public_models_view(catalog: dict[str, Any]) -> dict[str, Any]:
    """Strip internal providerConfigs (which may contain credentials) before output."""
    return {
        "dshHome": catalog.get("dshHome"),
        "profilesScanned": list(catalog.get("profilesScanned") or []),
        "defaultModel": catalog.get("defaultModel"),
        "models": list(catalog.get("models") or []),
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


def write_model_patch(
    patches_dir: Path | str,
    swarm_id: str,
    worker_name: str,
    model_spec: str | None,
    *,
    default_provider: str = "opencode-go",
    dsh_home: Path | str | None = None,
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

    if dsh_home is not None:
        catalog = discover_models(dsh_home)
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
