import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  ApiError,
  fetchModelsCatalog,
  saveModelsConfig,
  switchWorkerModel,
} from "../../src/api/client";
import { ProvidersModelsPanel } from "../../src/components/models/ProvidersModelsPanel";
import {
  draftToOverlay,
  emptyProviderDraft,
  extractErrorMessages,
  isAllowedBaseURL,
  modelHasVision,
  normalizeModelInput,
  overlayProvidersOf,
  parseEfforts,
  providerToDraft,
  switchSpec,
  toggleVisionInput,
  validateProviderDraft,
  workerModelChoices,
  type ProviderDraft,
} from "../../src/lib/modelsCatalog";
import type { ModelsCatalogResponse } from "../../src/types";

afterEach(() => {
  vi.unstubAllGlobals();
});

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function draft(overrides: Partial<ProviderDraft> = {}): ProviderDraft {
  return {
    id: "acme",
    displayName: "Acme",
    api: "openai-completions",
    baseURL: "https://api.acme.test/v1",
    apiKeyEnv: "ACME_API_KEY",
    reasoning: "low",
    models: [
      { id: "m1", name: "Model One", contextWindow: "128000", maxTokens: "4096", efforts: "low, high" },
    ],
    ...overrides,
  };
}

const catalogFixture: ModelsCatalogResponse = {
  ok: true,
  dshHome: "/tmp/dsh",
  profilesScanned: ["headless"],
  defaultModel: { provider: "acme", model: "m1", reasoningEffort: "low", spec: "acme/m1:low" },
  providers: [
    {
      id: "acme",
      displayName: "<b>Acme</b>",
      api: "openai-completions",
      baseURL: "https://api.acme.test/v1",
      apiKeyEnv: "ACME_API_KEY",
      reasoning: "low",
      source: "profile",
      models: [
        {
          id: "m1",
          name: "Model One",
          contextWindow: 128000,
          maxTokens: 4096,
          efforts: ["low", "high"],
          input: ["text", "image"],
        },
      ],
    },
    {
      id: "custom",
      displayName: "Custom",
      baseURL: "https://custom.test/v1",
      apiKeyEnv: "CUSTOM_API_KEY",
      source: "overlay",
      overridden: true,
      models: [{ id: "c1", efforts: ["low"] }],
    },
  ],
  models: [],
  workers: [{ name: "aria", model: "acme/m1:low", state: "waiting", role: "auditor", backend: "native" }],
  overlay: {
    providers: {
      custom: {
        displayName: "Custom",
        baseURL: "https://custom.test/v1",
        apiKeyEnv: "CUSTOM_API_KEY",
        models: [{ id: "c1", efforts: ["low"] }],
      },
    },
  },
};

describe("providers/models draft helpers", () => {
  it("round-trips provider info to draft and emits only whitelisted overlay fields", () => {
    const source = catalogFixture.providers?.[0];
    expect(source).toBeDefined();
    const converted = providerToDraft(source!);
    expect(converted).toMatchObject({
      id: "acme",
      displayName: "<b>Acme</b>",
      baseURL: "https://api.acme.test/v1",
      apiKeyEnv: "ACME_API_KEY",
      reasoning: "low",
    });
    expect(converted.models[0]).toMatchObject({
      id: "m1",
      contextWindow: "128000",
      maxTokens: "4096",
      efforts: "low,high",
    });
    const overlay = draftToOverlay({
      ...converted,
      models: [
        {
          id: "m1",
          name: "Model One",
          contextWindow: "128000",
          maxTokens: "",
          efforts: "low, high, low",
        },
      ],
      // Extra runtime-only props must never leak into the overlay payload.
      ...({ apiKey: "SECRET", headers: { Authorization: "Bearer SECRET" } } as Record<string, unknown>),
    });
    expect(overlay).toEqual({
      displayName: "<b>Acme</b>",
      api: "openai-completions",
      baseURL: "https://api.acme.test/v1",
      apiKeyEnv: "ACME_API_KEY",
      reasoning: "low",
      models: [{ id: "m1", name: "Model One", contextWindow: 128000, efforts: ["low", "high"] }],
    });
    expect(JSON.stringify(overlay)).not.toContain("SECRET");
    expect(JSON.stringify(overlay)).not.toContain("headers");
    const defaulted = draftToOverlay(draft({ api: "" }));
    expect(defaulted.api).toBe("openai-completions");
  });

  it("round-trips per-model dsh input modalities and vision checkbox toggles", () => {
    const source = catalogFixture.providers?.[0];
    const converted = providerToDraft(source!);
    expect(converted.models[0]?.input).toEqual(["text", "image"]);
    expect(converted.models[0] && modelHasVision(converted.models[0].input)).toBe(true);

    const visionOverlay = draftToOverlay({
      ...converted,
      models: [
        {
          id: "m1",
          name: "Model One",
          contextWindow: "128000",
          maxTokens: "4096",
          efforts: "low, high",
          input: ["text", "image"],
        },
      ],
    });
    expect(visionOverlay.models[0]?.input).toEqual(["text", "image"]);

    const off = toggleVisionInput(["text", "image"], false);
    expect(off).toEqual(["text"]);
    expect(modelHasVision(off)).toBe(false);
    const on = toggleVisionInput(off, true);
    expect(on).toEqual(["text", "image"]);
    expect(toggleVisionInput(undefined, true)).toEqual(["text", "image"]);
    expect(toggleVisionInput([], false)).toEqual(["text"]);
    expect(normalizeModelInput(["image", "text", "image", "audio"])).toEqual(["image", "text"]);
    expect(normalizeModelInput("image")).toBeUndefined();

    const fresh = emptyProviderDraft("p");
    expect(fresh.models[0]?.input).toEqual(["text"]);
    expect(draftToOverlay(fresh).models[0]?.input).toEqual(["text"]);

    // Existing profile input values are preserved through draft -> overlay.
    const textOnly = providerToDraft({ id: "p", models: [{ id: "t1", input: ["text"] }] });
    expect(textOnly.models[0]?.input).toEqual(["text"]);
    expect(
      draftToOverlay({
        ...textOnly,
        models: [{ ...textOnly.models[0]!, input: ["text"] }],
      }).models[0]?.input,
    ).toEqual(["text"]);

    expect(normalizeModelInput(["text", "text"])).toEqual(["text"]);
    expect(
      draftToOverlay({
        ...converted,
        models: [{ ...converted.models[0]!, input: ["text", "text" as never] }],
      }).models[0]?.input,
    ).toEqual(["text"]);
    expect(
      validateProviderDraft(
        draft({
          models: [
            {
              id: "m1",
              name: "Model One",
              contextWindow: "128000",
              maxTokens: "4096",
              efforts: "low",
              input: [],
            },
          ],
        }),
      ).join(" "),
    ).toMatch(/at least one/);
    expect(
      validateProviderDraft(
        draft({
          models: [
            {
              id: "m1",
              name: "Model One",
              contextWindow: "128000",
              maxTokens: "4096",
              efforts: "low",
              input: ["audio" as never],
            },
          ],
        }),
      ).join(" "),
    ).toMatch(/unsupported input modality/);
  });

  it("validates ids, env refs, URLs, models and efforts", () => {
    expect(validateProviderDraft(draft())).toEqual([]);
    expect(validateProviderDraft(emptyProviderDraft(""), { requireBaseURL: true }).length).toBeGreaterThan(0);
    expect(validateProviderDraft(draft({ baseURL: "http://example.com/v1" })).join(" ")).toMatch(/https/);
    expect(validateProviderDraft(draft({ baseURL: "javascript:alert(1)" })).join(" ")).toMatch(/Base URL/);
    expect(validateProviderDraft(draft({ baseURL: "file:///etc/passwd" })).join(" ")).toMatch(/Base URL/);
    expect(validateProviderDraft(draft({ baseURL: "https://api.example.com/v1?key=1" })).join(" ")).toMatch(/Base URL/);
    expect(validateProviderDraft(draft({ baseURL: "https://api.example.com/v1#frag" })).join(" ")).toMatch(/Base URL/);
    expect(validateProviderDraft(draft({ baseURL: "https://user:pass@api.example.com/v1" })).join(" ")).toMatch(/Base URL/);
    expect(isAllowedBaseURL("https://api.example.com/v1")).toBe(true);
    expect(isAllowedBaseURL("http://localhost:9000/v1")).toBe(true);
    expect(isAllowedBaseURL("http://127.0.0.1:9000/v1")).toBe(true);
    expect(isAllowedBaseURL("http://localhost.evil.com/v1")).toBe(false);
    expect(isAllowedBaseURL("https://api.example.com/v1?x=1")).toBe(false);
    expect(isAllowedBaseURL("https://api.example.com/v1#x")).toBe(false);
    expect(isAllowedBaseURL("https://user@api.example.com/v1")).toBe(false);
    expect(validateProviderDraft(draft({ apiKeyEnv: "sk-live-secret-value" })).join(" ")).toMatch(/env ref/);
    expect(validateProviderDraft(draft({ apiKeyEnv: "KEY=VALUE" })).join(" ")).toMatch(/env ref/);
    expect(validateProviderDraft(draft({ apiKeyEnv: "" }))).toEqual([]);
    expect(validateProviderDraft(draft({ id: "bad id" })).join(" ")).toMatch(/Provider id/);
    expect(validateProviderDraft(draft({ id: "a".repeat(65) })).join(" ")).toMatch(/Provider id/);
    for (const unsupported of ["made-up-api", "other-protocol", "legacy-chat", "totally-made-up"]) {
      expect(validateProviderDraft(draft({ api: unsupported })).join(" ")).toMatch(/openai-completions/);
    }
    expect(
      validateProviderDraft(
        draft({
          models: [
            { id: "m1", name: "", contextWindow: "0", maxTokens: "-1", efforts: "" },
            { id: "m1", name: "", contextWindow: "", maxTokens: "", efforts: "" },
          ],
        }),
      ).join(" "),
    ).toMatch(/Duplicate model id/);
    expect(parseEfforts("low, high low  xhigh")).toEqual(["low", "high", "xhigh"]);
    expect(
      validateProviderDraft(
        draft({ models: [{ id: "bad:id", name: "", contextWindow: "", maxTokens: "", efforts: "" }] }),
      ).join(" "),
    ).toMatch(/invalid/);
  });

  it("builds worker model choices and provider/model[:effort] switch specs", () => {
    const choices = workerModelChoices(catalogFixture);
    expect(choices.map((c) => c.spec)).toEqual(["acme/m1", "custom/c1"]);
    expect(choices[0]?.efforts).toEqual(["low", "high"]);
    expect(switchSpec("acme/m1", "low")).toBe("acme/m1:low");
    expect(switchSpec("acme/m1", "")).toBe("acme/m1");
    expect(workerModelChoices(null)).toEqual([]);
    const fallback = workerModelChoices({
      models: [{ id: "p/m", provider: "p", model: "m", name: "M", efforts: ["max"] }],
    });
    expect(fallback).toEqual([{ spec: "p/m", label: "p/m — M", efforts: ["max"] }]);
  });

  it("reads safe overlay providers and extracts safe field errors without echoing secrets", () => {
    expect(Object.keys(overlayProvidersOf(catalogFixture))).toEqual(["custom"]);
    expect(overlayProvidersOf(null)).toEqual({});
    const err = new ApiError(400, "Validation failed", {
      error: "Validation failed",
      fieldErrors: [{ path: "providers.acme.baseURL", message: "must be https" }],
      apiKey: "SECRET-VALUE",
    });
    const messages = extractErrorMessages(err);
    expect(messages).toContain("providers.acme.baseURL: must be https");
    expect(messages).toContain("Validation failed");
    expect(messages.join(" ")).not.toContain("SECRET-VALUE");
    expect(extractErrorMessages(new Error("boom"))).toEqual(["boom"]);
  });
});

describe("providers/models API client", () => {
  it("uses GET /api/models, POST /api/models/config and POST /api/models/switch with contract bodies", async () => {
    const calls: Array<{ url: string; init?: RequestInit }> = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        calls.push({ url: String(input), init });
        return jsonResponse({ ok: true, switched: [{ name: "aria", model: "acme/m1:low" }] });
      }),
    );
    await fetchModelsCatalog();
    await saveModelsConfig({
      action: "save",
      providers: { acme: { baseURL: "https://api.acme.test/v1", apiKeyEnv: "ACME_API_KEY", models: [{ id: "m1" }] } },
    });
    await saveModelsConfig({ action: "delete_provider", provider: "acme" });
    await saveModelsConfig({ action: "reset" });
    await switchWorkerModel("aria,bundle", "acme/m1:low");

    expect(calls.map((c) => c.url)).toEqual([
      "/api/models",
      "/api/models/config",
      "/api/models/config",
      "/api/models/config",
      "/api/models/switch",
    ]);
    expect(calls[0]?.init?.method).toBeUndefined();
    expect(calls[1]?.init?.method).toBe("POST");
    expect(JSON.parse(String(calls[1]?.init?.body))).toMatchObject({ action: "save" });
    expect(JSON.parse(String(calls[2]?.init?.body))).toEqual({ action: "delete_provider", provider: "acme" });
    expect(JSON.parse(String(calls[3]?.init?.body))).toEqual({ action: "reset" });
    expect(JSON.parse(String(calls[4]?.init?.body))).toEqual({ selector: "aria,bundle", model: "acme/m1:low" });
  });

  it("surfaces API validation errors as ApiError with fieldErrors intact", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        jsonResponse(
          {
            error: "Validation failed",
            fieldErrors: [{ path: "providers.acme.apiKeyEnv", message: "must be an env name" }],
          },
          400,
        ),
      ),
    );
    let caught: unknown;
    try {
      await saveModelsConfig({ action: "reset" });
    } catch (err) {
      caught = err;
    }
    expect(caught).toBeInstanceOf(ApiError);
    expect((caught as ApiError).status).toBe(400);
    expect(extractErrorMessages(caught)).toContain("providers.acme.apiKeyEnv: must be an env name");
  });
});

describe("ProvidersModelsPanel SSR render", () => {
  it("renders providers, model choices, workers and assignments without secret inputs", () => {
    const html = renderToStaticMarkup(
      createElement(ProvidersModelsPanel, {
        open: true,
        onClose: () => {},
        initialCatalog: catalogFixture,
      }),
    );
    expect(html).toContain('role="dialog"');
    expect(html).toContain("Providers &amp; Models");
    expect(html).toContain("env: ACME_API_KEY");
    expect(html).toContain("acme");
    expect(html).toContain("vision");
    expect(html).toContain("acme/m1:low");
    expect(html).toContain("Switch all");
    expect(html).toContain("Add provider");
    expect(html).toContain("aria");
    expect(html).toContain("Remove");
    // Provider names are escaped as text (no HTML injection).
    expect(html).toContain("&lt;b&gt;Acme&lt;/b&gt;");
    expect(html).not.toContain("<b>Acme</b>");
    // No API key value input anywhere in the panel.
    expect(html).not.toContain('type="password"');
    expect(html).not.toContain("sk-live");
  });

  it("renders nothing when closed", () => {
    const html = renderToStaticMarkup(
      createElement(ProvidersModelsPanel, { open: false, onClose: () => {} }),
    );
    expect(html).toBe("");
  });
});
