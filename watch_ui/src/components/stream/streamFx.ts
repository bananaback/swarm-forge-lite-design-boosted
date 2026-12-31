/** Lazy token-streaming light/fire overlay for the live Stream pane. */

export interface StreamFxHandle {
  pulse(): void;
  destroy(): void;
}

type RGB = [number, number, number];
type Pal = readonly [RGB, RGB, RGB, RGB];
const FIRE: Pal = [[255, 179, 71], [255, 122, 24], [255, 209, 102], [255, 243, 196]];
const COOL: Pal = [[167, 139, 250], [129, 140, 248], [56, 189, 248], [224, 242, 254]];

function rgba(c: RGB, a: number): string {
  return `rgba(${c[0]},${c[1]},${c[2]},${a})`;
}

function lastTextNode(root: Node): Text | null {
  for (let n = root.lastChild; n; n = n.previousSibling) {
    if (n.nodeType === 3) {
      if ((n.textContent || "").trim()) return n as Text;
    } else {
      const found = lastTextNode(n);
      if (found) return found;
    }
  }
  return null;
}

function cursorPoint(el: HTMLElement, paneBox: DOMRect): { x: number; y: number } | null {
  const node = lastTextNode(el.querySelector(".ev-md") || el);
  if (!node) return null;
  const len = (node.textContent || "").length;
  if (!len) return null;
  const range = document.createRange();
  range.setStart(node, len - 1);
  range.setEnd(node, len);
  const r = range.getBoundingClientRect();
  if (!r.width && !r.height) return null;
  return { x: r.right - paneBox.left, y: r.top + r.height / 2 - paneBox.top };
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
  let trail: Array<{ x: number; y: number; t: number }> = [];
  let trailTarget: HTMLElement | null = null;

  const fit = (): void => {
    const w = pane.clientWidth;
    const h = pane.clientHeight;
    const d = Math.min(window.devicePixelRatio || 1, 2);
    if (w === W && h === H && d === D) return;
    W = w;
    H = h;
    D = d;
    cv.width = Math.max(1, Math.round(w * d));
    cv.height = Math.max(1, Math.round(h * d));
    g.setTransform(d, 0, 0, d, 0, 0);
  };

  const tick = (now: number): void => {
    if (dead) return;
    raf = requestAnimationFrame(tick);
    fit();
    const dt = Math.min(0.05, Math.max(0, (now - last) / 1000));
    last = now;
    pulse = Math.max(0, pulse - dt * 3.2);
    g.setTransform(D, 0, 0, D, 0, 0);
    g.clearRect(0, 0, W, H);
    if (!scroll) return;
    const pb = pane.getBoundingClientRect();
    const sb = scroll.getBoundingClientRect();
    const vx = sb.left - pb.left;
    const vy = sb.top - pb.top;
    if (sb.width <= 0 || sb.height <= 0) return;
    const drafts = pane.querySelectorAll<HTMLElement>(".ev.assistant_delta, .ev.reasoning_delta");
    if (!drafts.length) return;
    g.save();
    g.beginPath();
    g.rect(vx, vy, sb.width, sb.height);
    g.clip();
    g.globalCompositeOperation = "lighter";
    for (const el of drafts) {
      const rb = el.getBoundingClientRect();
      const x = rb.left - pb.left;
      const y = rb.top - pb.top;
      const cw = rb.width;
      const ch = rb.height;
      if (cw <= 0 || ch <= 0) continue;
      if (x + cw < vx || x > vx + sb.width || y + ch < vy || y > vy + sb.height) continue;
      const pal: Pal = el.classList.contains("reasoning_delta") ? COOL : FIRE;
      // General whole-card shimmer: two diagonal light bands sweeping the text.
      g.save();
      g.beginPath();
      g.roundRect(x, y, cw, ch, 7);
      g.clip();
      const span = cw + 240;
      for (let k = 0; k < 2; k += 1) {
        const bx = x - 120 + (((now * 0.00032 + k * 0.5) % 1) * span);
        const band = g.createLinearGradient(bx - 90 - ch * 0.25, y, bx + 90 + ch * 0.25, y + ch);
        band.addColorStop(0, rgba(pal[1], 0));
        band.addColorStop(0.42, rgba(pal[0], 0.05 + 0.05 * pulse));
        band.addColorStop(0.5, rgba(pal[3], 0.09 + 0.09 * pulse));
        band.addColorStop(0.58, rgba(pal[2], 0.05 + 0.05 * pulse));
        band.addColorStop(1, rgba(pal[1], 0));
        g.fillStyle = band;
        g.fillRect(x, y, cw, ch);
      }
      // Soft fire wash over the whole card, pulsing with token arrivals.
      const wash = g.createLinearGradient(x, y, x + cw, y + ch);
      wash.addColorStop(0, rgba(pal[2], 0.04 + 0.04 * pulse));
      wash.addColorStop(0.5, rgba(pal[1], 0.03 + 0.03 * pulse));
      wash.addColorStop(1, rgba(pal[0], 0.04 + 0.04 * pulse));
      g.fillStyle = wash;
      g.fillRect(x, y, cw, ch);
      g.restore();
      // Whole-card glowing rim.
      g.save();
      g.beginPath();
      g.roundRect(x, y, cw, ch, 7);
      const rim = g.createLinearGradient(x, y, x + cw, y + ch);
      const glow = 0.45 + 0.35 * pulse;
      rim.addColorStop(0, rgba(pal[0], glow));
      rim.addColorStop(0.5, rgba(pal[3], glow));
      rim.addColorStop(1, rgba(pal[2], glow));
      g.strokeStyle = rgba(pal[1], 0.07 + 0.08 * pulse);
      g.lineWidth = 8;
      g.stroke();
      g.strokeStyle = rgba(pal[0], 0.12 + 0.14 * pulse);
      g.lineWidth = 3.5;
      g.stroke();
      g.strokeStyle = rim;
      g.lineWidth = 1.3;
      g.stroke();
      g.restore();
    }
    // Cursor-anchored light/fire trail from the last streamed token.
    const lastEl = drafts[drafts.length - 1] as HTMLElement;
    if (lastEl !== trailTarget) {
      trail = [];
      trailTarget = lastEl;
    }
    const cp = cursorPoint(lastEl, pb);
    if (cp && cp.x >= vx - 24 && cp.x <= vx + sb.width + 24 && cp.y >= vy - 24 && cp.y <= vy + sb.height + 24) {
      const tip = trail[trail.length - 1];
      if (!tip || Math.hypot(cp.x - tip.x, cp.y - tip.y) > 0.6) trail.push({ x: cp.x, y: cp.y, t: now });
      if (trail.length > 24) trail.shift();
      trail = trail.filter((p) => now - p.t <= 340);
      const pal: Pal = lastEl.classList.contains("reasoning_delta") ? COOL : FIRE;
      g.lineCap = "round";
      g.lineJoin = "round";
      for (let i = 1; i < trail.length; i += 1) {
        const a = trail[i - 1]!;
        const b = trail[i]!;
        const k = i / trail.length;
        g.strokeStyle = rgba(pal[1], 0.14 * k);
        g.lineWidth = 9 * k + 2;
        g.beginPath();
        g.moveTo(a.x, a.y);
        g.lineTo(b.x, b.y);
        g.stroke();
        g.strokeStyle = rgba(pal[3], 0.68 * k);
        g.lineWidth = 1.4 + 2.2 * k;
        g.beginPath();
        g.moveTo(a.x, a.y);
        g.lineTo(b.x, b.y);
        g.stroke();
      }
      const rad = 9 + 4 * pulse;
      const head = g.createRadialGradient(cp.x, cp.y, 0, cp.x, cp.y, rad);
      head.addColorStop(0, "rgba(255,255,255,.95)");
      head.addColorStop(0.25, rgba(pal[3], 0.85));
      head.addColorStop(0.55, rgba(pal[0], 0.45));
      head.addColorStop(1, rgba(pal[1], 0));
      g.fillStyle = head;
      g.beginPath();
      g.arc(cp.x, cp.y, rad, 0, Math.PI * 2);
      g.fill();
    }
    g.restore();
    g.globalCompositeOperation = "source-over";
  };
  raf = requestAnimationFrame(tick);

  return {
    pulse(): void {
      pulse = 1;
    },
    destroy(): void {
      dead = true;
      cancelAnimationFrame(raf);
      cv.remove();
    },
  };
}
