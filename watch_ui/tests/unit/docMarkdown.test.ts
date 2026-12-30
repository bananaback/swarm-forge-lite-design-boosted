import { performance } from "node:perf_hooks";

import { afterEach, describe, expect, it } from "vitest";

import { buildLargeMarkdown } from "./helpers";
import {
  clearDocMarkdownCache,
  docCacheKey,
  docMarkdownCacheStats,
  escapeHtml,
  renderDocMarkdown,
  renderDocMarkdownCached,
  renderDocMarkdownUncached,
  splitTableRow,
} from "../../src/lib/docMarkdown";

afterEach(() => {
  clearDocMarkdownCache();
});

describe("docMarkdown blocks", () => {
  it("renders headings h1-h6 with inline formatting", () => {
    const html = renderDocMarkdownUncached(
      "# Title\n## Sub **bold**\n### Three\n#### Four\n##### Five\n###### Six",
    );
    expect(html).toContain("<h1>Title</h1>");
    expect(html).toContain("<h2>Sub <strong>bold</strong></h2>");
    expect(html).toContain("<h3>Three</h3>");
    expect(html).toContain("<h4>Four</h4>");
    expect(html).toContain("<h5>Five</h5>");
    expect(html).toContain("<h6>Six</h6>");
  });

  it("joins paragraph lines and separates blocks on blank lines", () => {
    const html = renderDocMarkdownUncached("line one\nline two\n\nsecond para");
    expect(html).toBe("<p>line one line two</p>\n<p>second para</p>");
  });

  it("renders fenced code blocks with escaping and no inline markup", () => {
    const md = "before\n```\nconst x = a < b && c > d;\n**not bold** <script>x</script>\n```\nafter";
    const html = renderDocMarkdownUncached(md);
    expect(html).toContain("<pre><code>const x = a &lt; b &amp;&amp; c &gt; d;\n**not bold** &lt;script&gt;x&lt;/script&gt;</code></pre>");
    expect(html).toContain("<p>before</p>");
    expect(html).toContain("<p>after</p>");
  });

  it("closes an unterminated fence at EOF", () => {
    const html = renderDocMarkdownUncached("```\nplain code");
    expect(html).toBe("<pre><code>plain code</code></pre>");
  });

  it("renders horizontal rules", () => {
    for (const rule of ["---", "***", "___", " - - - "]) {
      expect(renderDocMarkdownUncached(`a\n\n${rule}\n\nb`)).toBe("<p>a</p>\n<hr />\n<p>b</p>");
    }
  });

  it("renders blockquotes by joining consecutive quote lines", () => {
    const html = renderDocMarkdownUncached("> first **line**\n> second line\n\n> other");
    expect(html).toBe("<blockquote>first <strong>line</strong> second line</blockquote>\n<blockquote>other</blockquote>");
  });

  it("renders unordered and ordered lists", () => {
    const ul = renderDocMarkdownUncached("- one\n* two\n+ three");
    expect(ul).toBe("<ul><li>one</li><li>two</li><li>three</li></ul>");
    const ol = renderDocMarkdownUncached("1. first\n2) second");
    expect(ol).toBe("<ol><li>first</li><li>second</li></ol>");
  });

  it("renders inline code, bold, italic, and links", () => {
    const html = renderDocMarkdownUncached(
      "Use `**code** <b>` and **bold** and *italic* and [link](https://example.com/a?b=1&c=2).",
    );
    expect(html).toContain("<code>**code** &lt;b&gt;</code>");
    expect(html).toContain("<strong>bold</strong>");
    expect(html).toContain("<em>italic</em>");
    expect(html).toContain('<a href="https://example.com/a?b=1&amp;c=2" target="_blank" rel="noopener noreferrer">link</a>');
  });

  it("handles CRLF input", () => {
    const html = renderDocMarkdownUncached("# A\r\n\r\npara\r\n");
    expect(html).toBe("<h1>A</h1>\n<p>para</p>");
  });

  it("returns empty string for empty input", () => {
    expect(renderDocMarkdownUncached("")).toBe("");
  });
});

describe("docMarkdown HTML safety", () => {
  it("escapes HTML metacharacters", () => {
    expect(escapeHtml(`<img src="x" onerror='a&b'>`)).toBe(
      "&lt;img src=&quot;x&quot; onerror=&#39;a&amp;b&#39;&gt;",
    );
  });

  it("escapes raw HTML in paragraphs, headings, lists, quotes, and table cells", () => {
    const md = [
      "# <script>alert(1)</script>",
      "",
      "<img src=x onerror=alert(1)>",
      "",
      "- <b>list</b>",
      "",
      "> <iframe src=x>",
      "",
      "| <b>h</b> | x |",
      "| --- | --- |",
      "| <script>1</script> | a & b |",
    ].join("\n");
    const html = renderDocMarkdownUncached(md);
    expect(html).not.toContain("<script>");
    expect(html).not.toContain("<img");
    expect(html).not.toContain("<b>");
    expect(html).not.toContain("<iframe");
    expect(html).toContain("&lt;script&gt;alert(1)&lt;/script&gt;");
    expect(html).toContain("&lt;img src=x onerror=alert(1)&gt;");
    expect(html).toContain("&lt;b&gt;list&lt;/b&gt;");
    expect(html).toContain("a &amp; b");
  });

  it("only links http/https URLs and prevents attribute breakout", () => {
    const js = renderDocMarkdownUncached("[click](javascript:alert(1))");
    expect(js).not.toContain("<a ");
    expect(js).not.toContain("href=\"javascript");
    expect(js).toBe("<p>[click](javascript:alert(1))</p>");

    const quoted = renderDocMarkdownUncached('[x](https://e.com/"onmouseover="alert(1))');
    expect(quoted).not.toContain('" onmouseover="');
    expect(quoted).toContain("&quot;onmouseover=&quot;");
    expect(quoted).toContain('rel="noopener noreferrer"');
  });
});

describe("docMarkdown tables", () => {
  it("renders tables with sticky-header thead markup and alignment", () => {
    const md = [
      "| Left | Center | Right | Plain |",
      "| :--- | :---: | ---: | --- |",
      "| a | b | c | d |",
      "| e | f | g | h |",
    ].join("\n");
    const html = renderDocMarkdownUncached(md);
    expect(html).toContain("<table><thead><tr>");
    expect(html).toContain('<th style="text-align:left">Left</th>');
    expect(html).toContain('<th style="text-align:center">Center</th>');
    expect(html).toContain('<th style="text-align:right">Right</th>');
    expect(html).toContain("<th>Plain</th>");
    expect(html).toContain('<td style="text-align:right">g</td>');
    expect(html).toContain("</tr></thead><tbody><tr>");
    expect(html.match(/<tr>/g)?.length).toBe(3);
    expect(html).toContain("</tbody></table>");
  });

  it("keeps pipes inside inline code within one cell", () => {
    const md = ["| A | B |", "| --- | --- |", "| `x | y` | **bold** |"].join("\n");
    const html = renderDocMarkdownUncached(md);
    expect(html).toContain("<td><code>x | y</code></td>");
    expect(html).toContain("<td><strong>bold</strong></td>");
    expect(html.match(/<td/g)?.length).toBe(2);
  });

  it("unescapes escaped pipes in cells and pads missing cells", () => {
    expect(splitTableRow("| a \\| b | c |")).toEqual(["a \\| b", "c"]);
    const md = ["| H1 | H2 | H3 |", "| --- | --- | --- |", "| a \\| b | c |"].join("\n");
    const html = renderDocMarkdownUncached(md);
    expect(html).toContain("<td>a | b</td>");
    expect(html).toContain("<td>c</td>");
    expect(html).toContain("<td></td>");
  });

  it("ignores extra cells beyond header width", () => {
    const md = ["| H1 | H2 |", "| --- | --- |", "| a | b | extra |"].join("\n");
    const html = renderDocMarkdownUncached(md);
    expect(html).toContain("<td>a</td><td>b</td>");
    expect(html).not.toContain("<td>extra</td>");
  });

  it("does not treat a pipe line without separator as a table", () => {
    const html = renderDocMarkdownUncached("a | b\nplain text");
    expect(html).not.toContain("<table>");
    expect(html).toBe("<p>a | b plain text</p>");
  });

  it("does not treat pipes inside fenced code as a table", () => {
    const html = renderDocMarkdownUncached("```\n| a | b |\n| --- | --- |\n| 1 | 2 |\n```");
    expect(html).not.toContain("<table>");
    expect(html).toContain("<pre><code>");
  });
});

describe("docMarkdown cache", () => {
  it("caches by path:mtimeMs:size and serves hits", () => {
    clearDocMarkdownCache();
    const md = "# Cached\n\nbody";
    const key = { path: "/tmp/a.md", mtimeMs: 1700000000000, size: 15 };
    const first = renderDocMarkdown(md, key);
    expect(docMarkdownCacheStats()).toEqual({ entries: 1, chars: first.length, hits: 0, misses: 1 });
    const second = renderDocMarkdown(md, key);
    expect(second).toBe(first);
    expect(docMarkdownCacheStats().hits).toBe(1);
    expect(docMarkdownCacheStats().misses).toBe(1);

    // New mtime/size => new cache entry / miss.
    const third = renderDocMarkdown(md, { ...key, mtimeMs: 1700000000001 });
    expect(third).toBe(first);
    expect(docMarkdownCacheStats().entries).toBe(2);
    expect(docMarkdownCacheStats().misses).toBe(2);
  });

  it("supports string keys and renderDocMarkdownCached", () => {
    const md = "**hi**";
    const k = docCacheKey("/p.md", 10, 4);
    expect(k).toBe("/p.md:10:4");
    expect(docCacheKey({ path: "/p.md", mtimeMs: 10, size: 4 })).toBe("/p.md:10:4");
    expect(renderDocMarkdownCached(md, k)).toBe("<p><strong>hi</strong></p>");
    expect(renderDocMarkdownCached(md, { path: "/p.md", mtimeMs: 10, size: 4 })).toBe("<p><strong>hi</strong></p>");
    expect(docMarkdownCacheStats().hits).toBe(1);
  });

  it("bypasses cache when no key is provided", () => {
    renderDocMarkdown("plain");
    renderDocMarkdown("plain");
    expect(docMarkdownCacheStats()).toEqual({ entries: 0, chars: 0, hits: 0, misses: 0 });
  });

  it("evicts oldest entries beyond the entry bound", () => {
    for (let i = 0; i < 20; i++) {
      renderDocMarkdown(`# doc ${i}`, { path: `/f${i}.md`, mtimeMs: i, size: i });
    }
    const stats = docMarkdownCacheStats();
    expect(stats.entries).toBeLessThanOrEqual(16);
    // Most recent is still cached (hit), oldest was evicted (miss).
    const beforeHits = stats.hits;
    renderDocMarkdown("# doc 19", { path: "/f19.md", mtimeMs: 19, size: 19 });
    expect(docMarkdownCacheStats().hits).toBe(beforeHits + 1);
    const beforeMisses = docMarkdownCacheStats().misses;
    renderDocMarkdown("# doc 0", { path: "/f0.md", mtimeMs: 0, size: 0 });
    expect(docMarkdownCacheStats().misses).toBe(beforeMisses + 1);
  });

  it("clearDocMarkdownCache resets entries and counters", () => {
    renderDocMarkdown("# x", { path: "/x.md", mtimeMs: 1, size: 1 });
    clearDocMarkdownCache();
    expect(docMarkdownCacheStats()).toEqual({ entries: 0, chars: 0, hits: 0, misses: 0 });
  });
});

function median(values: number[]): number {
  const sorted = [...values].sort((a, b) => a - b);
  const mid = Math.floor(sorted.length / 2);
  return sorted.length % 2 === 0 ? (sorted[mid - 1]! + sorted[mid]!) / 2 : sorted[mid]!;
}

/** Measure `runs` cold (uncached) renders; returns min and median in ms. */
function measureCold(run: () => string, runs = 3): { minMs: number; medianMs: number; html: string } {
  const times: number[] = [];
  let html = "";
  for (let r = 0; r < runs; r++) {
    const t0 = performance.now();
    html = run();
    times.push(performance.now() - t0);
  }
  return { minMs: Math.min(...times), medianMs: median(times), html };
}

describe("docMarkdown performance budget", () => {
  function buildMasterListLikeDoc(): { md: string; rows: number } {
    const parts: string[] = ["# DSH Feature Master List", "", "Synthetic benchmark fixture for the file viewer renderer.", ""];
    let rows = 0;
    const tables = 20;
    for (let t = 0; t < tables; t++) {
      parts.push(`## Area ${t + 1}`, "");
      parts.push("| Area | Feature | What it does / knobs | Evidence | Status | Notes |");
      parts.push("| --- | --- | --- | --- | --- | --- |");
      const rowsInTable = t === 0 ? 45 : 41; // 45 + 19*41 = 824 data rows
      for (let r = 0; r < rowsInTable; r++) {
        const idx = rows++;
        parts.push(
          `| Area-${t} | Feature **${idx}** with \`code | pipe\` | Long description for row ${idx} covering knobs, ` +
            `limits, and behavior notes that make the cell wide enough to mimic the real Master List payload; ` +
            `see [spec](https://example.com/docs/${t}/${idx}?a=1&b=2) and escaped \\| pipe. | ` +
            `docs/subsystems/area.md:${idx * 3}-${idx * 3 + 2}; packages/pkg-${t}/README.md | ` +
            `${idx % 3 === 0 ? "HAVE" : idx % 3 === 1 ? "PARTIAL" : "MISSING"} | Notes for row ${idx} with ` +
            `inline \`token\` and extra detail to reach realistic line length for the 346 KB budget fixture. |`,
        );
      }
      parts.push("");
    }
    return { md: parts.join("\n"), rows };
  }

  it("renders ~346 KB / 824-row doc cold < 80 ms and cached hit < 1 ms", () => {
    const { md, rows } = buildMasterListLikeDoc();
    expect(rows).toBe(824);
    // Fixture size sanity: within ~15% of the real 346 KB Master List.
    expect(md.length).toBeGreaterThan(300_000);
    expect(md.length).toBeLessThan(420_000);

    const { minMs, medianMs, html } = measureCold(() => renderDocMarkdownUncached(md), 3);
    expect(html.match(/<tr>/g)?.length).toBe(824 + 20);
    // Contract budget: cold <80 ms; min over 3 cold runs proves uncontended speed,
    // median <120 ms stays CI-safe under parallel CPU contention.
    expect(minMs).toBeLessThan(80);
    expect(medianMs).toBeLessThan(120);

    const key = { path: "/docs/DSH_FEATURE_MASTER_LIST.md", mtimeMs: 1700000000000, size: md.length };
    const cached1 = renderDocMarkdown(md, key);
    expect(cached1).toBe(html);

    // Cached hit budget <1 ms: median of 5 hits (single hit can spike under load).
    const hitTimes: number[] = [];
    let cached2 = "";
    for (let i = 0; i < 5; i++) {
      const h0 = performance.now();
      cached2 = renderDocMarkdown(md, key);
      hitTimes.push(performance.now() - h0);
    }
    expect(cached2).toBe(html);
    expect(median(hitTimes)).toBeLessThan(1);
    expect(docMarkdownCacheStats().hits).toBe(5);
  });
});

describe("docMarkdown integration with shared fixture", () => {
  it("renders the 824-row synthetic fixture (tess helper) within budget", () => {
    const md = buildLargeMarkdown(824);
    const { minMs, medianMs, html } = measureCold(() => renderDocMarkdownUncached(md), 3);
    expect(html).toContain("<h1>Master Feature List (synthetic benchmark)</h1>");
    expect(html).toContain("<pre><code>export function demo(x: number): number {");
    expect(html).toContain("<blockquote>");
    expect(html).toContain("<hr />");
    expect(html.match(/<tr>/g)?.length).toBe(825); // header + 824 data rows
    expect(html).toContain("Feature row 1 with <code>a|b</code> pipe-in-code and <strong>bold</strong>");
    expect(minMs).toBeLessThan(80);
    expect(medianMs).toBeLessThan(120);
    const key = { path: "/docs/synthetic.md", mtimeMs: 123, size: md.length };
    expect(renderDocMarkdown(md, key)).toBe(html);
    const hitTimes: number[] = [];
    let cached = "";
    for (let i = 0; i < 5; i++) {
      const h0 = performance.now();
      cached = renderDocMarkdown(md, key);
      hitTimes.push(performance.now() - h0);
    }
    expect(cached).toBe(html);
    expect(median(hitTimes)).toBeLessThan(1);
  });
});
