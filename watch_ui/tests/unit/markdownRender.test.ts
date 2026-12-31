import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import { PostCard } from "../../src/components/board/PostCard";
import { EventCard } from "../../src/components/stream/EventCard";
import { renderBoardMarkdown } from "../../src/lib/boardMarkdown";
import { makePost } from "./helpers";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

function htmlOf(node: unknown): string {
  return renderToStaticMarkup(createElement("div", null, node as never));
}

describe("shared GFM-ish markdown rendering", () => {
  it("renders headings, emphasis, strike, inline code, lists, tasks, quotes, hr and tables", () => {
    const md = [
      "# Heading",
      "",
      "**bold** *italic* ~~gone~~ `code <b>`",
      "",
      "- one",
      "- [ ] todo",
      "- [x] done",
      "",
      "1. first",
      "2. second",
      "",
      "> quoted **line**",
      "",
      "---",
      "",
      "| Left | Center | Right |",
      "| :--- | :---: | ---: |",
      "| a | b | c |",
    ].join("\n");
    const html = htmlOf(renderBoardMarkdown(md));
    expect(html).toContain("<h1>Heading</h1>");
    expect(html).toContain("<strong>bold</strong>");
    expect(html).toContain("<em>italic</em>");
    expect(html).toContain("<del>gone</del>");
    expect(html).toContain("<code>code &lt;b&gt;</code>");
    expect(html).toContain("<ul><li>one</li>");
    expect(html).toContain('<li class="task"><input type="checkbox" disabled=""/>todo</li>');
    expect(html).toContain('<li class="task"><input type="checkbox" disabled="" checked=""/>done</li>');
    expect(html).toContain("<ol><li>first</li><li>second</li></ol>");
    expect(html).toContain("<blockquote><p>quoted <strong>line</strong></p></blockquote>");
    expect(html).toContain("<hr/>");
    expect(html).toContain('<div class="md-table-wrap">');
    expect(html).not.toContain('tabindex="0"');
    expect(html).toContain("<table><thead><tr>");
    expect(html).toContain('<th style="text-align:center">Center</th>');
    expect(html).toContain('<td style="text-align:right">c</td>');
  });

  it("renders fenced code blocks with language label, copy button, escaping and partial fences", () => {
    const md = "before\n```ts\nconst x = a < b && c > d;\n**not bold** <script>x</script>\n```\nafter";
    const html = htmlOf(renderBoardMarkdown(md));
    expect(html).toContain('class="md-code"');
    expect(html).toContain('class="md-lang">ts</span>');
    expect(html).toContain('class="md-copy"');
    expect(html).toContain('class="language-ts"');
    expect(html).toContain("const x = a &lt; b &amp;&amp; c &gt; d;");
    expect(html).toContain("**not bold** &lt;script&gt;x&lt;/script&gt;");
    expect(html).not.toContain("<script>");
    expect(html).toContain("<p>before</p>");
    expect(html).toContain("<p>after</p>");

    // Streaming partial fence (no closing fence) stays a code block, never raw HTML.
    const partial = htmlOf(renderBoardMarkdown("hello\n```js\nconst y = 1 < 2"));
    expect(partial).toContain("<p>hello</p>");
    expect(partial).toContain('class="language-js"');
    expect(partial).toContain("const y = 1 &lt; 2");
  });

  it("escapes raw HTML and blocks javascript:/data: links while allowing safe http(s) links", () => {
    const md = [
      "<script>alert(1)</script>",
      "<img src=x onerror=alert(1)>",
      "[bad](javascript:alert(1))",
      "[data](data:text/html,<script>x</script>)",
      "[ok](https://example.com/a?b=1&c=2)",
      "bare https://example.com/x?y=1",
    ].join("\n\n");
    const html = htmlOf(renderBoardMarkdown(md));
    expect(html).not.toContain("<script>");
    expect(html).not.toContain("<img");
    expect(html).toContain("&lt;script&gt;alert(1)&lt;/script&gt;");
    expect(html).not.toContain('href="javascript');
    expect(html).not.toContain('href="data');
    expect(html).not.toContain("javascript");
    expect(html).toContain(">bad<");
    expect(html).toContain('href="https://example.com/a?b=1&amp;c=2"');
    expect(html).toContain('rel="noopener noreferrer"');
    expect(html).toContain('href="https://example.com/x?y=1"');
  });

  it("preserves mention pills in board posts and rejects unsafe mention colors", () => {
    const known = new Set(["aria", "wave15"]);
    const html = htmlOf(
      renderBoardMarkdown(
        "hey @aria ping @#wave15 mail a@b.com @ghost `@aria` https://x.com/@aria",
        (name) => (name === "aria" ? "red;background:url(javascript:1)" : "#22d3ee"),
        known,
      ),
    );
    expect((html.match(/class="mention"/g) ?? []).length).toBe(2);
    expect(html).toContain(">@aria</span>");
    expect(html).toContain(">@#wave15</span>");
    expect(html).toContain("a@b.com");
    expect(html).not.toContain(">@ghost</span>");
    expect(html).toContain("<code>@aria</code>");
    expect(html).toContain('href="https://x.com/@aria"');
    expect(html).not.toContain("background:url");
    expect(html).toContain("color:#60a5fa");
  });
});

describe("stream EventCard markdown rendering", () => {
  it("renders assistant text/final/thinking/deltas as markdown and keeps tool_result as raw pre", () => {
    const prose = "## Result\n\n**done** with `code` and [link](https://example.com)";
    const textHtml = renderToStaticMarkup(
      createElement(EventCard, {
        event: { type: "text", turn: 1, step: 1, text: prose },
        workerColor: "#38bdf8",
      }),
    );
    expect(textHtml).toContain('class="ev-md md"');
    expect(textHtml).toContain("<h2>Result</h2>");
    expect(textHtml).toContain("<strong>done</strong>");
    expect(textHtml).toContain("<code>code</code>");
    expect(textHtml).toContain('href="https://example.com"');

    const deltaHtml = renderToStaticMarkup(
      createElement(EventCard, {
        event: {
          type: "assistant_delta",
          turn: 1,
          step: 1,
          text: "streaming\n```ts\nconst z = 1 < 2",
        },
        workerColor: "#38bdf8",
      }),
    );
    expect(deltaHtml).toContain("streaming");
    expect(deltaHtml).toContain('class="md-code"');
    expect(deltaHtml).toContain('class="md-lang">ts</span>');
    expect(deltaHtml).toContain("const z = 1 &lt; 2");

    const toolHtml = renderToStaticMarkup(
      createElement(EventCard, {
        event: { type: "tool_result", status: "completed", output: "**not markdown** <b>x</b>\n```\ncode" },
        workerColor: "#38bdf8",
      }),
    );
    expect(toolHtml).toContain("<pre>");
    expect(toolHtml).not.toContain('class="ev-md');
    expect(toolHtml).not.toContain("<strong>");
    expect(toolHtml).toContain("**not markdown** &lt;b&gt;x&lt;/b&gt;");
  });

  it("escapes XSS and blocks unsafe URLs in stream markdown", () => {
    const html = renderToStaticMarkup(
      createElement(EventCard, {
        event: {
          type: "final",
          turn: 1,
          step: 1,
          text: "<script>alert(1)</script>\n\n[x](javascript:alert(1)) [y](data:text/html,x)",
        },
        workerColor: "#38bdf8",
      }),
    );
    expect(html).not.toContain("<script>");
    expect(html).toContain("&lt;script&gt;alert(1)&lt;/script&gt;");
    expect(html).not.toContain('href="javascript');
    expect(html).not.toContain('href="data');
  });
});

describe("PostCard markdown", () => {
  it("renders GFM markdown and mentions inside a post card", () => {
    const html = renderToStaticMarkup(
      createElement(PostCard, {
        post: makePost(1, { from: "aria", text: "**bold** @orion\n\n| a | b |\n| --- | --- |\n| 1 | 2 |" }),
        operator: { name: "Tin", role: "Operator" },
        knownMentions: new Set(["orion"]),
      }),
    );
    expect(html).toContain('class="post-body"');
    expect(html).toContain("<strong>bold</strong>");
    expect(html).toContain('class="mention"');
    expect(html).toContain("<table><thead><tr>");
    expect(html).toContain("<td>1</td><td>2</td>");
  });

  it("renders safe GFM edge cases (soft/hard breaks, escapes, images, links, CJK, tables, nested lists)", () => {
    const md = [
      "line one",
      "line two  ",
      "line three\\",
      "line four",
      "",
      "\\*literal\\* &amp; &lt;script&gt; 10~20 ~~gone~~",
      "",
      "**中文，标点**",
      "",
      "![alt](https://example.com/p.png) ![bad](javascript:alert(1)) ![local](file:///x.png)",
      "",
      "[paren](https://example.com/a_(b) \"title\") [mail](mailto:a@b.com) [up](HTTPS://EXAMPLE.COM/x)",
      "",
      "| A | B | C | D |",
      "| --- | :---: | ---: | --- |",
      "| 1 | 2 |",
      "",
      "- parent",
      "  - child",
      "- [x] done",
      "",
      "1. loose one",
      "",
      "2. loose two",
    ].join("\n");
    const html = htmlOf(renderBoardMarkdown(md));
    expect(html).toContain("line one line two<br/>line three<br/>line four");
    expect(html).toContain("*literal* &amp; &lt;script&gt; 10~20 <del>gone</del>");
    expect(html).toContain("<strong>中文，标点</strong>");
    expect(html).not.toContain("<img");
    expect(html).not.toContain("javascript");
    expect(html).not.toContain("file:///x.png");
    expect(html).toContain("alt bad local");
    expect(html).toContain('href="https://example.com/a_(b)"');
    expect(html).toContain('href="mailto:a@b.com"');
    expect(html).toContain('href="HTTPS://EXAMPLE.COM/x"');
    expect(html).toContain("<td></td>");
    expect(html).toContain("<ul><li>parent<ul><li>child</li></ul></li>");
    expect(html).toContain('<input type="checkbox" disabled="" checked=""/>done');
  });
});
