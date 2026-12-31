/**
 * Independent markdown / XSS / regression matrix for the watch_ui React
 * markdown renderer (tess QA, #2933 + lyra #2943/#2946/#2955 + vdom #2960).
 *
 * Runs in Node via react-dom/server against the public renderers:
 *  - src/lib/markdown.tsx  (shared React AST)
 *  - src/lib/boardMarkdown.tsx (PostCard/Taskboard wrapper + mention pills)
 *  - EventCard (stream panel markdown vs raw tool output)
 *
 * This file intentionally duplicates no implementation logic: it asserts the
 * locked contract (see optimization/wave16/dsh_headless/auditors/
 * markdown_ui_qa_tess.md) from the outside.
 */
import { describe, expect, it } from "vitest";
import { createElement, Fragment } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { readFileSync } from "node:fs";
import path from "node:path";
import { Markdown } from "../../src/lib/markdown";
import {
  buildKnownMentionNames,
  renderBoardMarkdown,
} from "../../src/lib/boardMarkdown";
import { EventCard } from "../../src/components/stream/EventCard";
import { Taskboard } from "../../src/components/board/Taskboard";
import type { WorkerEvent } from "../../src/types";
import { makeChannel, makePost, makeWorker } from "./helpers";

function mdHtml(text: string, mention?: (name: string, isChannel: boolean) => string | null): string {
  return renderToStaticMarkup(
    createElement(Fragment, null, createElement(Markdown, { text, ...(mention ? { mention } : {}) })),
  );
}

function boardHtml(text: string, workers: string[] = ["aria", "Knox"]): string {
  const known = buildKnownMentionNames(
    workers.map((w) => makeWorker(w)),
    { name: "operator", role: "owner" },
    [makeChannel("wave15")],
  );
  return renderToStaticMarkup(
    createElement(Fragment, null, renderBoardMarkdown(text, undefined, known)),
  );
}

function ev(event: Partial<WorkerEvent> & { type: string }): WorkerEvent {
  return { ts: "2026-12-31T00:00:00.000Z", ...event } as WorkerEvent;
}

describe("markdown matrix: GFM blocks & inline", () => {
  it("renders headings, bold/italic, ~~strike~~, inline code and CJK bold", () => {
    const html = mdHtml("# H1\n\n###### H6\n\n**bold** *em* ~~del~~ `code` **粗体：中文**");
    expect(html).toContain("<h1>H1</h1>");
    expect(html).toContain("<h6>H6</h6>");
    expect(html).toContain("<strong>bold</strong>");
    expect(html).toContain("<em>em</em>");
    expect(html).toContain("<del>del</del>");
    expect(html).toContain("<code>code</code>");
    expect(html).toContain("<strong>粗体：中文</strong>");
  });

  it("treats single newlines as CommonMark soft-wrap and emits <br> only for hard breaks", () => {
    const soft = mdHtml("line one\nline two");
    expect(soft.match(/<p>/g) ?? []).toHaveLength(1);
    expect(soft).not.toContain("<br");
    expect(soft).toContain("line one");
    expect(soft).toContain("line two");

    const spaces = mdHtml("hard one  \nhard two");
    expect(spaces).toContain("<br/>");
    const backslash = mdHtml("hard one\\\nhard two");
    expect(backslash).toContain("<br/>");
    expect(backslash).not.toContain("\\");
  });

  it("handles backslash escapes, single-tilde literal and entities once", () => {
    const esc = mdHtml("\\*literal\\* and 10~20 and ~~gone~~");
    expect(esc).toContain("*literal*");
    expect(esc).not.toContain("<em>literal");
    expect(esc).not.toContain("\\*");
    expect(esc).toContain("10~20");
    expect(esc).toContain("<del>gone</del>");

    const ent = mdHtml("A &amp; B &lt;script&gt;");
    expect(ent).toContain("A &amp; B");
    expect(ent).toContain("&lt;script&gt;");
    expect(ent).not.toContain("<script>");
  });

  it("renders nested lists, ordered start, task lists with disabled checkboxes, blockquote, hr", () => {
    const html = mdHtml(
      [
        "3. three",
        "4. four",
        "",
        "- parent",
        "  - child",
        "- [x] done",
        "- [ ] todo",
        "",
        "> outer",
        ">> inner",
        "",
        "---",
      ].join("\n"),
    );
    expect(html).toMatch(/<ol start="3">/);
    expect(html).toContain("<ul>");
    expect(html).toContain("child");
    expect(html).toMatch(/<input[^>]*type="checkbox"[^>]*disabled/);
    expect(html).toContain("checked");
    expect(html).toContain("<blockquote>");
    expect(html).toContain("<hr/>");
  });

  it("renders GFM tables with alignment, escaped/code pipes, padded rows and wide-only focusable wrapper", () => {
    const html = mdHtml(
      [
        "| name | note |",
        "| :--- | ---: |",
        "| a | `x|y` |",
        "| b \\| c | only-one |",
        "| d |",
      ].join("\n"),
    );
    expect(html).toContain('class="md-table-wrap"');
    // Narrow table keeps the visual wrapper but must not add an extra tab stop.
    expect(html).not.toContain("tabindex=\"0\"");
    expect(html).toContain("<thead>");
    expect(html).toContain("text-align:right");
    expect(html).toContain("x|y");
    expect(html).toContain("b | c");
    // Missing final cell is padded to header column count (2 cells in last row).
    const rows = html.match(/<tr>[\s\S]*?<\/tr>/g) ?? [];
    const lastRow = rows[rows.length - 1] ?? "";
    expect((lastRow.match(/<td/g) ?? []).length).toBe(2);

    const wide = mdHtml("| a | b | c | d |\n|---|---|---|---|\n| 1 | 2 | 3 | 4 |");
    expect(wide).toContain('class="md-table-wrap"');
    expect(wide).toContain("tabindex=\"0\"");

    // GFM allows single-hyphen delimiter cells as long as every cell is a
    // delimiter and pipes are present.
    const singleHyphen = mdHtml("| a | b |\n| - | - |\n| 1 | 2 |");
    expect(singleHyphen).toContain("<table>");
    expect(singleHyphen).toContain("<th>a</th>");
  });

  it("renders fenced code with language label + copy button, escapses code verbatim and supports ~~~ / partial fence", () => {
    const html = mdHtml("```ts\nconst x = 1 < 2 && 3;\n```");
    expect(html).toContain('class="md-code-head"');
    expect(html).toContain('class="md-lang">ts<');
    expect(html).toMatch(/<button[^>]*class="md-copy"[^>]*type="button"|type="button"[^>]*class="md-copy"/);
    expect(html).toContain("const x = 1 &lt; 2 &amp;&amp; 3;");
    expect(html).toContain("Copy");

    const tilde = mdHtml("~~~py\nprint(1)\n~~~");
    expect(tilde).toContain('class="md-lang">py<');

    // Partial/unclosed fence during streaming renders as code, no crash.
    const partial = mdHtml("```js\nconst a = 1;");
    expect(partial).toContain('class="md-lang">js<');
    expect(partial).toContain("const a = 1;");
  });

  it("renders safe links + autolinks and strips unsafe protocols to label text", () => {
    const html = mdHtml(
      [
        "[safe](https://example.com/a_(b))",
        "[mail](mailto:ops@example.com)",
        "[bad](javascript:alert(1))",
        "[bad2](data:text/html,<script>)",
        "[bad3](vbscript:msgbox(1))",
        "[bad4](blob:https://x)",
        "[rel](./local/file.md)",
        "see https://example.com/x.",
      ].join(" "),
    );
    expect(html).toMatch(/<a[^>]*href="https:\/\/example\.com\/a_\(b\)"[^>]*target="_blank"[^>]*rel="noopener noreferrer"/);
    expect(html).toMatch(/<a[^>]*href="mailto:ops@example\.com"/);
    expect(html).not.toMatch(/href="(javascript|data|vbscript|blob|\.\/)/i);
    expect(html).toContain("bad");
    expect(html).toContain("rel");
    // Autolink trims trailing sentence punctuation.
    expect(html).toMatch(/<a[^>]*href="https:\/\/example\.com\/x"[^>]*>https:\/\/example\.com\/x<\/a>\./);
  });

  it("renders images safely (alt-only fallback or http(s) img with no-referrer) and never '!' + autolink", () => {
    // Product decision (lyra #2965/#3002): images are optional; either clean
    // alt text or a safe <img> is acceptable, never a leading "!" artifact.
    const httpsImg = mdHtml("![pic](https://example.com/pic.png)");
    expect(httpsImg).toContain("pic");
    expect(httpsImg).not.toContain("![");
    if (httpsImg.includes("<img")) {
      expect(httpsImg).toMatch(/<img[^>]*src="https:\/\/example\.com\/pic\.png"/);
      expect(httpsImg).toContain('alt="pic"');
      expect(httpsImg).toContain('loading="lazy"');
      expect(httpsImg.toLowerCase()).toContain('referrerpolicy="no-referrer"');
    }

    const bad = mdHtml("![data](data:image/png;base64,AAAA) ![local](./x.png)");
    expect(bad).not.toContain("<img");
    expect(bad).toContain("data");
    expect(bad).toContain("local");
    expect(bad).not.toMatch(/!\[/);
  });
});

describe("markdown matrix: mentions, operator highlights & board wiring", () => {
  it("renders mention pills in prose/headings/lists/table cells, not in code/URLs/emails/unknown", () => {
    const html = boardHtml(
      [
        "# ping @aria",
        "",
        "- list @all @#wave15",
        "",
        "| who | note |",
        "|---|---|",
        "| @aria | mail a@b.com @unknown |",
        "",
        "`@aria` and ```@aria``` and https://x.com/@aria",
      ].join("\n"),
    );
    expect(html).toContain('class="mention"');
    expect(html).toContain(">@aria</span>");
    expect(html).toContain(">@all</span>");
    expect(html).toContain(">@#wave15</span>");
    expect(html).toContain("a@b.com");
    expect(html).toContain("@unknown");
    // Mention-like text inside code/URL/email must not become mention pills.
    expect(html).not.toMatch(/<code[^>]*>.*class="mention"/);
    expect((html.match(/class="mention"/g) ?? []).length).toBe(4);
  });

  it("keeps operator own/addressed highlights and markdown body together in Taskboard", () => {
    const html = renderToStaticMarkup(
      createElement(Taskboard, {
        swarmTitle: "MD Board",
        posts: [
          makePost(1, { from: "Vo Trong Tin", text: "## update\n\n- **done** item" }),
          makePost(2, { from: "aria", text: "@vo trong tin — check `code`" }),
          makePost(3, { from: "vera", text: "plain **bold**" }),
        ],
        postsVersion: 1,
        operator: { name: "Tin", role: "owner" },
        workers: [makeWorker("aria"), makeWorker("vera")],
        channels: [makeChannel("wave15")],
        activeChannel: "*",
        defaultChannel: "wave15",
        rightOpen: false,
        rightTab: "stream",
        onOpenTab: () => {},
        onSendPost: async () => ({ ok: true }),
        onFetchPrompt: async () => ({ prompt: "" }),
      }),
    );
    expect(html.match(/class="post operator-own"/g) ?? []).toHaveLength(1);
    expect(html.match(/class="post addressed-to-operator"/g) ?? []).toHaveLength(1);
    expect(html).toContain("<h2>update</h2>");
    expect(html).toContain("<strong>bold</strong>");
    expect(html).toContain("<li");
  });
});

describe("markdown matrix: XSS / sanitization", () => {
  it("renders raw HTML as literal text and never emits raw script/img/svg/iframe/style/form nodes", () => {
    const payload = [
      "<script>window.__xss=1</script>",
      "<img src=x onerror=alert(1)>",
      "<svg onload=alert(1)></svg>",
      "<iframe src=javascript:alert(1)></iframe>",
      "<style>body{display:none}</style>",
      "<form action=javascript:alert(1)><button>go</button></form>",
      "<details open ontoggle=alert(1)>",
      "<math><mtext><script>alert(1)</script></mtext></math>",
    ].join("\n\n");
    const html = mdHtml(payload);
    for (const tag of ["<script", "<img", "<svg", "<iframe", "<style", "<form", "<details", "<math"]) {
      expect(html).not.toContain(tag);
    }
    // No real HTML tag may carry an event-handler attribute; escaped literal
    // payload text (e.g. "&lt;img src=x onerror=...&gt;") is expected.
    expect(html).not.toMatch(/<[a-z][^>]*\son\w+\s*=/i);
    expect(html).toContain("&lt;script&gt;");
    expect(html).toContain("&lt;img src=x onerror=alert(1)&gt;");
  });

  it("blocks attribute breakout in links/images, fence info strings and entity/percent-obfuscated schemes", () => {
    const html = mdHtml(
      [
        '[x](https://a" onclick="alert(1))',
        '![x](https://img" onerror="alert(1))',
        '```js" onmouseover="alert(1)\ncode\n```',
        "[e1](java&#x73;cript:alert(1))",
        "[e2](jav%61script:alert(1))",
        "[e3](HTTPS://ok.example/x)",
      ].join("\n"),
    );
    expect(html).not.toMatch(/<[a-z][^>]*\son(?:click|error|mouseover)\s*=/i);
    expect(html).not.toMatch(/href="(?:javascript|data|vbscript|blob):/i);
    expect(html).not.toMatch(/src="[^"]*"\s+onerror/i);
    // Uppercase HTTP(S) links are still accepted as safe external anchors.
    expect(html).toContain('href="HTTPS://ok.example/x"');
  });

  it("sanitizes mention color callbacks (unsafe color falls back to safe default)", () => {
    const html = mdHtml("@aria", () => 'red" onmouseover="alert(1)');
    expect(html).toContain('class="mention"');
    expect(html).not.toContain("onmouseover");
    expect(html).toContain("#60a5fa");
  });

  it("source-level guards: no dangerouslySetInnerHTML in markdown renderers + clipboard fallback present", () => {
    const files = [
      "src/lib/markdown.tsx",
      "src/lib/boardMarkdown.tsx",
      "src/components/stream/EventCard.tsx",
      "src/components/board/PostCard.tsx",
    ];
    for (const rel of files) {
      const src = readFileSync(path.join(process.cwd(), rel), "utf8");
      // Match JSX/property usage, not explanatory comments.
      expect(src, rel).not.toMatch(/dangerouslySetInnerHTML\s*[={]/);
    }
    // Non-secure contexts lack navigator.clipboard: require an execCommand
    // textarea fallback and timer cleanup in the copy handler (lyra #3002).
    const md = readFileSync(path.join(process.cwd(), "src/lib/markdown.tsx"), "utf8");
    expect(md).toContain("execCommand");
    expect(md).toMatch(/clearTimeout\(/);
  });
});

describe("markdown matrix: EventCard stream rendering & distinct styles", () => {
  it("renders text/final/thinking/delta events as markdown and keeps tool_call/tool_result/error as raw pre", () => {
    const textHtml = renderToStaticMarkup(
      createElement(EventCard, {
        event: ev({ type: "text", text: "# Heading\n\n- **item**\n\n| a | b |\n|---|---|\n| 1 | 2 |" }),
        workerColor: "#60a5fa",
      }),
    );
    expect(textHtml).toContain('class="ev text"');
    expect(textHtml).toContain('class="ev-md md"');
    expect(textHtml).toContain("<h1>Heading</h1>");
    expect(textHtml).toContain("<table>");
    expect(textHtml).toContain("<strong>item</strong>");

    const toolResult = renderToStaticMarkup(
      createElement(EventCard, {
        event: ev({ type: "tool_result", status: "completed", result: "**not markdown** <b>x</b>" }),
        workerColor: "#60a5fa",
      }),
    );
    expect(toolResult).toContain('class="ev tool_result"');
    expect(toolResult).toContain("<pre>");
    expect(toolResult).not.toContain('class="ev-md md"');
    expect(toolResult).toContain("**not markdown** &lt;b&gt;x&lt;/b&gt;");
    expect(toolResult).toContain("border-left-color:var(--done-green, #22c55e)");

    const toolCall = renderToStaticMarkup(
      createElement(EventCard, {
        event: ev({ type: "tool_call", tool: "bash", input: { command: "echo **hi**" } }),
        workerColor: "#60a5fa",
      }),
    );
    expect(toolCall).toContain('class="ev tool_call"');
    expect(toolCall).toContain("<pre>");
    expect(toolCall).not.toContain('class="ev-md md"');

    const errorHtml = renderToStaticMarkup(
      createElement(EventCard, {
        event: ev({ type: "error", error: "boom" }),
        workerColor: "#60a5fa",
      }),
    );
    expect(errorHtml).toContain('class="ev error"');
    expect(errorHtml).toContain("border-left-color:var(--err-red, #fb7185)");

    const finalHtml = renderToStaticMarkup(
      createElement(EventCard, {
        event: ev({ type: "final", text: "**done**" }),
        workerColor: "#60a5fa",
      }),
    );
    expect(finalHtml).toContain('class="ev final"');
    expect(finalHtml).toContain("<strong>done</strong>");
    expect(finalHtml).toContain("border-left-color:var(--done-green, #22c55e)");
  });

  it("stream markdown never executes XSS and partial fences stay renderable", () => {
    const html = renderToStaticMarkup(
      createElement(EventCard, {
        event: ev({ type: "assistant_delta", text: "<script>alert(1)</script>\n\n```ts\nconst a = 1;" }),
        workerColor: "#60a5fa",
      }),
    );
    expect(html).not.toContain("<script");
    expect(html).toContain("&lt;script&gt;");
    expect(html).toContain('class="md-lang">ts<');
    expect(html).toContain("const a = 1;");
  });
});

// Frozen-build trim regressions documented by lyra #3029. These were dropped
// to fit the JS hard gate; `it.fails` keeps the suite green while making the
// gaps explicit and forcing a flip back to normal `it` when restored.
// If orion/Tin explicitly accept them as limitations, keep them documented.
describe("markdown matrix: restored parity edge cases", () => {
  it("triple emphasis ***both*** renders <strong><em>", () => {
    const html = mdHtml("***both***");
    expect(html).toContain("<strong><em>both</em></strong>");
  });

  it("&quot;/&apos;/numeric entities decode once", () => {
    const html = mdHtml("&quot;x&quot; &apos;y&apos; &#39;z&#39;");
    expect(html).toContain("&quot;x&quot;");
    expect(html).toContain("&#x27;y&#x27;");
    expect(html).toContain("&#x27;z&#x27;");
  });

  it("loose list keeps blank-line continuation inside one list item", () => {
    const html = mdHtml("- first para\n\n  second para\n\n- item two");
    expect((html.match(/<ul>/g) ?? []).length).toBe(1);
    expect(html).toMatch(/<li>[\s\S]*second para[\s\S]*<\/li>/);
  });
});
