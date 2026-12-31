/**
 * Vision attachment UI contract tests (lyra):
 *  - batch pre-check mirrors the watcher caps (allowlist, count, 10 MiB/image, 20 MiB total)
 *  - upload helper posts raw bytes to /api/attachments and maps server errors
 *  - Composer renders the hidden image picker + attach control
 *  - PostCard renders explicit lazy thumbnails (never raw markdown HTML) and
 *    refuses non-API urls
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import {
  ATTACHMENT_MEDIA_TYPES,
  uploadAttachment,
  validateAttachmentBatch,
} from "../../src/api/client";
import { Composer } from "../../src/components/board/Composer";
import { PostCard } from "../../src/components/board/PostCard";
import type { PostAttachment } from "../../src/types";
import { makeChannel, makePost, makeWorker } from "./helpers";

const MIB = 1024 * 1024;
const ATT_ID = "a".repeat(32);
const ATT: PostAttachment = {
  id: ATT_ID,
  filename: "photo.png",
  mediaType: "image/png",
  size: 1234,
  url: `/api/attachments/${ATT_ID}`,
};

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("attachment batch pre-check", () => {
  it("accepts the raster allowlist up to 4 images / 10 MiB each / 20 MiB total", () => {
    for (const type of ATTACHMENT_MEDIA_TYPES) {
      expect(validateAttachmentBatch([{ type, size: 1024 }])).toBeNull();
    }
    expect(validateAttachmentBatch([{ type: "image/png", size: 10 * MIB }])).toBeNull();
    expect(
      validateAttachmentBatch(
        Array.from({ length: 2 }, () => ({ type: "image/jpeg", size: 10 * MIB })),
      ),
    ).toBeNull();
  });

  it("rejects unsupported types, count/size overflow, and aggregates existing rail items", () => {
    expect(validateAttachmentBatch([{ type: "image/svg+xml", size: 10 }])).toMatch(/PNG, JPEG, WebP, or GIF/);
    expect(validateAttachmentBatch([{ type: "application/pdf", size: 10 }])).toMatch(/PNG, JPEG, WebP, or GIF/);
    expect(validateAttachmentBatch([{ type: "image/png", size: 10 * MIB + 1 }])).toMatch(/10 MB/);
    expect(
      validateAttachmentBatch(Array.from({ length: 5 }, () => ({ type: "image/png", size: 10 }))),
    ).toMatch(/Too many images/);
    expect(
      validateAttachmentBatch(
        [{ type: "image/png", size: 10 }, { type: "image/png", size: 10 }],
        3,
        0,
      ),
    ).toMatch(/Too many images/);
    expect(
      validateAttachmentBatch(
        Array.from({ length: 3 }, () => ({ type: "image/png", size: 7 * MIB })),
      ),
    ).toMatch(/20 MB total/);
    expect(validateAttachmentBatch([{ type: "image/png", size: 10 }])).toBeNull();
    expect(validateAttachmentBatch([])).toBeNull();
  });
});

describe("uploadAttachment", () => {
  it("posts raw bytes to the attachments endpoint with encoded filename and returns the ref", async () => {
    const file = new File([new Uint8Array([0x89, 0x50, 0x4e, 0x47])], "my shot.png", {
      type: "image/png",
    });
    const mock = vi.fn(async () =>
      new Response(JSON.stringify({ ok: true, attachment: ATT }), {
        status: 201,
        headers: { "Content-Type": "application/json" },
      }),
    );
    vi.stubGlobal("fetch", mock);
    await expect(uploadAttachment(file)).resolves.toEqual(ATT);
    expect(mock).toHaveBeenCalledTimes(1);
    const [url, init] = mock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("/api/attachments");
    expect(init.method).toBe("POST");
    expect(init.credentials).toBe("same-origin");
    expect(init.headers).toEqual({
      "Content-Type": "image/png",
      "X-Attachment-Name": "my%20shot.png",
    });
    expect(init.body).toBe(file);
  });

  it("maps attachment server error codes to user-facing messages", async () => {
    const file = new File(["x"], "x.png", { type: "image/png" });
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(JSON.stringify({ ok: false, code: "attachment_too_large", error: "raw" }), {
          status: 413,
        }),
      ),
    );
    await expect(uploadAttachment(file)).rejects.toThrow("Image too large (max 10 MB).");

    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(JSON.stringify({ ok: false, code: "invalid_image", error: "raw" }), {
          status: 400,
        }),
      ),
    );
    await expect(uploadAttachment(file)).rejects.toThrow("Only PNG, JPEG, WebP, or GIF images are allowed.");

    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(JSON.stringify({ ok: false, code: "storage_error", error: "disk full" }), {
          status: 500,
        }),
      ),
    );
    await expect(uploadAttachment(file)).rejects.toThrow("disk full");
  });
});

describe("Composer compact controls", () => {
  it("has no channel select or attach picker; emoji sits inside the input shell", () => {
    const html = renderToStaticMarkup(
      createElement(Composer, {
        channels: [makeChannel("main")],
        workers: [makeWorker("vera")],
        operator: { name: "operator", role: "owner" },
        defaultChannel: "main",
        activeChannel: "main",
        onSend: async () => ({ ok: true }),
      }),
    );
    expect(html).not.toContain("<select");
    expect(html).not.toContain('type="file"');
    expect(html).not.toContain("Attach images");
    expect(html).not.toContain("compose-channel");
    expect(html).toContain("textarea");
    const shell = html.indexOf('class="compose-input-shell"');
    const emoji = html.indexOf('aria-label="Insert emoji"');
    const actions = html.indexOf('class="compose-actions"');
    expect(shell).toBeGreaterThanOrEqual(0);
    expect(emoji).toBeGreaterThan(shell);
    expect(emoji).toBeLessThan(actions);
    expect(html).toMatch(/send/i);
  });
});

describe("PostCard attachments", () => {
  it("renders explicit lazy thumbnails from API urls with escaped filename metadata", () => {
    const html = renderToStaticMarkup(
      createElement(PostCard, {
        post: makePost(1, {
          text: "look at this",
          attachments: [{ ...ATT, filename: '<img src=x onerror=alert(1)>".png' }],
        }),
        operator: { name: "operator", role: "owner" },
      }),
    );
    expect(html).toContain('class="post-atts"');
    expect(html).toContain(`<img src="/api/attachments/${ATT_ID}"`);
    expect(html).toContain('loading="lazy"');
    expect(html).toContain('decoding="async"');
    expect(html).toContain('target="_blank"');
    expect(html).toContain('rel="noopener noreferrer"');
    expect(html).toContain("&lt;img src=x onerror=alert(1)&gt;&quot;.png");
    expect(html).not.toContain("<img src=x onerror=");
  });

  it("never renders non-API attachment urls (falls back to the canonical id route)", () => {
    const html = renderToStaticMarkup(
      createElement(PostCard, {
        post: makePost(2, {
          text: "bad ref",
          attachments: [{ ...ATT, url: "javascript:alert(1)" }],
        }),
        operator: { name: "operator", role: "owner" },
      }),
    );
    expect(html).not.toContain("javascript:");
    expect(html).toContain(`href="/api/attachments/${ATT_ID}"`);
    expect(html).toContain(`src="/api/attachments/${ATT_ID}"`);
  });

  it("does not render the attachment rail without valid entries", () => {
    const html = renderToStaticMarkup(
      createElement(PostCard, {
        post: makePost(3, { text: "plain post" }),
        operator: { name: "operator", role: "owner" },
      }),
    );
    expect(html).not.toContain("post-atts");
    const empty = renderToStaticMarkup(
      createElement(PostCard, {
        post: makePost(4, {
          text: "empty id",
          attachments: [
            { ...ATT, id: "   " },
            { ...ATT, id: "" },
            { ...ATT, id: "b".repeat(32), url: `/api/attachments/${"b".repeat(32)}` },
          ],
        }),
        operator: { name: "operator", role: "owner" },
      }),
    );
    expect((empty.match(/class="post-att"/g) ?? []).length).toBe(1);
    expect(empty).toContain(`/api/attachments/${"b".repeat(32)}`);
  });
});
