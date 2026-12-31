/**
 * Independent vision QA matrix (tess): model `input` modalities helpers/UI
 * contracts + attachment batch/upload edge cases + PostCard thumbnail safety.
 * Complements aria's providersModels.test.ts and lyra's attachmentsUi.test.ts.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import {
  ATTACHMENT_MAX_BYTES,
  ATTACHMENT_MAX_COUNT,
  ATTACHMENT_MAX_TOTAL_BYTES,
  uploadAttachment,
  validateAttachmentBatch,
} from "../../src/api/client";
import { PostCard } from "../../src/components/board/PostCard";
import {
  draftToOverlay,
  emptyProviderDraft,
  modelHasVision,
  normalizeModelInput,
  providerToDraft,
  toggleVisionInput,
  validateProviderDraft,
} from "../../src/lib/modelsCatalog";
import type { PostAttachment } from "../../src/types";
import { makePost } from "./helpers";

const MIB = 1024 * 1024;
const ATT_ID = "b".repeat(32);

function att(over: Partial<PostAttachment> = {}): PostAttachment {
  return {
    id: ATT_ID,
    filename: "shot.png",
    mediaType: "image/png",
    size: 1234,
    url: `/api/attachments/${ATT_ID}`,
    ...over,
  };
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("vision mode: model input modality helpers", () => {
  it("normalizes case/whitespace/dedupe and toggles [text] <-> [text,image] safely", () => {
    expect(normalizeModelInput([" Text ", "IMAGE", "text"])).toEqual(["text", "image"]);
    expect(normalizeModelInput(["", "audio"])).toEqual([]);
    expect(normalizeModelInput(null)).toBeUndefined();
    expect(modelHasVision(["text", "image"])).toBe(true);
    expect(modelHasVision(["text"])).toBe(false);
    expect(toggleVisionInput(["text"], true)).toEqual(["text", "image"]);
    expect(toggleVisionInput(["text", "image"], false)).toEqual(["text"]);
    expect(toggleVisionInput(["image"], false)).toEqual(["text"]);
    expect(toggleVisionInput(["image"], true)).toEqual(["text", "image"]);
    expect(toggleVisionInput(undefined, true)).toEqual(["text", "image"]);
  });

  it("validates input modalities with actionable messages and preserves profile fields", () => {
    const base = emptyProviderDraft("acme");
    base.displayName = "Acme";
    base.baseURL = "https://api.example.com/v1";
    base.models = [
      { id: "m1", name: "M1", contextWindow: "128000", maxTokens: "8192", efforts: "low,high", input: ["text", "image"] },
      { id: "m2", name: "M2", contextWindow: "", maxTokens: "", efforts: "", input: ["text"] },
    ];
    expect(validateProviderDraft(base, { requireBaseURL: true })).toEqual([]);

    const withEmpty: typeof base = {
      ...base,
      models: base.models.map((m, i) => (i === 0 ? { ...m, input: [] } : m)),
    };
    expect(validateProviderDraft(withEmpty).join(" ")).toMatch(/at least one of text\/image/);

    const withAudio: typeof base = {
      ...base,
      models: base.models.map((m, i) => (i === 0 ? { ...m, input: ["text", "audio"] as never } : m)),
    };
    expect(validateProviderDraft(withAudio).join(" ")).toMatch(/unsupported input modality/);

    const withNonList: typeof base = {
      ...base,
      models: base.models.map((m, i) => (i === 0 ? { ...m, input: "text" as never } : m)),
    };
    expect(validateProviderDraft(withNonList).join(" ")).toMatch(/input must list/);

    const draft = providerToDraft({
      id: "acme",
      displayName: "Acme",
      api: "openai-completions",
      baseURL: "https://api.example.com/v1",
      models: [
        {
          id: "m1",
          name: "M1",
          input: ["TEXT", "image", "text"] as unknown as ("text" | "image")[],
          contextWindow: 128000,
          maxTokens: 8192,
        },
      ],
    });
    expect(draft.id).toBe("acme");
    expect(draft.models[0]?.input).toEqual(["text", "image"]);
    const overlay = draftToOverlay(draft);
    expect(overlay.models[0]?.input).toEqual(["text", "image"]);
    expect(overlay.displayName).toBe("Acme");

    const noInput = providerToDraft({ id: "p2", models: [{ id: "plain" }] });
    expect(noInput.models[0]?.input).toBeUndefined();
    expect("input" in (draftToOverlay(noInput).models[0] ?? {})).toBe(false);
  });
});

describe("vision mode: attachment pre-check boundaries", () => {
  it("matches 10 MiB/image, 4 images/post, 20 MiB total caps exactly", () => {
    expect(ATTACHMENT_MAX_BYTES).toBe(10 * MIB);
    expect(ATTACHMENT_MAX_COUNT).toBe(4);
    expect(ATTACHMENT_MAX_TOTAL_BYTES).toBe(20 * MIB);
    expect(validateAttachmentBatch([{ type: "image/png", size: 10 * MIB }])).toBeNull();
    expect(validateAttachmentBatch([{ type: "image/png", size: 10 * MIB + 1 }])).toMatch(/10 MB/);
    expect(
      validateAttachmentBatch([
        { type: "image/png", size: 10 * MIB },
        { type: "image/jpeg", size: 10 * MIB },
      ]),
    ).toBeNull();
    expect(
      validateAttachmentBatch([
        { type: "image/png", size: 10 * MIB },
        { type: "image/jpeg", size: 10 * MIB + 1 },
      ]),
    ).toMatch(/10 MB|20 MB/);
    expect(
      validateAttachmentBatch([{ type: "image/webp", size: 5 * MIB }], 0, 15 * MIB),
    ).toBeNull();
    expect(
      validateAttachmentBatch([{ type: "image/webp", size: 5 * MIB + 1 }], 0, 15 * MIB),
    ).toMatch(/20 MB/);
    expect(
      validateAttachmentBatch(Array.from({ length: 2 }, () => ({ type: "image/gif", size: 1 })), 3, 0),
    ).toMatch(/Too many images/);
    expect(validateAttachmentBatch([{ type: "IMAGE/PNG", size: 1 }])).toMatch(/PNG, JPEG, WebP, or GIF/);
  });
});

describe("vision mode: uploadAttachment edge behavior", () => {
  it("sends encoded X-Attachment-Name, accepts 200/201, propagates abort, rejects bad response", async () => {
    const file = new File([new Uint8Array([1, 2, 3])], "../写真 <x>.png", { type: "image/png" });
    const fetchMock = vi.fn(async () =>
      new Response(JSON.stringify({ ok: true, attachment: att() }), {
        status: 201,
        headers: { "Content-Type": "application/json" },
      }),
    );
    vi.stubGlobal("fetch", fetchMock);
    await expect(uploadAttachment(file)).resolves.toEqual(att());
    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect((init.headers as Record<string, string>)["X-Attachment-Name"]).toBe(
      encodeURIComponent("../写真 <x>.png"),
    );
    expect(init.method).toBe("POST");
    expect(init.body).toBe(file);

    // 200 is also accepted (contract alignment tolerance).
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify({ ok: true, attachment: att() }), { status: 200 })),
    );
    await expect(uploadAttachment(file)).resolves.toEqual(att());

    // AbortError must propagate untouched (caller distinguishes abort vs failure).
    const abort = new DOMException("aborted", "AbortError");
    vi.stubGlobal("fetch", vi.fn(async () => { throw abort; }));
    await expect(uploadAttachment(file)).rejects.toBe(abort);

    // Missing attachment id in a 2xx response is an error.
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ ok: true }), { status: 201 })));
    await expect(uploadAttachment(file)).rejects.toThrow(/invalid upload response/);

    // 413 maps to the 10 MB message.
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(JSON.stringify({ ok: false, code: "attachment_too_large", error: "raw" }), { status: 413 }),
      ),
    );
    await expect(uploadAttachment(file)).rejects.toThrow("Image too large (max 10 MB).");
  });
});

describe("vision mode: PostCard attachment safety", () => {
  it("slices to 4, filters malformed entries, escapes filenames, and blocks non-API URLs", () => {
    const evilName = '"><img src=x onerror=alert(1)>';
    const id = 'x" onerror="alert(1)';
    const html = renderToStaticMarkup(
      createElement(PostCard, {
        post: makePost(1, {
          text: "attachments",
          attachments: [
            null as never,
            att({ filename: evilName }),
            att({ id: "c".repeat(32), url: "javascript:alert(1)", filename: "js.png" }),
            att({ id: "d".repeat(32), url: "//evil.example/x.png", filename: "sneaky.png" }),
            att({ id, url: "data:image/png;base64,AAAA", filename: "weird.png" }),
          ],
        }),
        operator: { name: "operator", role: "owner" },
      }),
    );
    // Null entries are filtered and all 4 valid entries render.
    expect((html.match(/class="post-att"/g) ?? []).length).toBe(4);
    expect(html).not.toContain("javascript:");
    expect(html).not.toContain("evil.example");
    expect(html).not.toContain("data:image");
    expect(html).not.toContain("<img src=x onerror=");
    expect(html).toContain("&lt;img src=x onerror=alert(1)&gt;");
    // Fallback URL route uses encodeURIComponent(id) for weird ids.
    expect(html).toContain(`/api/attachments/${encodeURIComponent(id)}`);
    // Every rendered thumbnail still has the safe link/image attributes.
    expect(html).not.toContain('target="_self"');
    expect(html).toContain('loading="lazy"');
    expect(html).toContain('decoding="async"');
    expect(html).toContain('rel="noopener noreferrer"');
  });
});
