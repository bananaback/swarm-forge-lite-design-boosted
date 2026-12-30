// Shared test scaffolding/helpers for watch_ui unit + perf tests.
// Owned by tess; import from tests/unit/*.test.ts only (never shipped).

import type {
  ChannelInfo,
  Post,
  ResourceInfo,
  StreamMeta,
  SwarmData,
  WorkerInfo,
} from "../../src/types";

/** Measure elapsed wall-clock milliseconds for a synchronous function. */
export function measureMs(fn: () => void, iterations = 1): number {
  const start = performance.now();
  for (let i = 0; i < iterations; i += 1) fn();
  return (performance.now() - start) / iterations;
}

export function makePost(seq: number, overrides: Partial<Post> = {}): Post {
  return {
    seq,
    timestamp: new Date(1_700_000_000_000 + seq * 1000).toISOString(),
    from: overrides.from ?? (seq % 2 === 0 ? "nova" : "vera"),
    channel: overrides.channel ?? "wave15",
    text: overrides.text ?? `post #${seq} message body`,
    ...overrides,
  };
}

export function makeWorker(name: string, overrides: Partial<WorkerInfo> = {}): WorkerInfo {
  return {
    name,
    role: overrides.role ?? "worker",
    state: overrides.state ?? "waiting",
    model: overrides.model ?? "mock-model",
    ...overrides,
  };
}

export function makeChannel(name: string, overrides: Partial<ChannelInfo> = {}): ChannelInfo {
  return { name, subscribers: [], ...overrides };
}

export function makeResource(id: string, overrides: Partial<ResourceInfo> = {}): ResourceInfo {
  return { id, kind: overrides.kind ?? "gpu", ...overrides };
}

/** Build a SwarmData snapshot with `postCount` posts (default 1360). */
export function makeSwarm(postCount = 1360, overrides: Partial<SwarmData> = {}): SwarmData {
  const posts: Post[] = [];
  for (let seq = 1; seq <= postCount; seq += 1) {
    posts.push(
      makePost(seq, {
        from: seq % 3 === 0 ? "orion" : seq % 2 === 0 ? "nova" : "vera",
        text: `post #${seq} — evidence line with \`code\` and a short sentence for reducer benchmarks`,
      }),
    );
  }
  return {
    id: "sw-test",
    title: "Test Swarm",
    cwd: "/tmp/test-swarm",
    updatedAt: new Date().toISOString(),
    headSeq: postCount,
    channels: [makeChannel("main"), makeChannel("wave15")],
    resources: [makeResource("gpu", { holder: "knox", task: "bench" }), makeResource("cpu", {})],
    activity: [],
    timers: [],
    posts,
    workers: [makeWorker("orion", { role: "Co-Coordinator", state: "working" }), makeWorker("vera")],
    operator: { name: "operator", role: "owner" },
    ...overrides,
  };
}

export function makeMeta(swarm: SwarmData): StreamMeta {
  return {
    workers: swarm.workers,
    channels: swarm.channels,
    resources: swarm.resources,
    activity: swarm.activity,
    timers: swarm.timers,
    title: swarm.title,
    headSeq: swarm.headSeq,
  };
}

/**
 * Synthetic large markdown document for docMarkdown performance budgets:
 * headings, paragraphs, code fences, lists, blockquotes, links, hr, and a
 * 824-row table (20 tables' worth of rows) with alignment + pipes in code.
 */
export function buildLargeMarkdown(targetRows = 824): string {
  const lines: string[] = [];
  lines.push("# Master Feature List (synthetic benchmark)");
  lines.push("");
  lines.push("Intro paragraph with **bold**, *italic*, `inline code`, and a [link](https://example.com/path).");
  lines.push("");
  lines.push("## Section 1 — headings and paragraphs");
  lines.push("");
  for (let i = 0; i < 120; i += 1) {
    lines.push(
      `Paragraph ${i}: deterministic text for markdown rendering benchmarks with \`code_${i}\` and **emphasis** plus trailing words to reach a realistic byte budget.`,
    );
    lines.push("");
  }
  lines.push("```ts");
  lines.push("export function demo(x: number): number {");
  lines.push("  return x * 2;");
  lines.push("}");
  lines.push("```");
  lines.push("");
  lines.push("> Blockquote line with a [ref](https://example.com) and `inline`.");
  lines.push("");
  lines.push("- bullet one");
  lines.push("- bullet two with `code`");
  lines.push("1. ordered one");
  lines.push("2. ordered two");
  lines.push("");
  lines.push("---");
  lines.push("");
  lines.push("## Section 2 — large table (824 rows)");
  lines.push("");
  lines.push("| # | Feature | Evidence | Status | Notes |");
  lines.push("|---:|:---|:---:|---:|:---|");
  const statuses = ["HAVE", "PARTIAL", "MISSING", "CUT"];
  for (let i = 1; i <= targetRows; i += 1) {
    const status = statuses[i % statuses.length] ?? "CUT";
    lines.push(
      `| ${i} | Feature row ${i} with \`a|b\` pipe-in-code and **bold** | packages/demo/pkg${i % 37}/src/index.ts:${i} | ${status} | Note ${i}: detail with \`code\` and text |`,
    );
  }
  lines.push("");
  lines.push("Closing paragraph after the table.");
  return lines.join("\n");
}
