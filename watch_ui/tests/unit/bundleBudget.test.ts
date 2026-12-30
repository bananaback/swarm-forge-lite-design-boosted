import { existsSync, readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

const DIST = join(process.cwd(), "dist");
const INDEX = join(DIST, "index.html");
const ASSETS = join(DIST, "assets");

// Size/raw/gzip budgets are gated in tests/unit/bundleSize.test.ts (tess);
// this test guards the CSS cascade order fixed per bundle audit P2-1.
describe.skipIf(!existsSync(INDEX))("dist CSS cascade order (bundle audit P2-1)", () => {
  it("emits tokens/base before component CSS in the bundled stylesheet", () => {
    const files = readdirSync(ASSETS);
    const cssName = files.find((f) => /^style-[A-Za-z0-9_-]+\.css$/.test(f));
    expect(cssName).toBeTruthy();
    const css = readFileSync(join(ASSETS, cssName as string), "utf8");
    // tokens.css defines --sidebar-w early; app.css responsive overrides must
    // appear after it (previously App's component CSS was hoisted above tokens).
    const firstSidebarVar = css.indexOf("--sidebar-w");
    const firstMedia = css.indexOf("@media (max-width:1400px)");
    expect(firstSidebarVar).toBeGreaterThanOrEqual(0);
    expect(firstMedia).toBeGreaterThan(firstSidebarVar);
    expect(css.indexOf("--sidebar-w:200px")).toBeLessThan(css.indexOf("--sidebar-w:184px"));
  });
});
