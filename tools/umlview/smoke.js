// Execute the generated viewer's script against an interactive stub DOM + SVG.
// Catches runtime errors and verifies layout, drilldown, proposals, filters,
// Main Sequence plot, Issues drawer, and pan-vs-click threshold.
// Usage: node tools/umlview/smoke.js path/to/viewer.html

const fs = require('fs');
const vm = require('vm');

const targetPath = process.argv[2];
if (!targetPath) {
  console.error('smoke: usage: node tools/umlview/smoke.js path/to/viewer.html');
  process.exit(2);
}

const html = fs.readFileSync(targetPath, 'utf8');
const match = html.match(/<script>([\s\S]*?)<\/script>/);
if (!match) {
  console.error('smoke: no script block');
  process.exit(2);
}

function makeClassList(el) {
  const set = new Set();
  return {
    add(...names) { names.forEach(n => n && set.add(n)); },
    remove(...names) { names.forEach(n => set.delete(n)); },
    toggle(name, force) {
      if (force === undefined) {
        if (set.has(name)) { set.delete(name); return false; }
        set.add(name); return true;
      }
      if (force) set.add(name); else set.delete(name);
      return Boolean(force);
    },
    contains(name) { return set.has(name); },
    _set: set,
  };
}

function parseAttrs(raw) {
  const attrs = {};
  const dataset = {};
  const re = /([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*"([^"]*)"/g;
  let m;
  while ((m = re.exec(raw)) !== null) {
    attrs[m[1]] = m[2];
    if (m[1].startsWith('data-')) {
      const camel = m[1].slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      dataset[camel] = m[2];
    }
  }
  return { attrs, dataset };
}

function makeElement(tag = 'div') {
  const listeners = new Map();
  let _innerHTML = '';
  const el = {
    tagName: tag.toUpperCase(),
    id: '',
    dataset: {},
    attributes: {},
    style: {},
    children: [],
    parentElement: null,
    value: '',
    checked: false,
    textContent: '',
    clientWidth: 1200,
    clientHeight: 800,
    onclick: null,
    onchange: null,
    oninput: null,
    classList: null,
    get className() { return [...el.classList._set].join(' '); },
    set className(v) {
      el.classList._set.clear();
      String(v || '').split(/\s+/).filter(Boolean).forEach(c => el.classList.add(c));
    },
    getBoundingClientRect() { return { left: 0, top: 0, width: 1200, height: 800 }; },
    setAttribute(k, v) {
      el.attributes[k] = String(v);
      if (k === 'id') { el.id = String(v); byId.set(el.id, el); }
      if (k === 'class') String(v).split(/\s+/).forEach(c => el.classList.add(c));
      if (k.startsWith('data-')) {
        const camel = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
        el.dataset[camel] = String(v);
      }
    },
    getAttribute(k) { return el.attributes[k]; },
    appendChild(child) {
      if (child && typeof child === 'object') {
        child.parentElement = el;
        el.children.push(child);
      }
      return child;
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const arr = listeners.get(type) || [];
      listeners.set(type, arr.filter(f => f !== fn));
    },
    dispatchEvent(evt) {
      const event = {
        type: evt.type || 'click',
        clientX: 0, clientY: 0, deltaY: 0,
        preventDefault() {},
        target: evt.target || el,
        ...evt,
      };
      if (event.type === 'click' && typeof el.onclick === 'function') el.onclick(event);
      if (event.type === 'change' && typeof el.onchange === 'function') el.onchange(event);
      for (const fn of (listeners.get(event.type) || [])) fn(event);
    },
    closest(selector) {
      const cls = selector.startsWith('.') ? selector.slice(1) : null;
      let cur = el;
      while (cur) {
        if (cls && cur.classList && cur.classList.contains(cls)) return cur;
        cur = cur.parentElement;
      }
      return null;
    },
    querySelector(selector) { return el.querySelectorAll(selector)[0] || makeElement('stub'); },
    querySelectorAll(selector) {
      const out = [];
      function matches(node) {
        if (selector.startsWith('#')) return node.id === selector.slice(1);
        if (selector.startsWith('.')) return node.classList.contains(selector.slice(1));
        if (selector.startsWith('[') && selector.endsWith(']')) {
          const attr = selector.slice(1, -1);
          return attr in node.attributes || (attr.startsWith('data-') && attr.slice(5) in node.dataset);
        }
        return node.tagName.toLowerCase() === selector.toLowerCase();
      }
      function walk(node) {
        for (const ch of node.children) {
          if (matches(ch)) out.push(ch);
          walk(ch);
        }
      }
      walk(el);
      return out;
    },
    get innerHTML() { return _innerHTML; },
    set innerHTML(markup) {
      _innerHTML = String(markup);
      el.children = [];
      const tagRe = /<(g|path|rect|ellipse|circle|span|button|option|select|div|aside|svg|h2|strong)\b([^>]*)>/gi;
      let m;
      while ((m = tagRe.exec(_innerHTML)) !== null) {
        const tagName = m[1].toLowerCase();
        const { attrs, dataset } = parseAttrs(m[2]);
        const child = makeElement(tagName);
        child.parentElement = el;
        child.attributes = attrs;
        child.dataset = dataset;
        if (attrs.id) { child.id = attrs.id; byId.set(attrs.id, child); }
        if (attrs.value !== undefined) child.value = attrs.value;
        if (attrs.class) attrs.class.split(/\s+/).forEach(c => child.classList.add(c));
        el.children.push(child);
      }
    },
  };
  el.classList = makeClassList(el);
  return el;
}

const byId = new Map();
const rootBody = makeElement('body');
for (const id of [
  'title', 'search', 'edges-toggle', 'foreign-toggle', 'violations-only',
  'color-mode', 'issues-toggle', 'main-seq-toggle', 'color-legend',
  'diagrams', 'dock', 'card', 'issues-drawer', 'main-seq-drawer',
]) {
  const node = makeElement(id === 'color-mode' ? 'select' : 'div');
  node.id = id;
  byId.set(id, node);
  rootBody.appendChild(node);
}

const windowListeners = new Map();
const document = {
  body: rootBody,
  getElementById(id) {
    if (!byId.has(id)) {
      const node = makeElement('div');
      node.id = id;
      byId.set(id, node);
    }
    return byId.get(id);
  },
  createElement(tag) { return makeElement(tag); },
  createElementNS(_ns, tag) { return makeElement(tag); },
  querySelector(sel) { return rootBody.querySelector(sel); },
  querySelectorAll(sel) { return rootBody.querySelectorAll(sel); },
};
const windowObj = {
  addEventListener(type, fn) {
    if (!windowListeners.has(type)) windowListeners.set(type, []);
    windowListeners.get(type).push(fn);
  },
  removeEventListener(type, fn) {
    const arr = windowListeners.get(type) || [];
    windowListeners.set(type, arr.filter(f => f !== fn));
  },
  dispatchEvent(evt) {
    for (const fn of (windowListeners.get(evt.type) || [])) fn(evt);
  },
};

function assert(cond, msg) {
  if (!cond) throw new Error('smoke assertion failed: ' + msg);
}

const context = {
  document,
  window: windowObj,
  console,
  Math,
  JSON,
  Map,
  Set,
  Number,
  String,
  Array,
  Object,
  Boolean,
  setTimeout,
  clearTimeout,
};

try {
  vm.runInNewContext(match[1], context, { timeout: 5000, filename: 'viewer-script.js' });

  const diagrams = byId.get('diagrams');
  const sections = diagrams.querySelectorAll('.diagram');
  assert(sections.length >= 1, 'expected at least 1 diagram section');

  const section = sections[0];
  const svg = section.querySelector('.canvas');
  const viewport = svg.querySelector('.viewport');
  const crumbs = section.querySelector('.crumbs');

  const initialBoxes = viewport.querySelectorAll('.box');
  assert(initialBoxes.length >= 1, 'expected at least 1 rendered box');
  assert(svg.getAttribute('viewBox') && !svg.getAttribute('viewBox').includes('NaN'), 'valid viewBox');

  // Hover highlight
  const firstBox = initialBoxes[0];
  firstBox.dispatchEvent({ type: 'mouseenter' });
  firstBox.dispatchEvent({ type: 'mouseleave' });

  // Zoom controls & wheel zoom
  const vbBeforeZoom = svg.getAttribute('viewBox');
  section.querySelector('.btn-zoom-in').dispatchEvent({ type: 'click' });
  assert(svg.getAttribute('viewBox') !== vbBeforeZoom, 'zoom-in should update viewBox');
  svg.dispatchEvent({ type: 'wheel', deltaY: 120, clientX: 600, clientY: 400 });
  assert(!svg.getAttribute('viewBox').includes('NaN'), 'wheel zoom viewBox must be numeric');
  section.querySelector('.btn-fit').dispatchEvent({ type: 'click' });

  // Pan (>4px) must suppress click drilldown
  const nonLeaf = initialBoxes.find(b => b.dataset.leaf !== 'true');
  if (nonLeaf) {
    const crumbsBeforePan = crumbs.querySelectorAll('.crumb').length;
    svg.dispatchEvent({ type: 'pointerdown', clientX: 100, clientY: 100 });
    windowObj.dispatchEvent({ type: 'pointermove', clientX: 135, clientY: 100 });
    windowObj.dispatchEvent({ type: 'pointerup', clientX: 135, clientY: 100 });
    svg.dispatchEvent({ type: 'click', target: nonLeaf });
    assert(crumbs.querySelectorAll('.crumb').length === crumbsBeforePan, 'pan > 4px must not drill down');

    // Clean click (<4px) drills down, then root crumb resets
    svg.dispatchEvent({ type: 'pointerdown', clientX: 100, clientY: 100 });
    windowObj.dispatchEvent({ type: 'pointerup', clientX: 101, clientY: 100 });
    svg.dispatchEvent({ type: 'click', target: nonLeaf });
    assert(crumbs.querySelectorAll('.crumb').length > crumbsBeforePan, 'click must drill into non-leaf box');
    const rootCrumb = crumbs.querySelectorAll('.crumb')[0];
    crumbs.dispatchEvent({ type: 'click', target: rootCrumb });
    assert(crumbs.querySelectorAll('.crumb').length === 1, 'root crumb should reset depth');
  }

  // Leaf box click opens card
  const leafBox = viewport.querySelectorAll('.box').find(b => b.dataset.leaf === 'true');
  if (leafBox) {
    svg.dispatchEvent({ type: 'click', target: leafBox });
    assert(byId.get('card').classList.contains('open'), 'leaf click should open inspector card');
  }

  // Proposal switch & drilldown into proposal layer
  const ctxSelect = section.querySelector('.context');
  const propOptions = ctxSelect.querySelectorAll('option');
  if (propOptions.length > 1) {
    ctxSelect.value = propOptions[1].value;
    ctxSelect.dispatchEvent({ type: 'change' });
    const layerBoxes = viewport.querySelectorAll('.box');
    assert(layerBoxes.length >= 1, 'proposal should render layer boxes');
    const layerBox = layerBoxes.find(b => b.dataset.leaf !== 'true');
    if (layerBox) {
      svg.dispatchEvent({ type: 'click', target: layerBox });
      const innerBoxes = viewport.querySelectorAll('.box');
      assert(innerBoxes.length >= 1, 'drilling into proposal layer must render child boxes');
    }
    ctxSelect.value = '';
    ctxSelect.dispatchEvent({ type: 'change' });
  }

  // Color mode, edge toggle, foreign toggle, violations-only filter
  const edgesToggle = byId.get('edges-toggle');
  edgesToggle.checked = true;
  edgesToggle.dispatchEvent({ type: 'change' });
  assert(svg.classList.contains('show-edges'), 'edges-toggle should toggle show-edges');

  const foreignToggle = byId.get('foreign-toggle');
  foreignToggle.checked = true;
  foreignToggle.dispatchEvent({ type: 'change' });

  const colorMode = byId.get('color-mode');
  for (const mode of ['distance', 'instability', 'health']) {
    colorMode.value = mode;
    colorMode.dispatchEvent({ type: 'change' });
  }

  const violationsOnly = byId.get('violations-only');
  violationsOnly.checked = true;
  violationsOnly.dispatchEvent({ type: 'change' });
  violationsOnly.checked = false;
  violationsOnly.dispatchEvent({ type: 'change' });

  // Issues drawer & Main Sequence scatter plot toggles
  byId.get('issues-toggle').dispatchEvent({ type: 'click' });
  assert(byId.get('issues-drawer').classList.contains('open'), 'issues drawer should open');
  const firstIssue = byId.get('issues-drawer').querySelectorAll('.issue-item')[0];
  if (firstIssue) firstIssue.dispatchEvent({ type: 'click' });

  byId.get('main-seq-toggle').dispatchEvent({ type: 'click' });
  assert(byId.get('main-seq-drawer').classList.contains('open'), 'main sequence drawer should open');
  assert(byId.get('main-seq-drawer').innerHTML.includes('Zone of Pain'), 'main sequence plot missing zones');

  console.log(
    `smoke: ok (diagrams=${sections.length}, rootBoxes=${initialBoxes.length}, proposals=${Math.max(0, propOptions.length - 1)})`
  );
} catch (error) {
  console.error('smoke: ' + error.message);
  console.error(String(error.stack).split('\n').slice(1, 5).join('\n'));
  process.exit(1);
}
