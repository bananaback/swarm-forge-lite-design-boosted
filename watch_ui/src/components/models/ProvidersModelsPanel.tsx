import { useCallback, useEffect, useMemo, useState } from "react";
import {
  fetchModelsCatalog,
  saveModelsConfig,
  switchWorkerModel,
} from "../../api/client";
import {
  draftToOverlay,
  emptyProviderDraft,
  extractErrorMessages,
  overlayProvidersOf,
  modelHasVision,
  providerToDraft,
  switchSpec,
  toggleVisionInput,
  validateProviderDraft,
  workerModelChoices,
  MAX_PROVIDERS,
  SUPPORTED_PROVIDER_API,
  type DraftModel,
  type ProviderDraft,
} from "../../lib/modelsCatalog";
import type {
  ModelsCatalogResponse,
  ModelsConfigRequest,
  OverlayProviderConfig,
  ProviderCatalogEntry,
} from "../../types";
import "./providersModels.css";

export interface ProvidersModelsPanelProps {
  open: boolean;
  onClose: () => void;
  /** Optional seed for SSR/tests; the live app fetches GET /api/models on open. */
  initialCatalog?: ModelsCatalogResponse | null;
}

export function ProvidersModelsPanel({ open, onClose, initialCatalog = null }: ProvidersModelsPanelProps) {
  const [catalog, setCatalog] = useState<ModelsCatalogResponse | null>(initialCatalog);
  const [overlay, setOverlay] = useState<Record<string, OverlayProviderConfig>>(() =>
    overlayProvidersOf(initialCatalog),
  );
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [errors, setErrors] = useState<string[]>([]);
  const [notice, setNotice] = useState("");
  const [editing, setEditing] = useState<{ isNew: boolean; draft: ProviderDraft } | null>(null);
  const [selected, setSelected] = useState<Record<string, boolean>>({});
  const [switchBase, setSwitchBase] = useState("");
  const [switchEffort, setSwitchEffort] = useState("");

  const applyCatalog = useCallback((data: ModelsCatalogResponse | null | undefined): void => {
    if (!data) return;
    setCatalog(data);
    setOverlay(overlayProvidersOf(data));
  }, []);

  const reload = useCallback(async (): Promise<void> => {
    setLoading(true);
    setErrors([]);
    try {
      const data = await fetchModelsCatalog();
      applyCatalog(data);
    } catch (err) {
      setErrors(extractErrorMessages(err));
    } finally {
      setLoading(false);
    }
  }, [applyCatalog]);

  useEffect(() => {
    if (!open) return;
    setErrors([]);
    setNotice("");
    if (initialCatalog) {
      applyCatalog(initialCatalog);
      return;
    }
    void reload();
  }, [open, initialCatalog, reload, applyCatalog]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent): void => {
      if (e.key === "Escape") onClose();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  const choices = useMemo(() => workerModelChoices(catalog), [catalog]);
  const currentChoice = useMemo(
    () => choices.find((c) => c.spec === switchBase) ?? choices[0] ?? null,
    [choices, switchBase],
  );
  const activeBase = currentChoice?.spec ?? "";
  const currentEfforts = currentChoice?.efforts ?? [];
  const activeEffort = currentEfforts.includes(switchEffort)
    ? switchEffort
    : (currentEfforts[0] ?? "");

  const workers = catalog?.workers ?? [];
  const providers = catalog?.providers ?? [];
  const selectedNames = useMemo(
    () => workers.filter((w) => selected[w.name]).map((w) => w.name),
    [workers, selected],
  );

  if (!open) return null;

  const run = async (fn: () => Promise<string>): Promise<void> => {
    if (busy) return;
    setBusy(true);
    setErrors([]);
    setNotice("");
    try {
      const message = await fn();
      setNotice(message);
    } catch (err) {
      setErrors(extractErrorMessages(err));
    } finally {
      setBusy(false);
    }
  };

  const startAdd = (): void => {
    setErrors([]);
    setNotice("");
    setEditing({ isNew: true, draft: emptyProviderDraft() });
  };

  const startEdit = (provider: ProviderCatalogEntry): void => {
    setErrors([]);
    setNotice("");
    setEditing({ isNew: false, draft: providerToDraft(provider) });
  };

  const patchDraft = (patch: Partial<ProviderDraft>): void => {
    setEditing((prev) => (prev ? { ...prev, draft: { ...prev.draft, ...patch } } : prev));
  };

  const patchModel = (index: number, patch: Partial<DraftModel>): void => {
    setEditing((prev) =>
      prev
        ? {
            ...prev,
            draft: {
              ...prev.draft,
              models: prev.draft.models.map((m, i) => (i === index ? { ...m, ...patch } : m)),
            },
          }
        : prev,
    );
  };

  const addModel = (): void => {
    setEditing((prev) =>
      prev
        ? {
            ...prev,
            draft: {
              ...prev.draft,
              models: [
                ...prev.draft.models,
                { id: "", name: "", contextWindow: "", maxTokens: "", efforts: "", input: ["text"] },
              ],
            },
          }
        : prev,
    );
  };

  const removeModel = (index: number): void => {
    setEditing((prev) =>
      prev
        ? { ...prev, draft: { ...prev.draft, models: prev.draft.models.filter((_, i) => i !== index) } }
        : prev,
    );
  };

  const saveEditing = (): void => {
    if (!editing || busy) return;
    const id = editing.draft.id.trim();
    const existing = providers.find((p) => p.id === id);
    const validation = validateProviderDraft(editing.draft, {
      requireBaseURL: editing.isNew || !existing || existing.source !== "profile",
    });
    if (editing.isNew && existing) {
      validation.unshift(`Provider id "${id}" already exists — edit it instead`);
    }
    if (editing.isNew && overlay[id] === undefined && Object.keys(overlay).length >= MAX_PROVIDERS) {
      validation.push(`Too many overlay providers (max ${MAX_PROVIDERS})`);
    }
    if (validation.length > 0) {
      setErrors(validation);
      return;
    }
    const nextOverlay: Record<string, OverlayProviderConfig> = {
      ...overlay,
      [id]: draftToOverlay(editing.draft),
    };
    const payload: Extract<ModelsConfigRequest, { action: "save" }> = {
      action: "save",
      providers: nextOverlay,
    };
    const defaultModel = catalog?.overlay?.defaultModel;
    if (defaultModel !== undefined) payload.defaultModel = defaultModel;
    void run(async () => {
      const res = await saveModelsConfig(payload);
      if (res.ok === false) throw new Error(res.error || "Save failed");
      if (res.catalog) applyCatalog(res.catalog);
      else applyCatalog(await fetchModelsCatalog());
      setEditing(null);
      return `Saved provider "${id}"`;
    });
  };

  const deleteProvider = (id: string): void => {
    if (busy) return;
    if (typeof window !== "undefined" && !window.confirm(`Remove overlay provider "${id}"?`)) return;
    void run(async () => {
      const res = await saveModelsConfig({ action: "delete_provider", provider: id });
      if (res.ok === false) throw new Error(res.error || "Delete failed");
      if (res.catalog) applyCatalog(res.catalog);
      else applyCatalog(await fetchModelsCatalog());
      return `Removed overlay provider "${id}"`;
    });
  };

  const resetOverlay = (): void => {
    if (busy) return;
    if (typeof window !== "undefined" && !window.confirm("Reset the entire provider/model overlay?")) return;
    void run(async () => {
      const res = await saveModelsConfig({ action: "reset" });
      if (res.ok === false) throw new Error(res.error || "Reset failed");
      if (res.catalog) applyCatalog(res.catalog);
      else applyCatalog(await fetchModelsCatalog());
      setEditing(null);
      return "Overlay reset";
    });
  };

  const doSwitch = (selector: string): void => {
    if (!activeBase) {
      setErrors(["Select a target model first"]);
      return;
    }
    if (currentEfforts.length > 0 && !currentEfforts.includes(activeEffort)) {
      setErrors(["Select a valid reasoning effort"]);
      return;
    }
    const spec = switchSpec(activeBase, currentEfforts.length > 0 ? activeEffort : "");
    void run(async () => {
      const res = await switchWorkerModel(selector, spec);
      if (res.ok === false) throw new Error(res.error || "Switch failed");
      applyCatalog(await fetchModelsCatalog());
      const count = res.switched?.length ?? 0;
      return `Switched ${count} worker${count === 1 ? "" : "s"} to ${spec}`;
    });
  };

  const toggleWorker = (name: string): void => {
    setSelected((prev) => ({ ...prev, [name]: !prev[name] }));
  };

  const onSelectBase = (spec: string): void => {
    setSwitchBase(spec);
    const choice = choices.find((c) => c.spec === spec);
    setSwitchEffort(choice?.efforts[0] ?? "");
  };

  return (
    <div
      className="overlay-backdrop pm-backdrop"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="dialog pm-dialog" role="dialog" aria-modal="true" aria-label="Providers & Models">
        <div className="pm-head">
          <strong>Providers &amp; Models</strong>
          <span className="badge">{providers.length} providers</span>
          <span className="badge">{choices.length} models</span>
          <span className="spacer" />
          <button
            type="button"
            className="btn small ghost"
            title="Reload catalog"
            aria-label="Reload catalog"
            disabled={loading || busy}
            onClick={() => void reload()}
          >
            ↻
          </button>
          <button type="button" className="btn small ghost" aria-label="Close" onClick={onClose}>
            ✕
          </button>
        </div>

        <div className="pm-body">
          {errors.length > 0 ? (
            <div className="pm-errors" role="alert">
              {errors.map((msg, i) => (
                <div className="field-error" key={i}>
                  {msg}
                </div>
              ))}
            </div>
          ) : null}
          {notice ? <div className="field-hint pm-notice">{notice}</div> : null}

          {loading && !catalog ? <div className="empty">Loading…</div> : null}
          {catalog ? (
            <>
              <div className="pm-top">
                <span className="field-hint">
                  Default: <code>{catalog.defaultModel?.spec ?? "—"}</code>
                </span>
                <span className="spacer" />
                <button
                  type="button"
                  className="btn small"
                  disabled={busy || Object.keys(overlay).length === 0}
                  onClick={resetOverlay}
                >
                  Reset overlay
                </button>
                <button type="button" className="btn small primary" disabled={busy} onClick={startAdd}>
                  + Add provider
                </button>
              </div>

              {editing ? (
                <div className="pm-editor">
                  <div className="pm-editor-head">
                    <strong>{editing.isNew ? "Add provider" : `Edit ${editing.draft.id}`}</strong>
                    <span className="spacer" />
                    <button type="button" className="btn small ghost" onClick={() => setEditing(null)}>
                      Cancel
                    </button>
                  </div>
                  <div className="pm-grid">
                    <label className="pm-field">
                      <span>ID</span>
                      <input
                        type="text"
                        value={editing.draft.id}
                        readOnly={!editing.isNew}
                        placeholder="id"
                        onChange={(e) => patchDraft({ id: e.target.value })}
                      />
                    </label>
                    <label className="pm-field">
                      <span>Name</span>
                      <input
                        type="text"
                        value={editing.draft.displayName}
                        placeholder="name"
                        onChange={(e) => patchDraft({ displayName: e.target.value })}
                      />
                    </label>
                    <label className="pm-field">
                      <span>API</span>
                      <span className="badge">{SUPPORTED_PROVIDER_API}</span>
                    </label>
                    <label className="pm-field">
                      <span>URL</span>
                      <input
                        type="text"
                        value={editing.draft.baseURL}
                        placeholder="https://..."
                        onChange={(e) => patchDraft({ baseURL: e.target.value })}
                      />
                    </label>
                    <label className="pm-field">
                      <span>Env ref</span>
                      <input
                        type="text"
                        value={editing.draft.apiKeyEnv}
                        placeholder="ENV_NAME"
                        autoComplete="off"
                        spellCheck={false}
                        onChange={(e) => patchDraft({ apiKeyEnv: e.target.value })}
                      />
                    </label>
                    <label className="pm-field">
                      <span>Reasoning</span>
                      <input
                        type="text"
                        value={editing.draft.reasoning}
                        placeholder="low"
                        onChange={(e) => patchDraft({ reasoning: e.target.value })}
                      />
                    </label>
                  </div>
                  <div className="pm-models-edit">
                    {editing.draft.models.map((model, index) => (
                      <div className="pm-model-row" key={index}>
                        <input
                          type="text"
                          placeholder="model id"
                          title="Model id"
                          value={model.id}
                          onChange={(e) => patchModel(index, { id: e.target.value })}
                        />
                        <input
                          type="text"
                          placeholder="display name"
                          title="Display name"
                          value={model.name}
                          onChange={(e) => patchModel(index, { name: e.target.value })}
                        />
                        <input
                          type="number"
                          min={1}
                          step={1}
                          placeholder="context"
                          title="Context window tokens"
                          value={model.contextWindow}
                          onChange={(e) => patchModel(index, { contextWindow: e.target.value })}
                        />
                        <input
                          type="number"
                          min={1}
                          step={1}
                          placeholder="max out"
                          title="Max output tokens"
                          value={model.maxTokens}
                          onChange={(e) => patchModel(index, { maxTokens: e.target.value })}
                        />
                        <input
                          type="text"
                          placeholder="efforts (low,high)"
                          title="Efforts (comma separated)"
                          value={model.efforts}
                          onChange={(e) => patchModel(index, { efforts: e.target.value })}
                        />
                        <label
                          className="pm-vision"
                          title="Vision input (input: [text, image])"
                        >
                          <input
                            type="checkbox"
                            checked={modelHasVision(model.input)}
                            onChange={(e) =>
                              patchModel(index, {
                                input: toggleVisionInput(model.input, e.target.checked),
                              })
                            }
                          />
                          Vision
                        </label>
                        <button
                          type="button"
                          className="btn small danger"
                          title="Remove model"
                          aria-label="Remove model"
                          onClick={() => removeModel(index)}
                        >
                          ✕
                        </button>
                      </div>
                    ))}
                    <button type="button" className="btn small" onClick={addModel}>
                      + Add model
                    </button>
                  </div>
                  <div className="pm-actions">
                    <span className="field-hint">
                      Env ref name only; https:// or localhost http://
                    </span>
                    <span className="spacer" />
                    <button type="button" className="btn small primary" disabled={busy} onClick={saveEditing}>
                      Save provider
                    </button>
                  </div>
                </div>
              ) : null}

              <div className="pm-providers">
                {providers.length === 0 ? (
                  <div className="empty">No providers.</div>
                ) : (
                  providers.map((provider) => (
                    <div className="pm-provider" key={provider.id}>
                      <div className="pm-prov-head">
                        <strong>{provider.displayName || provider.id}</strong>
                        <span className="badge">{provider.id}</span>
                        <span className={`badge${provider.source && provider.source !== "profile" ? " accent" : ""}`}>
                          {provider.source ?? "profile"}
                        </span>
                        {provider.overridden ? <span className="badge warn">overridden</span> : null}
                        <span className="spacer" />
                        <button type="button" className="btn small" disabled={busy} onClick={() => startEdit(provider)}>
                          Edit
                        </button>
                        {overlay[provider.id] !== undefined ? (
                          <button
                            type="button"
                            className="btn small danger"
                            disabled={busy}
                            onClick={() => deleteProvider(provider.id)}
                          >
                            Remove
                          </button>
                        ) : null}
                      </div>
                      <div className="pm-meta">
                        {provider.apiKeyEnv ? (
                          <span className="badge">env: {provider.apiKeyEnv}</span>
                        ) : (
                          <span className="badge warn">no key ref</span>
                        )}
                        {provider.reasoning ? (
                          <span className="badge">reasoning: {provider.reasoning}</span>
                        ) : null}
                        <span className="pm-url" title={provider.baseURL ?? ""}>
                          {provider.baseURL || "(profile base URL)"}
                        </span>
                      </div>
                      <div className="pm-models">
                        {(provider.models ?? []).map((model) => (
                          <span
                            className={`badge${modelHasVision(model.input) ? " vision" : ""}`}
                            key={model.id}
                            title={[
                              model.contextWindow ? `context ${model.contextWindow}` : "",
                              model.maxTokens ? `max ${model.maxTokens}` : "",
                              model.input && model.input.length > 0
                                ? `input ${model.input.join("/")}`
                                : "",
                            ]
                              .filter(Boolean)
                              .join(" · ")}
                          >
                            {model.id}
                            {model.efforts && model.efforts.length > 0
                              ? ` · ${model.efforts.join("/")}`
                              : ""}
                            {modelHasVision(model.input) ? " · vision" : ""}
                          </span>
                        ))}
                      </div>
                    </div>
                  ))
                )}
              </div>

              <div className="pm-section">
                <div className="pm-editor-head">
                  <strong>Workers</strong>
                </div>
                {workers.length === 0 ? (
                  <div className="empty">No workers.</div>
                ) : (
                  <div className="pm-workers">
                    {workers.map((worker) => (
                      <label className="pm-worker" key={worker.name}>
                        <input
                          type="checkbox"
                          checked={Boolean(selected[worker.name])}
                          onChange={() => toggleWorker(worker.name)}
                        />
                        <span className="pm-worker-name">{worker.name}</span>
                        <span className="badge">{worker.state ?? "unknown"}</span>
                        {worker.backend ? <span className="badge">{worker.backend}</span> : null}
                        <span className="pm-worker-model" title={worker.model || "(default)"}>
                          {worker.model || "(default)"}
                        </span>
                      </label>
                    ))}
                  </div>
                )}
                <div className="pm-switch-row">
                  <select
                    aria-label="Target model"
                    value={activeBase}
                    disabled={choices.length === 0 || busy}
                    onChange={(e) => onSelectBase(e.target.value)}
                  >
                    {choices.length === 0 ? <option value="">No models</option> : null}
                    {choices.map((choice) => (
                      <option key={choice.spec} value={choice.spec}>
                        {choice.label}
                      </option>
                    ))}
                  </select>
                  {currentEfforts.length > 0 ? (
                    <select
                      aria-label="Reasoning effort"
                      value={activeEffort}
                      disabled={busy}
                      onChange={(e) => setSwitchEffort(e.target.value)}
                    >
                      {currentEfforts.map((effort) => (
                        <option key={effort} value={effort}>
                          {effort || "default"}
                        </option>
                      ))}
                    </select>
                  ) : null}
                  <button
                    type="button"
                    className="btn small primary"
                    disabled={busy || !activeBase || selectedNames.length === 0}
                    onClick={() => doSwitch(selectedNames.join(","))}
                  >
                    Switch selected ({selectedNames.length})
                  </button>
                  <button
                    type="button"
                    className="btn small"
                    disabled={busy || !activeBase}
                    onClick={() => doSwitch("all")}
                  >
                    Switch all
                  </button>
                </div>
                <div className="field-hint">
                  Writes model assignment only; no wake/spawn.
                </div>
              </div>
            </>
          ) : null}
        </div>
      </div>
    </div>
  );
}
