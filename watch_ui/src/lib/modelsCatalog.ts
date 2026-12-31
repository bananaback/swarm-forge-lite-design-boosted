// Pure helpers for the Providers & Models overlay panel (aria).
// No secrets are ever handled here: only apiKeyEnv reference names.

import type {
  ModelInputModality,
  ModelsCatalogResponse,
  OverlayProviderConfig,
  ProviderCatalogEntry,
  ProviderModelEntry,
} from "../types";

export interface DraftModel {
  id: string;
  name: string;
  contextWindow: string;
  maxTokens: string;
  efforts: string;
  /** Optional dsh input modalities; omitted preserves profile inheritance. */
  input?: ModelInputModality[];
}

export interface ProviderDraft {
  id: string;
  displayName: string;
  api: string;
  baseURL: string;
  apiKeyEnv: string;
  reasoning: string;
  models: DraftModel[];
}

export const API_KEY_ENV_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;
export const PROVIDER_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]*$/;
/** Only OpenAI-compatible chat completions is supported by our swarm providers. */
export const SUPPORTED_PROVIDER_API = "openai-completions";
const CONTROL_RE = /[\u0000-\u001f\u007f]/;
const EFFORT_RE = /^[A-Za-z0-9_.-]+$/;

export const MAX_PROVIDERS = 64;
export const MAX_MODELS_PER_PROVIDER = 128;
export const MAX_MODEL_ID_LEN = 128;
export const MAX_URL_LEN = 500;
export const MODEL_INPUT_MODALITIES: readonly ModelInputModality[] = ["text", "image"];

/** Normalize a dsh `input` modalities list; returns undefined when absent/invalid. */
export function normalizeModelInput(raw: unknown): ModelInputModality[] | undefined {
  if (!Array.isArray(raw)) return undefined;
  const out: ModelInputModality[] = [];
  for (const item of raw) {
    if (typeof item !== "string") continue;
    const normalized = item.trim().toLowerCase();
    if ((normalized === "text" || normalized === "image") && !out.includes(normalized)) {
      out.push(normalized);
    }
  }
  return out;
}

/** True when a model explicitly declares image/vision input. */
export function modelHasVision(input: unknown): boolean {
  return Array.isArray(input) && input.includes("image");
}

/** Toggle vision support using dsh pi-ai semantics: `[text]` <-> `[text,image]`. */
export function toggleVisionInput(input: unknown, enabled: boolean): ModelInputModality[] {
  const current = normalizeModelInput(input) ?? [];
  const rest: ModelInputModality[] = current.filter((m) => m !== "image");
  if (enabled) {
    if (rest.length === 0) rest.push("text");
    rest.push("image");
    return rest;
  }
  return rest.length > 0 ? rest : ["text"];
}

export function emptyProviderDraft(id = ""): ProviderDraft {
  return {
    id,
    displayName: "",
    api: SUPPORTED_PROVIDER_API,
    baseURL: "",
    apiKeyEnv: "",
    reasoning: "",
    models: [{ id: "", name: "", contextWindow: "", maxTokens: "", efforts: "low,high", input: ["text"] }],
  };
}

export function providerToDraft(
  provider: ProviderCatalogEntry | (OverlayProviderConfig & { id?: string }),
  idOverride?: string,
): ProviderDraft {
  const id =
    idOverride ??
    ("id" in provider && typeof provider.id === "string" ? provider.id : "");
  return {
    id,
    displayName: provider.displayName ?? "",
    api: provider.api ?? "",
    baseURL: provider.baseURL ?? "",
    apiKeyEnv: provider.apiKeyEnv ?? "",
    reasoning: provider.reasoning ?? "",
    models: (provider.models ?? []).map((model) => ({
      id: model.id ?? "",
      name: model.name ?? "",
      contextWindow:
        model.contextWindow === null || model.contextWindow === undefined
          ? ""
          : String(model.contextWindow),
      maxTokens:
        model.maxTokens === null || model.maxTokens === undefined
          ? ""
          : String(model.maxTokens),
      efforts: Array.isArray(model.efforts) ? model.efforts.join(",") : "",
      ...(() => {
        const input = normalizeModelInput((model as ProviderModelEntry).input);
        return input !== undefined && input.length > 0 ? { input } : {};
      })(),
    })),
  };
}

export function parseEfforts(raw: string): string[] {
  const out: string[] = [];
  for (const part of raw.split(/[\s,]+/)) {
    const value = part.trim();
    if (value && !out.includes(value)) out.push(value);
  }
  return out;
}

export function isAllowedBaseURL(raw: string): boolean {
  const url = raw.trim();
  if (!url || url.length > MAX_URL_LEN || CONTROL_RE.test(url)) return false;
  if (url.includes("?") || url.includes("#")) return false;
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return false;
  }
  if (parsed.username || parsed.password || parsed.search || parsed.hash) return false;
  if (parsed.protocol === "https:") return Boolean(parsed.hostname);
  if (parsed.protocol === "http:") {
    return parsed.hostname === "localhost" || parsed.hostname === "127.0.0.1";
  }
  return false;
}

export function parsePositiveInt(raw: string): number | undefined | null {
  const text = raw.trim();
  if (!text) return undefined;
  const value = Number(text);
  if (!Number.isInteger(value) || value <= 0) return null;
  return value;
}

/** Client-side validation matching the watch.py contract (returns safe messages only). */
export function validateProviderDraft(
  draft: ProviderDraft,
  opts: { requireBaseURL?: boolean } = {},
): string[] {
  const errors: string[] = [];
  const id = draft.id.trim();
  if (!id) errors.push("Provider id is required");
  else if (id.length > 64 || !PROVIDER_ID_RE.test(id) || id.includes("..")) {
    errors.push("Provider id: alphanumeric start, letters/digits/._- only (max 64)");
  }
  if (draft.displayName.trim().length > 120) errors.push("Display name too long (max 120)");
  const api = draft.api.trim();
  if (api && api !== SUPPORTED_PROVIDER_API) {
    errors.push(`Only ${SUPPORTED_PROVIDER_API} supported`);
  }
  const baseURL = draft.baseURL.trim();
  if (!baseURL && opts.requireBaseURL) errors.push("Base URL is required");
  if (baseURL && !isAllowedBaseURL(baseURL)) {
    errors.push("Base URL must be https:// (http:// only for localhost/127.0.0.1)");
  }
  const env = draft.apiKeyEnv.trim();
  if (env && (env.length > 128 || !API_KEY_ENV_RE.test(env))) {
    errors.push("API key env ref must match [A-Za-z_][A-Za-z0-9_]* (name only)");
  }
  if (draft.reasoning.trim().length > 32) errors.push("Reasoning default too long (max 32)");
  if (draft.models.length === 0) errors.push("Add a model");
  if (draft.models.length > MAX_MODELS_PER_PROVIDER) {
    errors.push(`Too many models (max ${MAX_MODELS_PER_PROVIDER})`);
  }
  const seen = new Set<string>();
  for (const model of draft.models) {
    const mid = model.id.trim();
    if (!mid) {
      errors.push("Model id required");
      continue;
    }
    if (mid.length > MAX_MODEL_ID_LEN || CONTROL_RE.test(mid) || /\s/.test(mid) || mid.includes(":") || mid.includes("..")) {
      errors.push(`Model id "${mid.slice(0, 40)}" invalid`);
    }
    if (seen.has(mid)) errors.push(`Duplicate model id: ${mid}`);
    seen.add(mid);
    if (model.name.trim().length > 120) errors.push(`Model ${mid}: name too long`);
    if (parsePositiveInt(model.contextWindow) === null) {
      errors.push(`Model ${mid}: context window must be positive`);
    }
    if (parsePositiveInt(model.maxTokens) === null) {
      errors.push(`Model ${mid}: max tokens must be positive`);
    }
    const efforts = parseEfforts(model.efforts);
    if (efforts.length > 16) errors.push(`Model ${mid}: too many efforts (max 16)`);
    for (const effort of efforts) {
      if (effort.length > 32 || !EFFORT_RE.test(effort)) {
        errors.push(`Model ${mid}: invalid effort "${effort.slice(0, 32)}"`);
      }
    }
    if (model.input !== undefined) {
      if (!Array.isArray(model.input) || model.input.length === 0) {
        errors.push(`Model ${mid}: input must list at least one of text/image`);
      } else {
        for (const item of model.input) {
          if (typeof item !== "string" || !item.trim()) {
            errors.push(`Model ${mid}: input entries must be text or image`);
            continue;
          }
          const normalized = item.trim().toLowerCase();
          if (normalized !== "text" && normalized !== "image") {
            errors.push(`Model ${mid}: unsupported input modality "${item.slice(0, 32)}"`);
          }
        }
      }
    }
  }
  return errors;
}

/** Convert a validated draft into the whitelisted overlay shape (empty optionals omitted). */
export function draftToOverlay(draft: ProviderDraft): OverlayProviderConfig {
  const out: OverlayProviderConfig = { models: [] };
  const displayName = draft.displayName.trim();
  if (displayName) out.displayName = displayName;
  out.api = draft.api.trim() || SUPPORTED_PROVIDER_API;
  const baseURL = draft.baseURL.trim();
  if (baseURL) out.baseURL = baseURL;
  const apiKeyEnv = draft.apiKeyEnv.trim();
  if (apiKeyEnv) out.apiKeyEnv = apiKeyEnv;
  const reasoning = draft.reasoning.trim();
  if (reasoning) out.reasoning = reasoning;
  out.models = draft.models.map((model) => {
    const entry: ProviderModelEntry = { id: model.id.trim() };
    const name = model.name.trim();
    if (name) entry.name = name;
    const cw = parsePositiveInt(model.contextWindow);
    if (typeof cw === "number") entry.contextWindow = cw;
    const maxTokens = parsePositiveInt(model.maxTokens);
    if (typeof maxTokens === "number") entry.maxTokens = maxTokens;
    const efforts = parseEfforts(model.efforts);
    if (efforts.length > 0) entry.efforts = efforts;
    if (model.input !== undefined) {
      const input = normalizeModelInput(model.input);
      if (input !== undefined && input.length > 0) entry.input = input;
    }
    return entry;
  });
  return out;
}

export function overlayProvidersOf(
  catalog: ModelsCatalogResponse | null | undefined,
): Record<string, OverlayProviderConfig> {
  const providers = catalog?.overlay?.providers;
  if (!providers || typeof providers !== "object" || Array.isArray(providers)) return {};
  const out: Record<string, OverlayProviderConfig> = {};
  for (const [id, value] of Object.entries(providers)) {
    if (value && typeof value === "object" && !Array.isArray(value)) {
      out[id] = value as OverlayProviderConfig;
    }
  }
  return out;
}

export interface ModelChoice {
  spec: string;
  label: string;
  efforts: string[];
}

/** Flatten the merged catalog into provider/model choices for the switch control. */
export function workerModelChoices(catalog: ModelsCatalogResponse | null | undefined): ModelChoice[] {
  if (!catalog) return [];
  const out: ModelChoice[] = [];
  const seen = new Set<string>();
  const add = (provider: string, model: string, name: string | null | undefined, efforts: unknown): void => {
    if (!provider || !model) return;
    const spec = `${provider}/${model}`;
    if (seen.has(spec)) return;
    seen.add(spec);
    const list = Array.isArray(efforts)
      ? efforts.filter((e): e is string => typeof e === "string" && e.length > 0)
      : [];
    out.push({ spec, label: name ? `${spec} — ${name}` : spec, efforts: list });
  };
  const providers = catalog.providers ?? [];
  if (providers.length > 0) {
    for (const provider of providers) {
      for (const model of provider.models ?? []) {
        add(provider.id, model.id, model.name, model.efforts);
      }
    }
  } else {
    for (const model of catalog.models ?? []) {
      add(model.provider, model.model, model.name, model.efforts);
    }
  }
  return out;
}

/** Build the `provider/model[:effort]` spec sent to POST /api/models/switch. */
export function switchSpec(baseSpec: string, effort?: string): string {
  const base = baseSpec.trim();
  const suffix = (effort ?? "").trim();
  return suffix ? `${base}:${suffix}` : base;
}

/** Extract safe, human-readable error lines from ApiError payloads (never dumps raw payloads). */
export function extractErrorMessages(error: unknown): string[] {
  const out: string[] = [];
  const add = (value: unknown, prefix = ""): void => {
    if (typeof value !== "string") return;
    const clean = value.replace(CONTROL_RE, " ").trim().slice(0, 300);
    if (!clean) return;
    const line = prefix ? `${prefix}: ${clean}` : clean;
    if (!out.includes(line)) out.push(line);
  };
  const record =
    error && typeof error === "object"
      ? (error as Record<string, unknown>)
      : null;
  const payload =
    record && record.payload && typeof record.payload === "object"
      ? (record.payload as Record<string, unknown>)
      : record;
  if (payload) {
    if (Array.isArray(payload.fieldErrors)) {
      for (const item of payload.fieldErrors) {
        if (item && typeof item === "object") {
          const field = item as Record<string, unknown>;
          add(field.message, typeof field.path === "string" ? field.path : "");
        }
      }
    }
    add(payload.error);
    if (out.length === 0) add(payload.message);
  }
  if (out.length === 0 && error instanceof Error) add(error.message);
  if (out.length === 0 && typeof error === "string") add(error);
  return out.length > 0 ? out.slice(0, 12) : ["Request failed"];
}
