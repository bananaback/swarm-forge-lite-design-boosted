/** Lazy token-streaming ember/light overlay for the live Stream pane. */

export interface StreamFxHandle {
  pulse(): void;
  destroy(): void;
}

interface Ember {
  x: number;
  y: number;
  vx: number;
  vy: number;
  life: number;
  max: number;
  size: number;
  c: number;
  seed: number;
}

type RGB = [number, number, number];
const FIRE: RGB[] = [[255, 179, 71], [255, 122, 24], [255, 209, 102], [255, 243, 196]];
const COOL: RGB[] = [[167, 139, 250], [129, 140, 248], [56, 189, 248], [224, 242, 254]];
const MAX = 64;

function sprites(colors: RGB[]): HTMLCanvasElement[] {
  return colors.map(([r, g, b]) => {
    const c = document.createElement("canvas");
    c.width = c.height = 32;
    const x = c.getContext("2d")!;
    const grad = x.createRadialGradient(16, 16, 0, 16, 16, 16);
    grad.addColorStop(0, "rgba(255,255,255,.95)");
    grad.addColorStop(0.22, `rgba(${r},${g},${b},.95)`);
    grad.addColorStop(0.55, `rgba(${r},${g},${b},.38)`);
    grad.addColorStop(1, `rgba(${r},${g},${b},0)`);
    x.fillStyle = grad;
    x.fillRect(0, 0, 32, 32);
    return c;
  });
}
const SPR = { fire: sprites(FIRE), cool: sprites(COOL) };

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
  let burst = 0;
  let acc = 0;
  let dead = false;
  const es: Ember[] = [];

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

  const spawn = (x: number, y: number, n: number): void => {
    while (n-- > 0 && es.length < MAX) {
      const life = 0.55 + Math.random() * 0.8;
      es.push({
        x: x + (Math.random() - 0.5) * 24,
        y,
        vx: (Math.random() - 0.5) * 26,
        vy: -(16 + Math.random() * 46),
        life,
        max: life,
        size: 0.9 + Math.random() * 1.9,
        c: Math.floor(Math.random() * 4),
        seed: Math.random() * 6.28,
      });
    }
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
    const cx0 = sb.left - pb.left;
    const cy0 = sb.top - pb.top;
    if (sb.width <= 0 || sb.height <= 0) return;
    const drafts = pane.querySelectorAll<HTMLElement>(".ev.assistant_delta, .ev.reasoning_delta");
    const target = drafts.length ? drafts[drafts.length - 1] : null;
    if (!target) return;
    const rb = target.getBoundingClientRect();
    const x = rb.left - pb.left;
    const y = rb.top - pb.top;
    const cw = rb.width;
    const ch = rb.height;
    const cool = target.classList.contains("reasoning_delta");
    const pal = cool ? COOL : FIRE;
    const spr = cool ? SPR.cool : SPR.fire;
    g.save();
    g.beginPath();
    g.rect(cx0, cy0, sb.width, sb.height);
    g.clip();
    g.globalCompositeOperation = "lighter";
    if (cw > 0 && ch > 0) {
      const bottom = Math.min(cy0 + sb.height - 3, y + ch - 2);
      const left = Math.max(cx0 + 4, x + cw * 0.25);
      const right = Math.min(cx0 + sb.width - 4, x + cw - 4);
      acc += dt;
      while (acc > 0.095) {
        acc -= 0.095;
        if (right > left) spawn(left + Math.random() * (right - left), bottom, 1);
      }
      if (burst > 0) {
        if (right > left) spawn(left + Math.random() * (right - left), bottom, burst);
        burst = 0;
      }
      g.beginPath();
      g.roundRect(x, y, cw, ch, 7);
      g.save();
      g.clip();
      const heat = g.createLinearGradient(0, y + ch * 0.35, 0, y + ch);
      heat.addColorStop(0, "rgba(0,0,0,0)");
      heat.addColorStop(1, `rgba(${pal[1]![0]},${pal[1]![1]},${pal[1]![2]},${0.1 + 0.12 * pulse})`);
      g.fillStyle = heat;
      g.fillRect(x, y, cw, ch);
      const sx = x - cw + (((now * 0.00032) % 1) * cw * 2);
      const sweep = g.createLinearGradient(sx - 54, 0, sx + 54, 0);
      sweep.addColorStop(0, "rgba(255,255,255,0)");
      sweep.addColorStop(0.5, `rgba(${pal[3]![0]},${pal[3]![1]},${pal[3]![2]},0.09)`);
      sweep.addColorStop(1, "rgba(255,255,255,0)");
      g.fillStyle = sweep;
      g.fillRect(x, y, cw, ch);
      g.restore();
      g.beginPath();
      g.roundRect(x, y, cw, ch, 7);
      const rim = 0.45 + 0.4 * pulse;
      g.strokeStyle = `rgba(${pal[0]![0]},${pal[0]![1]},${pal[0]![2]},${0.08 + 0.1 * pulse})`;
      g.lineWidth = 10;
      g.stroke();
      g.strokeStyle = `rgba(${pal[1]![0]},${pal[1]![1]},${pal[1]![2]},${0.14 + 0.18 * pulse})`;
      g.lineWidth = 4;
      g.stroke();
      g.strokeStyle = `rgba(${pal[3]![0]},${pal[3]![1]},${pal[3]![2]},${rim})`;
      g.lineWidth = 1.25;
      g.stroke();
      for (let i = es.length - 1; i >= 0; i -= 1) {
        const e = es[i]!;
        e.life -= dt;
        if (e.life <= 0) {
          es.splice(i, 1);
          continue;
        }
        e.vy -= 16 * dt;
        e.vx *= 1 - 0.7 * dt;
        e.x += e.vx * dt;
        e.y += e.vy * dt;
        const k = e.life / e.max;
        g.globalAlpha = Math.max(0, Math.sin(k * Math.PI) * (0.72 + 0.28 * Math.sin(now * 0.018 + e.seed)));
        const s = e.size * (4.5 + (1 - k) * 3.5);
        g.drawImage(spr[e.c]!, e.x - s / 2, e.y - s / 2, s, s);
      }
      g.globalAlpha = 1;
    }
    g.restore();
    g.globalCompositeOperation = "source-over";
  };
  raf = requestAnimationFrame(tick);

  return {
    pulse(): void {
      pulse = 1;
      burst = Math.min(6, burst + 2);
    },
    destroy(): void {
      dead = true;
      cancelAnimationFrame(raf);
      cv.remove();
    },
  };
}
