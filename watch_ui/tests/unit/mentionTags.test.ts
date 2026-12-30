import { describe, expect, it } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import {
  filterConfirmedTags,
  filteredMentions,
  highlightMentionSegments,
  isBulkInput,
  mentionContextAt,
  neutralizeUnconfirmedMentions,
} from "../../src/components/board/MentionMenu";
import {
  buildKnownMentionNames,
  renderBoardMarkdown,
} from "../../src/lib/boardMarkdown";

describe("composer tag confirmation (Tab-required mentions)", () => {
  it("keeps only tags still present as @tokens in the text", () => {
    expect(filterConfirmedTags("@orion hi @all", ["orion", "all", "knox"])).toEqual([
      "orion",
      "all",
    ]);
    expect(filterConfirmedTags("@orion2 hi", ["orion"])).toEqual([]);
    expect(filterConfirmedTags("no tags here", ["orion"])).toEqual([]);
  });

  it("neutralizes unconfirmed @tokens while preserving Tab-confirmed tags", () => {
    const text = "@orion please ping @all and @knox, mail me@example.com";
    const out = neutralizeUnconfirmedMentions(text, ["orion"]);
    expect(out).toContain("@orion");
    expect(out).not.toMatch(/@all/);
    expect(out).not.toMatch(/@knox/);
    expect(out).toContain("@\u200ball");
    expect(out).toContain("@\u200bknox");
    // Email addresses stay untouched and are not treated as mentions.
    expect(out).toContain("me@example.com");
  });

  it("does not rewrite @tokens inside URLs or code spans", () => {
    const text = "@orion see https://example.com/@all and `@knox` then @bad";
    const out = neutralizeUnconfirmedMentions(text, ["orion"]);
    expect(out).toContain("@orion");
    expect(out).toContain("https://example.com/@all");
    expect(out).toContain("`@knox`");
    expect(out).toContain("@\u200bbad");
  });

  it("keeps confirmed tags when unrelated text is pasted afterwards", () => {
    const confirmed = ["orion"];
    const text = "@orion  hello";
    expect(filterConfirmedTags(text, confirmed)).toEqual(["orion"]);
    expect(neutralizeUnconfirmedMentions(text, confirmed)).toBe("@orion  hello");
  });

  it("offers @#channel candidates and preserves Tab-confirmed channel tags", () => {
    expect(mentionContextAt("@#wa", 4)).toEqual({
      start: 0,
      end: 4,
      query: "#wa",
      mode: "mention",
    });
    const items = filteredMentions(
      "#wa",
      [{ name: "orion", role: "lead", state: "working", model: "m" }],
      [{ name: "wave15", subscribers: [] }],
    );
    expect(items.some((i) => i.value === "#wave15" && i.kind === "channel")).toBe(true);
    const text = "@#wave15 ping @all";
    const out = neutralizeUnconfirmedMentions(text, ["#wave15"]);
    expect(out).toContain("@#wave15");
    expect(out).not.toMatch(/@all/);
    expect(out).toContain("@\u200ball");
  });

  it("splits composer text so only confirmed tags get inline highlight", () => {
    const segments = highlightMentionSegments(
      "@orion hi @all and @#wave15",
      ["orion", "#wave15"],
    );
    expect(segments.filter((s) => s.mention).map((s) => s.text)).toEqual([
      "@orion",
      "@#wave15",
    ]);
    expect(segments.map((s) => s.text).join("")).toBe("@orion hi @all and @#wave15");
    expect(segments.find((s) => s.text.includes("@all"))?.mention).toBe(false);
  });

  it("matches the backend token rules for mention contexts", () => {
    expect(mentionContextAt("hi @or", 6)).toEqual({
      start: 3,
      end: 6,
      query: "or",
      mode: "mention",
    });
    expect(mentionContextAt("hi @all ", 8)).toBeNull();
    expect(mentionContextAt("mail me@example.com", 8)).toBeNull();
  });

  it("classifies paste/drop and multi-character jumps as bulk input", () => {
    expect(isBulkInput("", "@all", "insertFromPaste")).toBe(true);
    expect(isBulkInput("", "@all", "insertFromDrop")).toBe(true);
    expect(isBulkInput("hi", "hi @ar", "insertText")).toBe(true);
    expect(isBulkInput("hi @", "hi @a", "insertText")).toBe(false);
    expect(isBulkInput("hi @ar", "hi @a", "deleteContentBackward")).toBe(false);
  });

  it("renders mention pills only for known names/channels and leaves emails plain", () => {
    const known = buildKnownMentionNames(
      [{ name: "orion", role: "Co-Coordinator", state: "working", model: "m" }],
      { name: "Vo Trong Tin", role: "Operator" },
      [{ name: "wave15", subscribers: [] }],
    );
    const html = renderToStaticMarkup(
      createElement(
        "div",
        null,
        renderBoardMarkdown(
          "@orion hi @all mail a@b.com @unknown @#wave15",
          () => "#22d3ee",
          known,
        ),
      ),
    );
    expect((html.match(/class="mention"/g) ?? []).length).toBe(3);
    expect(html).toContain("@orion");
    expect(html).toContain("@all");
    expect(html).toContain("@#wave15");
    expect(html).toContain("a@b.com");
    expect(html).toContain("@unknown");
  });
});
