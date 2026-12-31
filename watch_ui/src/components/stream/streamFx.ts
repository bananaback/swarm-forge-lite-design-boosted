/** Lazy glyph-only flowing-light effect for the live Stream pane. */

export interface StreamFxHandle {
  pulse(): void;
  destroy(): void;
}

const CSS = `
@keyframes sf-flow{0%{background-position:0 0,140% 0}100%{background-position:0 0,-40% 0}}
.ev.assistant_delta .ev-md,.ev.reasoning_delta .ev-md{
  background-image:radial-gradient(circle 130px at var(--fx-x,100%) var(--fx-y,100%),rgba(255,243,196,.95),rgba(255,209,102,.55) 38%,rgba(255,179,71,0) 100%),linear-gradient(100deg,#d4d4d8 0%,#d4d4d8 32%,#ffb347 43%,#fff3c4 50%,#ff7a18 57%,#d4d4d8 68%,#d4d4d8 100%);
  background-size:100% 100%,240% 100%;
  background-position:0 0,140% 0;
  background-clip:text;
  -webkit-background-clip:text;
  -webkit-text-fill-color:transparent;
  animation:sf-flow 2.6s linear infinite;
}
.ev.reasoning_delta .ev-md{
  background-image:radial-gradient(circle 130px at var(--fx-x,100%) var(--fx-y,100%),rgba(224,242,254,.95),rgba(167,139,250,.55) 38%,rgba(129,140,248,0) 100%),linear-gradient(100deg,#d4d4d8 0%,#d4d4d8 32%,#a78bfa 43%,#e0f2fe 50%,#818cf8 57%,#d4d4d8 68%,#d4d4d8 100%);
}
.ev.assistant_delta .ev-md code,.ev.assistant_delta .ev-md pre,.ev.assistant_delta .ev-md pre *,.ev.assistant_delta .ev-md a,.ev.assistant_delta .ev-md th,.ev.assistant_delta .ev-md del,.ev.assistant_delta .ev-md blockquote,.ev.assistant_delta .ev-md .mention,.ev.assistant_delta .ev-md .md-code,.ev.assistant_delta .ev-md .md-code *,
.ev.reasoning_delta .ev-md code,.ev.reasoning_delta .ev-md pre,.ev.reasoning_delta .ev-md pre *,.ev.reasoning_delta .ev-md a,.ev.reasoning_delta .ev-md th,.ev.reasoning_delta .ev-md del,.ev.reasoning_delta .ev-md blockquote,.ev.reasoning_delta .ev-md .mention,.ev.reasoning_delta .ev-md .md-code,.ev.reasoning_delta .ev-md .md-code *{
  -webkit-text-fill-color:currentColor;
}
.ev.assistant_delta .ev-md code,.ev.assistant_delta .ev-md pre,.ev.assistant_delta .ev-md th,.ev.assistant_delta .ev-md .mention,.ev.reasoning_delta .ev-md code,.ev.reasoning_delta .ev-md pre,.ev.reasoning_delta .ev-md th,.ev.reasoning_delta .ev-md .mention{color:#d4d4d8}
.ev.assistant_delta .ev-md a,.ev.reasoning_delta .ev-md a{color:#60a5fa}
.ev.assistant_delta .ev-md ::selection,.ev.reasoning_delta .ev-md ::selection{-webkit-text-fill-color:#ededf0}
@media (prefers-reduced-motion:reduce){
  .ev.assistant_delta .ev-md,.ev.reasoning_delta .ev-md{
    background:none;background-clip:border-box;-webkit-background-clip:border-box;
    -webkit-text-fill-color:inherit;color:inherit;animation:none;
  }
  .ev.assistant_delta .ev-md code,.ev.reasoning_delta .ev-md code{color:inherit}
}
@supports not ((-webkit-background-clip:text) or (background-clip:text)){
  .ev.assistant_delta .ev-md,.ev.reasoning_delta .ev-md{background:none;-webkit-text-fill-color:inherit;animation:none}
}`;

function installStyle(): void {
  if (document.head.querySelector("style[data-stream-fx]")) return;
  const st = document.createElement("style");
  st.dataset.streamFx = "";
  st.textContent = CSS;
  document.head.appendChild(st);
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

function placeCursor(md: HTMLElement): void {
  const node = lastTextNode(md);
  if (!node) return;
  const text = node.textContent || "";
  let end = text.length;
  while (end > 0 && /\s/.test(text[end - 1]!)) end -= 1;
  if (end <= 0) return;
  const range = document.createRange();
  range.setStart(node, end - 1);
  range.setEnd(node, end);
  const r = range.getBoundingClientRect();
  const box = md.getBoundingClientRect();
  if (!box.width || !box.height) return;
  const x = Math.max(0, Math.min(100, ((r.right - box.left) / box.width) * 100));
  const y = Math.max(0, Math.min(100, ((r.top + r.height / 2 - box.top) / box.height) * 100));
  md.style.setProperty("--fx-x", `${x.toFixed(1)}%`);
  md.style.setProperty("--fx-y", `${y.toFixed(1)}%`);
}

export function attachStreamFx(pane: HTMLElement): StreamFxHandle {
  if (typeof window === "undefined" || window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) {
    return { pulse() {}, destroy() {} };
  }
  installStyle();
  const pulse = (): void => {
    const drafts = pane.querySelectorAll<HTMLElement>(".ev.assistant_delta, .ev.reasoning_delta");
    const el = drafts.length ? drafts[drafts.length - 1] : null;
    const md = el ? el.querySelector<HTMLElement>(".ev-md") : null;
    if (md) placeCursor(md);
  };
  pulse();
  return { pulse, destroy() {} };
}
