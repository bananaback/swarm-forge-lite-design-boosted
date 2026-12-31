/** Lazy token-flow + cursor-trail light overlay for the live Stream pane. */

export interface StreamFxHandle {
  pulse(): void;
  destroy(): void;
}

type Rect = { x: number; y: number; w: number; h: number };
const FIRE = ["#ffb347", "#ff7a18", "#ffd166", "#fff3c4"];
const COOL = ["#a78bfa", "#818cf8", "#38bdf8", "#e0f2fe"];
const TRAIL_MS = 170;
const MAX_TOKENS = 90;

function glowSprite(c: string): HTMLCanvasElement {
  const cv = document.createElement("canvas");
  cv.width = cv.height = 32;
  const x = cv.getContext("2d")!;
  const gr = x.createRadialGradient(16, 16, 0, 16, 16, 16);
  gr.addColorStop(0, "rgba(255,255,255,.95)");
  gr.addColorStop(0.3, c);
  gr.addColorStop(0.65, c);
  gr.addColorStop(1, "rgba(0,0,0,0)");
  x.fillStyle = gr;
  x.fillRect(0, 0, 32, 32);
  return cv;
}
const SPR = { fire: glowSprite(FIRE[3]!), cool: glowSprite(COOL[3]!) };

function collectTokens(el: HTMLElement, pb: DOMRect, sb: DOMRect): Rect[] {
  const root = el.querySelector(".ev-md") || el;
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const nodes: Text[] = [];
  let n: Node | null;
  while ((n = walker.nextNode())) if ((n.textContent || "").trim()) nodes.push(n as Text);
  let out: Rect[] = [];
  let budget = 2600;
  for (let i = nodes.length - 1; i >= 0 && budget > 0; i -= 1) {
    const node = nodes[i]!;
    const txt = node.textContent || "";
    const start = Math.max(0, txt.length - budget);
    const slice = txt.slice(start);
    budget -= slice.length;
    const re = /\S+/g;
    let m: RegExpExecArray | null;
    const local: Rect[] = [];
    while ((m = re.exec(slice))) {
      const s = start + m.index;
      const range = document.createRange();
      range.setStart(node, s);
      range.setEnd(node, s + m[0].length);
      const b = range.getBoundingClientRect();
      if (b.width > 0 && b.height > 0 && b.right >= sb.left && b.left <= sb.right && b.bottom >= sb.top && b.top <= sb.bottom) {
        local.push({ x: b.left - pb.left, y: b.top - pb.top, w: b.width, h: b.height });
      }
    }
    out = local.concat(out);
  }
  return out.slice(-MAX_TOKENS);
}

export function attachStreamFx(pane: HTMLElement): StreamFxHandle {
  if (typeof window === "undefined" || window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) {
    return { pulse() {}, destroy() {} };
  }
  const cv = document.createElement("canvas");
  cv.style.cssText = "position:absolute;inset:0;width:100%;height:100%;pointer-events:none;z-index:5";
  pane.appendChild(cv);
  const g = cv.getContext("2d");
  if (!g) {
    cv.remove();
    return { pulse() {}, destroy() {} };
  }
  const scroll = pane.querySelector<HTMLElement>(".stream-scroll");
  let W = 0;
  let H = 0;
  let D = 0;
  let raf = 0;
  let last = performance.now();
  let pulse = 0;
  let dead = false;
  let dirty = true;
  let tokens: Rect[] = [];
  let target: HTMLElement | null = null;
  let lastScroll = 0;
  let trail: Array<{ x: number; y: number; t: number }> = [];

  const fit = (): void => {
    const w = pane.clientWidth;
    const h = pane.clientHeight;
    const d = Math.min(window.devicePixelRatio || 1, 2);
    if (w === W && h === H && d === D) return;
    W = w;
    H = h;
    D = d;
    cv.width = Math.max(1, (w * d) | 0);
    cv.height = Math.max(1, (h * d) | 0);
    g.setTransform(d, 0, 0, d, 0, 0);
  };

  const tick = (now: number): void => {
    if (dead) return;
    raf = requestAnimationFrame(tick);
    fit();
    const dt = Math.min(0.05, Math.max(0, (now - last) / 1000));
    last = now;
    pulse = Math.max(0, pulse - dt * 4.5);
    g.setTransform(D, 0, 0, D, 0, 0);
    g.clearRect(0, 0, W, H);
    if (!scroll) return;
    const pb = pane.getBoundingClientRect();
    const sb = scroll.getBoundingClientRect();
    if (sb.width <= 0 || sb.height <= 0) return;
    const drafts = pane.querySelectorAll<HTMLElement>(".ev.assistant_delta, .ev.reasoning_delta");
    if (!drafts.length) {
      tokens = [];
      trail = [];
      target = null;
      return;
    }
    const el = drafts[drafts.length - 1] as HTMLElement;
    if (el !== target) {
      target = el;
      tokens = [];
      trail = [];
      dirty = true;
    }
    if (dirty || Math.abs(scroll.scrollTop - lastScroll) > 1) {
      dirty = false;
      lastScroll = scroll.scrollTop;
      tokens = collectTokens(el, pb, sb);
    }
    if (!tokens.length) return;
    const cool = el.classList.contains("reasoning_delta");
    const pal = cool ? COOL : FIRE;
    const spr = cool ? SPR.cool : SPR.fire;
    const vx = sb.left - pb.left;
    const vy = sb.top - pb.top;
    g.save();
    g.beginPath();
    g.rect(vx, vy, sb.width, sb.height);
    g.clip();
    g.globalCompositeOperation = "lighter";
    // Flowing light across old streamed tokens, strongest near the newest token.
    const N = tokens.length;
    const flow = (now * 0.00055) % 1;
    const wave = flow * (N + 6) - 3;
    for (let i = 0; i < N; i += 1) {
      const t = tokens[i]!;
      const u = N > 1 ? i / (N - 1) : 1;
      const d = i - wave;
      const a = Math.min(0.9, (0.035 + 0.32 * u * u + 0.66 * Math.exp(-(d * d) / 14) * (0.45 + 0.55 * u)) * (0.7 + 0.3 * pulse));
      if (a < 0.015) continue;
      const gw = t.w + 12 + 8 * u;
      const gh = t.h * 1.55 + 6;
      g.globalAlpha = a;
      g.drawImage(spr, t.x + t.w / 2 - gw / 2, t.y + t.h / 2 - gh / 2, gw, gh);
    }
    g.globalAlpha = 1;
    const lastTok = tokens[N - 1]!;
    const cp = { x: lastTok.x + lastTok.w + 1, y: lastTok.y + lastTok.h / 2 };
    const tip = trail[trail.length - 1];
    if (!tip || Math.hypot(cp.x - tip.x, cp.y - tip.y) > 0.4) trail.push({ x: cp.x, y: cp.y, t: now });
    if (trail.length > 16) trail.shift();
    trail = trail.filter((p) => now - p.t <= TRAIL_MS);
    g.lineCap = "round";
    g.lineJoin = "round";
    for (let i = 1; i < trail.length; i += 1) {
      const a = trail[i - 1]!;
      const b = trail[i]!;
      const k = Math.max(0, 1 - (now - b.t) / TRAIL_MS);
      if (k <= 0) continue;
      g.globalAlpha = 0.16 * k;
      g.strokeStyle = pal[1]!;
      g.lineWidth = 8 * k + 2;
      g.beginPath();
      g.moveTo(a.x, a.y);
      g.lineTo(b.x, b.y);
      g.stroke();
      g.globalAlpha = 0.8 * k;
      g.strokeStyle = pal[3]!;
      g.lineWidth = 1.2 + 2.2 * k;
      g.beginPath();
      g.moveTo(a.x, a.y);
      g.lineTo(b.x, b.y);
      g.stroke();
    }
    const rad = 8 + 4 * pulse;
    g.globalAlpha = 0.95;
    g.drawImage(spr, cp.x - rad, cp.y - rad, rad * 2, rad * 2);
    g.globalAlpha = 1;
    g.restore();
    g.globalCompositeOperation = "source-over";
  };
  raf = requestAnimationFrame(tick);

  return {
    pulse(): void {
      pulse = 1;
      dirty = true;
    },
    destroy(): void {
      dead = true;
      cancelAnimationFrame(raf);
      cv.remove();
    },
  };
}
