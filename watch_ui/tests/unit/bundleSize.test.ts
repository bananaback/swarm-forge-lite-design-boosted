/**
 * Built-bundle regression gates for watch_ui (tess).
 *
 * Guards the CONTRACT + orion #1462/#1464 budgets: initial JS entry < 100 KB
 * gzip/wire, all JS chunks total < 350 KB raw / 104 KB gzip, CSS < 50 KB raw /
 * < 15 KB gzip, content-hashed asset names for immutable caching, no external
 * CDN/font references, and no legacy inline HTML/CSS/JS in index.html. Fails the
 * suite if exceeded (hard gate).
 *
 * Chunk-aware (#2971): when lazy-loading splits modules into extra JS/CSS
 * chunks, the entry budget is checked on the entry asset and the hard gate is
 * also enforced on the TOTAL of all JS chunks (raw and gzip) and all CSS files,
 * so lazy-loading cannot hide bytes from the overall budget. The total JS
 * budget is 104 KiB (initial entry remains <100,000 B wire); the extra headroom
 * covers the restored Providers panel/Emoji/GFM parity features while keeping
 * initial load under the 100 KB convention.
 *
 * Runs against `dist/` when built (`npm run build`); skipped cleanly when a
 * fresh checkout has not built dist yet (knox's build checks cover build
 * correctness separately).
 */
import { describe, expect, it } from "vitest";
import { existsSync, readdirSync, readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { gzipSync } from "node:zlib";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const DIST = path.join(ROOT, "dist");
const INDEX = path.join(DIST, "index.html");
const hasDist = existsSync(INDEX);

const JS_RAW_BUDGET = 350 * 1024;
const JS_GZIP_BUDGET = 100 * 1024;
const JS_TOTAL_GZIP_BUDGET = 104 * 1024;
// Team convention: the initial entry asset should stay under 100,000 B on the
// wire (Node gzipSync is within ~150 B of the served gzip size). Lazy chunks are
// still counted against the JS_GZIP_BUDGET total hard gate below.
const ENTRY_WIRE_BUDGET = 100_000;
const CSS_RAW_BUDGET = 50 * 1024;
const CSS_GZIP_BUDGET = 15 * 1024;
const INDEX_BUDGET = 8 * 1024;

function listAssets(dir: string, ext: string): string[] {
  const assetsDir = path.join(dir, "assets");
  if (!existsSync(assetsDir)) return [];
  return readdirSync(assetsDir)
    .filter((name) => name.endsWith(ext))
    .sort()
    .map((name) => path.join(assetsDir, name));
}

describe.skipIf(!hasDist)("built bundle size + hygiene gates", () => {
  const html = hasDist ? readFileSync(INDEX, "utf8") : "";
  const assetRefs = [...html.matchAll(/(?:src|href)="(\/assets\/[^"]+)"/g)].map((m) => m[1] as string);
  const jsRef = assetRefs.find((ref) => ref.endsWith(".js"));
  const cssRef = assetRefs.find((ref) => ref.endsWith(".css"));
  const assetPath = (ref: string): string => path.join(DIST, ref.replace(/^\//, ""));

  it("index.html is tiny, references hashed JS+CSS assets, and has no inline UI", () => {
    expect(Buffer.byteLength(html, "utf8")).toBeLessThan(INDEX_BUDGET);
    expect(jsRef).toBeDefined();
    expect(cssRef).toBeDefined();
    // Content-hashed filenames (safe for immutable cache); e.g. index-XXXX.js.
    expect(jsRef).toMatch(/^\/assets\/index-[A-Za-z0-9_-]{6,}\.js$/);
    expect(cssRef).toMatch(/^\/assets\/style-[A-Za-z0-9_-]{6,}\.css$/);
    expect(existsSync(assetPath(jsRef as string))).toBe(true);
    expect(existsSync(assetPath(cssRef as string))).toBe(true);
    // No legacy inline script/style blocks or external CDN/font URLs in HTML.
    expect(html).not.toMatch(/<script(?![^>]*\bsrc=)[^>]*>/i);
    expect(html).not.toMatch(/<style\b/i);
    expect(html).not.toMatch(/https?:\/\//i);
  });

  it("JS bundle stays within <350 KB raw and <100 KB gzip budgets", () => {
    const js = readFileSync(assetPath(jsRef as string));
    const gz = gzipSync(js);
    expect(js.byteLength).toBeLessThan(JS_RAW_BUDGET);
    expect(gz.byteLength).toBeLessThan(JS_GZIP_BUDGET);
    expect(gz.byteLength).toBeLessThan(ENTRY_WIRE_BUDGET);
    // Production build (no development-only React bundles).
    expect(js.toString("utf8")).not.toContain("react-dom.development");
  });

  it("all JS chunks total stay within <350 KB raw and <104 KB gzip hard gates", () => {
    const files = listAssets(DIST, ".js");
    expect(files.length).toBeGreaterThanOrEqual(1);
    let rawTotal = 0;
    let gzTotal = 0;
    for (const file of files) {
      const buf = readFileSync(file);
      rawTotal += buf.byteLength;
      gzTotal += gzipSync(buf).byteLength;
      // Lazy chunks are content-hashed too (e.g. EmojiPicker-DtU5Z6Oa.js).
      expect(path.basename(file)).toMatch(/^[A-Za-z0-9_-]+-[A-Za-z0-9_-]{6,}\.js$/);
      expect(buf.toString("utf8")).not.toContain("react-dom.development");
    }
    expect(rawTotal).toBeLessThan(JS_RAW_BUDGET);
    expect(gzTotal).toBeLessThan(JS_TOTAL_GZIP_BUDGET);
  });

  it("CSS bundle is lean and references no external fonts/CDNs", () => {
    const css = readFileSync(assetPath(cssRef as string));
    const cssText = css.toString("utf8");
    const gz = gzipSync(css);
    expect(css.byteLength).toBeLessThan(CSS_RAW_BUDGET);
    expect(gz.byteLength).toBeLessThan(CSS_GZIP_BUDGET);
    expect(cssText).not.toMatch(/@import\s+url\(/i);
    expect(cssText).not.toMatch(/@font-face/i);
    expect(cssText).not.toMatch(/https?:\/\//i);
  });

  it("all CSS chunks total stay within <50 KB raw and <15 KB gzip hard gates", () => {
    const files = listAssets(DIST, ".css");
    expect(files.length).toBeGreaterThanOrEqual(1);
    let rawTotal = 0;
    let gzTotal = 0;
    for (const file of files) {
      const buf = readFileSync(file);
      rawTotal += buf.byteLength;
      gzTotal += gzipSync(buf).byteLength;
      expect(path.basename(file)).toMatch(/^[A-Za-z0-9_-]+-[A-Za-z0-9_-]{6,}\.css$/);
      const text = buf.toString("utf8");
      expect(text).not.toMatch(/@import\s+url\(/i);
      expect(text).not.toMatch(/@font-face/i);
      expect(text).not.toMatch(/https?:\/\//i);
    }
    expect(rawTotal).toBeLessThan(CSS_RAW_BUDGET);
    expect(gzTotal).toBeLessThan(CSS_GZIP_BUDGET);
  });
});

// Always-run static guard: the Vite build must keep content-hashed output names
// so the backend's immutable cache headers stay safe across rebuilds.
describe("vite build config invariants", () => {
  it("keeps default content-hashed asset filenames (no fixed app.js/app.css overrides)", () => {
    const config = readFileSync(path.join(ROOT, "vite.config.ts"), "utf8");
    expect(config).not.toMatch(/entryFileNames\s*:\s*["']assets\/app\.js["']/);
    expect(config).not.toMatch(/assetFileNames\s*:\s*["']assets\/app\.css["']/);
  });
});
