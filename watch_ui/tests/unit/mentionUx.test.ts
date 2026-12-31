/**
 * Mention UX regression tests (tess, #1816):
 *  - chatbox pills only for known names / @all / @#channel, email-safe boundary
 *  - accidental pasted/unconfirmed @tokens never become active mentions
 *  - Taskboard -> PostCard -> boardMarkdown known-name wiring
 */
import { describe, expect, it } from "vitest";
import { createElement, Fragment } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import {
  agentColor,
  buildKnownMentionNames,
  operatorNameAliases,
  renderBoardMarkdown,
} from "../../src/lib/boardMarkdown";
import {
  filterConfirmedTags,
  highlightMentionSegments,
  neutralizeUnconfirmedMentions,
} from "../../src/components/board/MentionMenu";
import { Composer } from "../../src/components/board/Composer";
import { Taskboard } from "../../src/components/board/Taskboard";
import { operatorPostHighlight } from "../../src/components/board/PostCard";
import { makeChannel, makePost, makeWorker } from "./helpers";

function htmlOf(node: unknown): string {
  return renderToStaticMarkup(createElement(Fragment, null, node as never));
}

const mentionSpans = (html: string): string[] => html.match(/<span class="mention"[^>]*>[^<]*<\/span>/g) ?? [];

describe("known mention names", () => {
  it("collects workers (incl. historical/killed), groups, operator, special roles and channels", () => {
    const names = buildKnownMentionNames(
      [
        makeWorker("aria", { state: "working" }),
        makeWorker("knox", { state: "killed" }),
        makeWorker("worker-1"),
        makeWorker("worker-2"),
      ],
      { name: "operator", role: "owner" },
      [makeChannel("main"), makeChannel("wave15")],
    );
    for (const n of ["aria", "knox", "worker-1", "worker-2", "worker", "operator", "all", "coordinator", "system", "main", "wave15"]) {
      expect(names.has(n), `expected known mention ${n}`).toBe(true);
    }
    expect(names.has("ghost")).toBe(false);
  });
});

describe("boardMarkdown mention pills", () => {
  const known = new Set(["aria", "all", "wave15", "operator"]);

  it("styles known @name/@all/@#channel as .mention pills and leaves unknown/email/code/URL plain", () => {
    const text = "hey @aria and @all, ping @#wave15; mail a@b.com; unknown @ghost; `@aria`; https://x.com/@aria";
    const html = htmlOf(renderBoardMarkdown(text, undefined, known));
    const spans = mentionSpans(html);
    expect(spans).toHaveLength(3);
    expect(html).toContain(">@aria</span>");
    expect(html).toContain(">@all</span>");
    expect(html).toContain(">@#wave15</span>");
    // Email is preserved verbatim and never split into a mention pill.
    expect(html).toContain("a@b.com");
    expect(html).not.toContain("a<span class=\"mention\"");
    // Unknown name stays plain text.
    expect(html).toContain("@ghost");
    expect(html).not.toContain(">@ghost</span>");
    // Inline code and URLs are not mention-pilled.
    expect(html).toMatch(/<code>@aria<\/code>/);
    expect(html).toMatch(/<a [^>]*>https:\/\/x\.com\/@aria<\/a>/);
  });

  it("allows punctuation boundaries like (@aria) and start-of-line mentions", () => {
    const html = htmlOf(renderBoardMarkdown("@aria ping (@all)", undefined, known));
    expect(mentionSpans(html)).toHaveLength(2);
  });

  it("keeps legacy 2-arg calls boundary-safe (email unstyled, standalone @name styled)", () => {
    const html = htmlOf(renderBoardMarkdown("mail a@b.com to @aria"));
    const spans = mentionSpans(html);
    expect(spans).toHaveLength(1);
    expect(html).toContain(">@aria</span>");
    expect(html).toContain("a@b.com");
  });

  it("Taskboard passes known names to PostCard: known names pill, email/unknown plain", () => {
    const html = renderToStaticMarkup(
      createElement(Taskboard, {
        swarmTitle: "Mention Board",
        posts: [makePost(1, { text: "hey @aria and @all, ping @ghost, mail a@b.com" })],
        postsVersion: 1,
        operator: { name: "operator", role: "owner" },
        workers: [makeWorker("aria")],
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
    const spans = mentionSpans(html);
    expect(spans).toHaveLength(2);
    expect(html).toContain(">@aria</span>");
    expect(html).toContain(">@all</span>");
    expect(html).toContain("a@b.com");
    expect(html).not.toContain(">@ghost</span>");
    expect(html).not.toContain(">@b</span>");
  });
});

describe("unconfirmed @token neutralization (Tab-only mentions)", () => {
  it("neutralizes pasted/unconfirmed @all/@name but preserves Tab-confirmed tags and emails", () => {
    const out = neutralizeUnconfirmedMentions("hi @all and @aria, mail a@b.com", ["aria"]);
    expect(out).toBe("hi @\u200ball and @aria, mail a@b.com");
    // Neutralized token renders as plain text in the chatbox even if name is known.
    const html = htmlOf(renderBoardMarkdown(out, undefined, new Set(["all", "aria"])));
    const spans = mentionSpans(html);
    expect(spans).toHaveLength(1);
    expect(html).toContain(">@aria</span>");
    expect(html).not.toContain(">@all</span>");
  });

  it("neutralizes every @token when nothing was confirmed via Tab", () => {
    const out = neutralizeUnconfirmedMentions("@all @aria @#wave15 plain", []);
    expect(out).toBe("@\u200ball @\u200baria @\u200b#wave15 plain");
    expect(mentionSpans(htmlOf(renderBoardMarkdown(out, undefined, new Set(["all", "aria", "wave15"]))))).toHaveLength(0);
  });

  it("filterConfirmedTags keeps only tags still present in the text (case-insensitive)", () => {
    expect(filterConfirmedTags("hey @aria and @ALL", ["aria", "all", "bob"])).toEqual(["aria", "all"]);
    expect(filterConfirmedTags("no tags here", ["aria"])).toEqual([]);
    expect(filterConfirmedTags("", ["aria"])).toEqual([]);
  });
});

describe("composer inline mention highlight segments (#1906)", () => {
  it("splits confirmed mention tokens into highlight segments while preserving exact text", () => {
    const text = "hi @aria and @all, mail a@b.com";
    const segs = highlightMentionSegments(text, ["aria"]);
    expect(segs.map((s) => s.text).join("")).toBe(text);
    expect(segs.filter((s) => s.mention).map((s) => s.text)).toEqual(["@aria"]);
    expect(segs[1]).toEqual({ text: "@aria", mention: true });
    // Unconfirmed @all and the email stay plain.
    expect(segs.some((s) => s.mention && s.text.includes("@all"))).toBe(false);
    expect(segs.some((s) => s.mention && s.text.includes("@b"))).toBe(false);
  });

  it("handles case-insensitive confirmed names, channels, multiple tags, and empty states", () => {
    const multi = highlightMentionSegments("@ARIA @#wave15 @all", ["aria", "#wave15"]);
    expect(multi.map((s) => s.text).join("")).toBe("@ARIA @#wave15 @all");
    expect(multi.filter((s) => s.mention).map((s) => s.text)).toEqual(["@ARIA", "@#wave15"]);
    expect(highlightMentionSegments("", ["aria"])).toEqual([]);
    expect(highlightMentionSegments("plain text", [])).toEqual([{ text: "plain text", mention: false }]);
    expect(highlightMentionSegments("hello @aria", [])).toEqual([{ text: "hello @aria", mention: false }]);
    expect(highlightMentionSegments("no tags here", ["aria"])).toEqual([
      { text: "no tags here", mention: false },
    ]);
  });

  it("renders the Composer input shell and only mounts the mirror when tags are confirmed", () => {
    const html = renderToStaticMarkup(
      createElement(Composer, {
        channels: [makeChannel("main")],
        workers: [makeWorker("aria")],
        operator: { name: "operator", role: "owner" },
        defaultChannel: "main",
        activeChannel: "main",
        onSend: async () => ({ ok: true }),
      }),
    );
    expect(html).toContain('class="compose-input-shell"');
    expect(html).toContain("textarea");
    // No confirmed tags on a fresh draft -> mirror not mounted (zero overlay cost).
    expect(html).not.toContain("compose-mirror");
  });
});

describe("composer static help removed", () => {
  it("renders no static Enter/Shift+Enter/@all help string", () => {
    const html = renderToStaticMarkup(
      createElement(Composer, {
        channels: [makeChannel("main")],
        workers: [makeWorker("aria")],
        operator: { name: "operator", role: "owner" },
        defaultChannel: "main",
        activeChannel: "main",
        onSend: async () => ({ ok: true }),
      }),
    );
    expect(html).not.toContain("Enter to send");
    expect(html).not.toContain("Shift+Enter newline");
    expect(html).not.toContain("@all wakes everyone");
    expect(html).toContain("textarea");
    expect(html).toContain("/room-update &lt;task&gt;");
  });
});

describe("operator message highlights (#1843)", () => {
  const operator = { name: "Vo Trong Tin", role: "owner" };

  it("classifies own posts and line-leading @<operator.name> mentions case-insensitively with @operator fallback", () => {
    expect(operatorPostHighlight("Vo Trong Tin", "hello team", operator)).toBe("own");
    // Own post wins even when the text also tags the operator.
    expect(operatorPostHighlight("Vo Trong Tin", "note to @Vo Trong Tin", operator)).toBe("own");
    expect(operatorPostHighlight("aria", "@Vo Trong Tin — ping please", operator)).toBe("addressed");
    expect(operatorPostHighlight("aria", "@vo trong tin! PING", operator)).toBe("addressed");
    expect(operatorPostHighlight("aria", "@VO TRONG TIN, check this", operator)).toBe("addressed");
    expect(operatorPostHighlight("aria", "@operator for review", operator)).toBe("addressed");
    expect(operatorPostHighlight("aria", "  @Vo Trong Tin leading spaces", operator)).toBe("addressed");
    // Markdown quote / bullet / heading markers before the mention still count.
    expect(operatorPostHighlight("aria", "> @Vo Trong Tin quoted", operator)).toBe("addressed");
    expect(operatorPostHighlight("aria", "- @Vo Trong Tin bullet", operator)).toBe("addressed");
    expect(operatorPostHighlight("aria", "+ @Vo Trong Tin plus bullet", operator)).toBe("addressed");
    expect(operatorPostHighlight("aria", "# @Vo Trong Tin heading", operator)).toBe("addressed");
    expect(operatorPostHighlight("aria", "1. @Vo Trong Tin numbered", operator)).toBe("addressed");
    expect(operatorPostHighlight("aria", "> - @Vo Trong Tin nested", operator)).toBe("addressed");
    // Replies opening with another mention then the operator (#1811/#1840 style).
    expect(operatorPostHighlight("aria", "@orion @Vo Trong Tin — reply", operator)).toBe("addressed");
    // Coordinator dispatch convention: status tag between leading mentions.
    expect(operatorPostHighlight("orion", "@coordinator [done] @Vo Trong Tin — shipped", operator)).toBe("addressed");
    expect(operatorPostHighlight("orion", "@coordinator [DONE] @Vo Trong Tin — shipped", operator)).toBe("addressed");
    expect(operatorPostHighlight("orion", "@coordinator [error] @Vo Trong Tin — blocked", operator)).toBe("addressed");
    expect(operatorPostHighlight("aria", "@orion, @operator hi", operator)).toBe("addressed");
    expect(operatorPostHighlight("aria", "@#wave15 @Vo Trong Tin — hi", operator)).toBe("addressed");
    expect(operatorPostHighlight("aria", "@orion: @Vo Trong Tin hi", operator)).toBe("addressed");
    expect(operatorPostHighlight("aria", "@Vo Trong Tin. Done", operator)).toBe("addressed");
    expect(operatorPostHighlight("aria", "@operator. Next sentence", operator)).toBe("addressed");
    // Multiline: any line starting with the mention counts.
    expect(operatorPostHighlight("aria", "first line\n@Vo Trong Tin second line", operator)).toBe("addressed");
    expect(operatorPostHighlight("aria", "hello", operator)).toBeNull();
    expect(operatorPostHighlight("aria", "hello @Vo Trong Tin", null)).toBeNull();
  });

  it("ignores inline/parenthetical prose mentions and extended/partial/email forms (#1954)", () => {
    // Inline prose mention in a post addressed to someone else (#1856-like).
    expect(
      operatorPostHighlight(
        "orion",
        "@tess — operator #1843 wants taskboard highlights; e.g. `@Vo Trong Tin` with spaces, not a worker mention",
        operator,
      ),
    ).toBeNull();
    // Inline mention in review prose (#1885-like).
    expect(
      operatorPostHighlight("vdom", "Confirmed aria P1 on current source; review notes for @Vo Trong Tin are inline.", operator),
    ).toBeNull();
    expect(operatorPostHighlight("aria", "ping @Vo Trong Tin please", operator)).toBeNull();
    expect(operatorPostHighlight("aria", "cc @operator for review", operator)).toBeNull();
    expect(operatorPostHighlight("aria", "(see @Vo Trong Tin)", operator)).toBeNull();
    expect(operatorPostHighlight("aria", "@orion — prose about @Vo Trong Tin later", operator)).toBeNull();
    expect(operatorPostHighlight("orion", "@coordinator [done] — prose mentions @Vo Trong Tin", operator)).toBeNull();
    expect(operatorPostHighlight("aria", "@orion @all — review text mentioning @Vo Trong Tin", operator)).toBeNull();
    expect(operatorPostHighlight("aria", "@#wave15 @all — prose @Vo Trong Tin", operator)).toBeNull();
    // Line-leading extended/partial/email forms still must not match.
    expect(operatorPostHighlight("aria", "@Vo Trong Tin2 hi", operator)).toBeNull();
    expect(operatorPostHighlight("aria", "@Vo Trong Tin_2 hi", operator)).toBeNull();
    expect(operatorPostHighlight("aria", "a@Vo Trong Tin hi", operator)).toBeNull();
    expect(operatorPostHighlight("aria", "a@operator.example hi", operator)).toBeNull();
    expect(operatorPostHighlight("aria", "@operator.example hi", operator)).toBeNull();
    expect(operatorPostHighlight("aria", "@Vo Trong Tin2 @orion", operator)).toBeNull();
    expect(operatorPostHighlight("aria", "@Vo Trong hi", operator)).toBeNull();
    expect(operatorPostHighlight("aria", "Vo Trong Tin said hi", operator)).toBeNull();
  });

  it("ignores @<operator.name> quoted inside inline/fenced code or URLs", () => {
    expect(operatorPostHighlight("aria", "see `@Vo Trong Tin` in docs", operator)).toBeNull();
    expect(operatorPostHighlight("aria", "```\n@Vo Trong Tin\n```", operator)).toBeNull();
    expect(operatorPostHighlight("aria", "https://example.com/@Vo Trong Tin", operator)).toBeNull();
    expect(operatorPostHighlight("aria", "`@Vo Trong Tin` inline only", operator)).toBeNull();
    expect(operatorPostHighlight("aria", "`code`\n@Vo Trong Tin next line", operator)).toBe("addressed");
    expect(operatorPostHighlight("aria", "```\n@Vo Trong Tin\n```\n@Vo Trong Tin after fence", operator)).toBe("addressed");
  });

  it("renders .operator-own + 'you' badge and .addressed-to-operator + 'to you' badge in Taskboard", () => {
    const html = renderToStaticMarkup(
      createElement(Taskboard, {
        swarmTitle: "Highlight Board",
        posts: [
          makePost(1, { from: "Vo Trong Tin", text: "my own update" }),
          makePost(2, { from: "aria", text: "@vo trong tin please" }),
          makePost(3, { from: "vera", text: "nothing special" }),
          makePost(4, {
            from: "cato",
            text: "@tess example mention for @Vo Trong Tin; @Vo Trong Tin2 a@Vo Trong Tin a@operator.example",
          }),
        ],
        postsVersion: 1,
        operator,
        workers: [makeWorker("aria"), makeWorker("vera"), makeWorker("cato")],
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
    expect(html).toContain("you-badge");
    expect(html).toContain("to-you-badge");
    // Own post has the 'you' badge; addressed post has 'to you'; false-positive post neither.
    const ownCard = html.slice(html.indexOf('id="post-1"'), html.indexOf('id="post-2"'));
    const addrCard = html.slice(html.indexOf('id="post-2"'), html.indexOf('id="post-3"'));
    const plainCard = html.slice(html.indexOf('id="post-3"'), html.indexOf('id="post-4"'));
    const falseCard = html.slice(html.indexOf('id="post-4"'));
    expect(ownCard).toContain('class="op-badge you-badge"');
    expect(ownCard).not.toContain('class="op-badge to-you-badge"');
    expect(ownCard).toContain("border-left-color:#38bdf8");
    expect(addrCard).toContain('class="op-badge to-you-badge"');
    expect(addrCard).not.toContain('class="op-badge you-badge"');
    expect(addrCard).toContain("border-left-color:#4ade80");
    expect(plainCard).not.toContain("operator-own");
    expect(plainCard).not.toContain("addressed-to-operator");
    expect(falseCard).not.toContain("addressed-to-operator");
    expect(falseCard).not.toContain("to-you-badge");
  });

  it("supports the Tin / Vo Trong Tin operator-name family for historical + renamed posts", () => {
    const tinOp = { name: "Tin", role: "owner" };
    expect(operatorNameAliases(tinOp)).toEqual(["Tin", "Vo Trong Tin"]);
    expect(operatorNameAliases(operator)).toEqual(["Vo Trong Tin", "Tin"]);
    // Historical posts authored as "Vo Trong Tin" remain own after rename.
    expect(operatorPostHighlight("Vo Trong Tin", "old post", tinOp)).toBe("own");
    expect(operatorPostHighlight("Tin", "new post", tinOp)).toBe("own");
    expect(operatorPostHighlight("aria", "@Vo Trong Tin — hi", tinOp)).toBe("addressed");
    expect(operatorPostHighlight("aria", "@Tin — hi", tinOp)).toBe("addressed");
    expect(operatorPostHighlight("aria", "@Tina hi", tinOp)).toBeNull();
    expect(operatorPostHighlight("aria", "@Tin2 hi", tinOp)).toBeNull();
    expect(operatorPostHighlight("aria", "prose @Tin later", tinOp)).toBeNull();
    // Known names + operator color keep both aliases.
    const names = buildKnownMentionNames([], tinOp, [makeChannel("main")]);
    expect(names.has("Tin")).toBe(true);
    expect(names.has("Vo Trong Tin")).toBe(true);
    expect(agentColor("Vo Trong Tin", tinOp)).toBe("#34d399");
    expect(agentColor("Tin", tinOp)).toBe("#34d399");
    // Unrelated operator names don't inherit the alias family.
    expect(operatorNameAliases({ name: "Alice", role: "owner" })).toEqual(["Alice"]);
    expect(operatorPostHighlight("Tin", "hi", { name: "Alice", role: "owner" })).toBeNull();
  });

  it("renders historical own + renamed addressed highlights after operator rename to Tin", () => {
    const html = renderToStaticMarkup(
      createElement(Taskboard, {
        swarmTitle: "Renamed Board",
        posts: [
          makePost(1, { from: "Vo Trong Tin", text: "historical own message" }),
          makePost(2, { from: "aria", text: "@Tin please check" }),
          makePost(3, { from: "vera", text: "prose about @Tin later" }),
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
    expect(html).toContain("you-badge");
    expect(html).toContain("to-you-badge");
    expect(html).toContain("@Tin");
    // Historical post by "Vo Trong Tin" keeps the operator role pill via aliases.
    const ownCard = html.slice(html.indexOf('id="post-1"'), html.indexOf('id="post-2"'));
    expect(ownCard).toContain('class="author-role mono">owner<');
    expect(ownCard).toContain('class="op-badge you-badge"');
  });
});
