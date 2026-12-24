// Schematic view and helpers shared with board.js.

import {
  app, cssVar, currentOf, fmt, fmtVolts, h, hover, icon, menu, netLabel, netMenu, netOfPin, on,
  openTab, partOf, pick, pinsOfNet, powerOf, probe, report, select, setPart, setSheet, sheetData,
  sheetUrl, showInKiCad, voltColor, voltRange, voltageOf,
} from './core.js';

const MIN_SCALE = 0.2;
const MAX_SCALE = 60;
const DRAG_PX = 4;
const PIN_HIT_MM = 1.2;
const WIRE_HIT_MM = 1.2;
const CHIP_MIN_SCALE = 2.2;
const MIN_CURRENT = 1e-6;
const MIN_POWER = 1e-6;
const SETTLE_MS = 80;
const PAN_MS = 150;

// ---- shared helpers (also imported by board.js) -----------------------------------------------------------------------------------

export const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
export const reducedMotion = () => matchMedia('(prefers-reduced-motion: reduce)').matches;

export function distToSegment(px, py, x1, y1, x2, y2) {
  const dx = x2 - x1;
  const dy = y2 - y1;
  const len2 = dx * dx + dy * dy;
  if (len2 === 0) return Math.hypot(px - x1, py - y1);
  const t = clamp(((px - x1) * dx + (py - y1) * dy) / len2, 0, 1);
  return Math.hypot(px - (x1 + t * dx), py - (y1 + t * dy));
}

function parseRgb(text) {
  const parts = String(text).match(/[\d.]+/g);
  return parts && parts.length >= 3 ? [Number(parts[0]), Number(parts[1]), Number(parts[2])] : [128, 128, 128];
}

export function mixRgb(from, to, t) {
  const a = parseRgb(from);
  const b = parseRgb(to);
  const k = clamp(t, 0, 1);
  return `rgb(${Math.round(a[0] + (b[0] - a[0]) * k)}, ${Math.round(a[1] + (b[1] - a[1]) * k)}, ${Math.round(a[2] + (b[2] - a[2]) * k)})`;
}

export function displayVoltage(net) {
  if (!net) return undefined;
  const a = voltageOf(net);
  if (a === undefined) return undefined;
  if (app.mode === 'dV' && app.minus) {
    const b = voltageOf(app.minus);
    if (b === undefined) return undefined;
    if (a === null || b === null) return null;
    return a - b;
  }
  return a;
}

export function selectedNetOf(item) {
  if (!item) return '';
  if (item.kind === 'net') return item.net || '';
  if (item.kind === 'pin') return item.net || netOfPin(item.ref, item.num) || '';
  return '';
}

export function buildProblems() {
  const parts = new Map();
  const nets = new Map();
  const add = (map, key, level, text) => {
    if (!key) return;
    if (!map.has(key)) map.set(key, []);
    map.get(key).push({ level, text });
  };
  for (const s of app.op?.stress || []) add(parts, s.ref, s.level || 'warning', s.text);
  for (const p of app.op?.preflight || []) {
    if (p.level !== 'error' && p.level !== 'warning') continue;
    for (const ref of p.refs || []) add(parts, ref, p.level, p.text);
    for (const net of p.nets || []) add(nets, net, p.level, p.text);
  }
  return { parts, nets };
}

export function worstLevel(list) {
  if (!list?.length) return '';
  return list.some((p) => p.level === 'error') ? 'error' : 'warning';
}

export function partPowers() {
  const map = new Map();
  let max = 0;
  for (const part of app.state?.parts || []) {
    const p = powerOf(part.ref);
    if (p === undefined || p === null || Math.abs(p) < MIN_POWER) continue;
    map.set(part.ref, p);
    if (Math.abs(p) > max) max = Math.abs(p);
  }
  return { map, max: max || MIN_POWER };
}

export function parseTraces() {
  const nets = new Map();
  const pins = new Map();
  const parts = new Map();
  const push = (map, key, color) => {
    if (!map.has(key)) map.set(key, []);
    map.get(key).push(color);
  };
  for (const tr of app.traces) {
    const m = /^([VIP])\((.+)\)$/.exec(tr.expr.trim());
    if (!m) continue;
    const [, kind, inner] = m;
    if (kind === 'V') {
      const net = inner.split(',')[0].trim();
      push(nets, net, tr.color);
    } else if (kind === 'P') {
      push(parts, inner.trim(), tr.color);
    } else {
      const target = inner.trim();
      const dot = target.lastIndexOf('.');
      if (dot > 0) {
        push(pins, target, tr.color);
      } else {
        const part = partOf(target);
        if (part?.first) push(pins, `${part.ref}.${part.first}`, tr.color);
      }
    }
  }
  return { nets, pins, parts };
}

export function partMenu(ref, x, y) {
  const part = partOf(ref);
  menu(x, y, [
    { title: part ? `${ref} (${part.value})` : ref },
    { label: 'Show the model', icon: 'info', action: () => openTab('parts', { ref }) },
    { label: 'Measure the power', icon: 'probe', action: () => probe(`P(${ref})`).catch(report) },
    '-',
    { label: 'Open the part', action: () => setPart(ref, { model: { type: 'open' } }).catch(report) },
    { label: 'Short the part', action: () => setPart(ref, { model: { type: 'short' } }).catch(report) },
    { label: 'Back to automatic', action: () => setPart(ref, { model: null }).catch(report) },
    '-',
    { label: 'Select in KiCad', icon: 'link', disabled: app.link.status !== 'on', action: () => showInKiCad({ kind: 'part', ref }) },
  ]);
}

function tipLines(item, probs) {
  const lines = [];
  if (item.kind === 'net') {
    const v = displayVoltage(item.net);
    const count = pinsOfNet(item.net).length;
    lines.push(h('div', { class: 'tip-title' }, netLabel(item.net)));
    const found = app.mode === 'dV' && app.minus ? `ΔV: ${fmtVolts(v)}` : fmtVolts(v);
    lines.push(h('div', null, `${found} · ${count} ${count === 1 ? 'pin' : 'pins'}`));
    for (const p of probs.nets.get(item.net) || []) lines.push(h('div', { class: ['tip-prob', p.level] }, p.text));
  } else if (item.kind === 'pin') {
    const part = partOf(item.ref);
    const pin = part?.pins.find((p) => p.num === String(item.num));
    const net = item.net || pin?.net || '';
    const v = net ? displayVoltage(net) : undefined;
    const i = currentOf(`${item.ref}.${item.num}`);
    const name = pin?.name && pin.name !== '~' ? ` (${pin.name})` : '';
    lines.push(h('div', { class: 'tip-title' }, `${item.ref}.${item.num}${name}`));
    lines.push(h('div', { class: 'tip-sub' }, net ? `${netLabel(net)}: ${fmtVolts(v)}` : 'Not connected'));
    if (i !== undefined) lines.push(h('div', null, `Current: ${fmt(i, 'A')}`));
    for (const p of probs.parts.get(item.ref) || []) lines.push(h('div', { class: ['tip-prob', p.level] }, p.text));
    if (net) for (const p of probs.nets.get(net) || []) lines.push(h('div', { class: ['tip-prob', p.level] }, p.text));
  } else if (item.kind === 'part') {
    const part = partOf(item.ref);
    const pwr = powerOf(item.ref);
    lines.push(h('div', { class: 'tip-title' }, part ? `${part.ref} · ${part.value}` : item.ref));
    if (part?.title) lines.push(h('div', { class: 'tip-sub' }, part.title));
    if (pwr !== undefined) lines.push(h('div', null, `Power: ${fmt(pwr, 'W')}`));
    for (const p of probs.parts.get(item.ref) || []) lines.push(h('div', { class: ['tip-prob', p.level] }, p.text));
  }
  return lines;
}

export function createTooltip() {
  const el = h('div', { class: 'tip view-tip', role: 'tooltip', hidden: true });
  let item = null;
  let px = 0;
  let py = 0;
  const place = () => {
    if (el.hidden) return;
    const w = el.offsetWidth;
    const ht = el.offsetHeight;
    let left = px + 12;
    let top = py + 12;
    if (left + w > innerWidth - 6) left = Math.max(6, px - w - 12);
    if (top + ht > innerHeight - 6) top = Math.max(6, py - ht - 12);
    el.style.left = `${left}px`;
    el.style.top = `${top}px`;
  };
  const render = () => {
    if (!item) {
      el.hidden = true;
      return;
    }
    if (!el.isConnected) document.body.append(el);
    el.replaceChildren(...tipLines(item, buildProblems()));
    el.hidden = false;
    place();
  };
  return {
    show(next, x, y) {
      px = x;
      py = y;
      item = next;
      if (!item) {
        el.hidden = true;
        return;
      }
      render();
    },
    move(x, y) {
      px = x;
      py = y;
      place();
    },
    refresh() {
      if (item && !el.hidden) render();
    },
    hide() {
      item = null;
      el.hidden = true;
    },
  };
}

export function createVoltScale() {
  const lowEl = h('span', null, '');
  const highEl = h('span', null, '');
  const bar = h('div', { class: 'volt-scale-bar' });
  const loose = h('span', { class: 'volt-scale-loose', title: 'Nothing sets the voltage of these nets. Attach a source, or use a pull-up or pull-down resistor.' }, 'floating');
  const el = h('div', { class: 'volt-scale', 'aria-label': 'Voltage colour scale' }, lowEl, bar, highEl, loose);
  const update = () => {
    const show = app.mode === 'V' || app.mode === 'dV';
    el.hidden = !show;
    if (!show) return;
    const [rawLow, rawHigh] = voltRange();
    const ref = app.mode === 'dV' && app.minus ? voltageOf(app.minus) : 0;
    const offset = typeof ref === 'number' ? ref : 0;
    const low = rawLow - offset;
    const high = rawHigh - offset;
    lowEl.textContent = fmtVolts(low, 3);
    highEl.textContent = fmtVolts(high, 3);
    const stops = [];
    const count = 8;
    for (let i = 0; i <= count; i++) {
      const v = low + ((high - low) * i) / count;
      stops.push(`${voltColor(v)} ${Math.round((i / count) * 100)}%`);
    }
    bar.style.background = `linear-gradient(to right, ${stops.join(', ')})`;
    loose.hidden = !Object.values(app.op?.voltages || {}).includes(null);
  };
  update();
  return { el, update };
}

// ---- schematic module state -------------------------------------------------------------------------------------------------------

let activeRoot = null;
let activeData = null;
let activeIndex = null;
let viewBox = [0, 0, 297, 210];
let cam = { scale: 1, tx: 0, ty: 0 };
const cameras = new Map();

function normBox(box) {
  return [Math.min(box[0], box[2]), Math.min(box[1], box[3]), Math.max(box[0], box[2]), Math.max(box[1], box[3])];
}

function mmToLocal(x, y) {
  return [(x - viewBox[0]) * cam.scale + cam.tx, (y - viewBox[1]) * cam.scale + cam.ty];
}

function localToMm(sx, sy) {
  return [(sx - cam.tx) / cam.scale + viewBox[0], (sy - cam.ty) / cam.scale + viewBox[1]];
}

function wireMapOf(data) {
  const map = new Map();
  for (const w of data.wires || []) {
    const net = w[4];
    if (!net) continue;
    if (!map.has(net)) map.set(net, []);
    map.get(net).push(w);
  }
  return map;
}

function longestWireMid(segs) {
  let best = null;
  let bestLen = -1;
  for (const [x1, y1, x2, y2] of segs) {
    const len = Math.hypot(x2 - x1, y2 - y1);
    if (len > bestLen) {
      bestLen = len;
      best = [(x1 + x2) / 2, (y1 + y2) / 2];
    }
  }
  return best;
}

function itemMmPoint(data, item) {
  if (!data || !item) return null;
  if (item.kind === 'pin') {
    const pin = data.pins.find((p) => p.ref === item.ref && p.num === String(item.num) && !p.hidden) || data.pins.find((p) => p.ref === item.ref && p.num === String(item.num));
    return pin ? [pin.x, pin.y] : null;
  }
  if (item.kind === 'net' && item.net) {
    const segs = data.wires.filter((w) => w[4] === item.net);
    const mid = longestWireMid(segs);
    if (mid) return mid;
    const pin = data.pins.find((p) => p.net === item.net && !p.hidden) || data.pins.find((p) => p.net === item.net);
    if (pin) return [pin.x, pin.y];
    const lbl = data.labels.find((l) => l.net === item.net);
    return lbl ? [lbl.x, lbl.y] : null;
  }
  if (item.kind === 'part' && item.ref) {
    const sym = data.symbols.find((s) => s.ref === item.ref && s.unit === 1) || data.symbols.find((s) => s.ref === item.ref);
    if (!sym) return null;
    const [x1, y1, x2, y2] = normBox(sym.box);
    return [(x1 + x2) / 2, (y1 + y2) / 2];
  }
  return null;
}

/** Window pixel coordinates of a net (longest wire midpoint), pin centre, or symbol box centre. */
export function screenOf(item) {
  if (!activeRoot || !activeData || !item) return null;
  const pt = itemMmPoint(activeData, item);
  if (!pt) return null;
  const rect = activeRoot.getBoundingClientRect();
  const [lx, ly] = mmToLocal(pt[0], pt[1]);
  return { x: rect.left + lx, y: rect.top + ly };
}

function sheetHasItem(data, item) {
  return Boolean(itemMmPoint(data, item));
}

function benchChipInfo(entry) {
  if (entry.type === 'psu' || entry.type === 'battery') return { icon: entry.type === 'battery' ? 'battery' : 'supply', text: `${entry.id} ${fmt(entry.volts, 'V', 3)}` };
  if (entry.type === 'generator') return { icon: 'generator', text: `${entry.id} ${fmt(entry.frequency, 'Hz', 3)}` };
  if (entry.type === 'r') return { icon: 'load', text: `${entry.id} ${fmt(entry.ohms, 'ohm', 3)}` };
  if (entry.type === 'cc') return { icon: 'load', text: `${entry.id} ${fmt(entry.amps, 'A', 3)}` };
  if (entry.type === 'step') return { icon: 'load', text: `${entry.id} ${fmt(entry.high, 'A', 3)}` };
  return { icon: 'meter', text: entry.id };
}

function usedBounds(data) {
  let x1 = Infinity;
  let y1 = Infinity;
  let x2 = -Infinity;
  let y2 = -Infinity;
  const expand = (x, y) => {
    if (x < x1) x1 = x;
    if (y < y1) y1 = y;
    if (x > x2) x2 = x;
    if (y > y2) y2 = y;
  };
  for (const s of data.symbols || []) {
    const [a, b, c, d] = normBox(s.box);
    expand(a, b);
    expand(c, d);
  }
  for (const w of data.wires || []) {
    expand(w[0], w[1]);
    expand(w[2], w[3]);
  }
  for (const l of data.labels || []) expand(l.x, l.y);
  if (!Number.isFinite(x1)) return [viewBox[0], viewBox[1], viewBox[0] + viewBox[2], viewBox[1] + viewBox[3]];
  const pad = 8;
  return [x1 - pad, y1 - pad, x2 + pad, y2 + pad];
}

function rectsOverlap(a, b, margin = 0) {
  return !(a.x2 + margin <= b.x1 || a.x1 - margin >= b.x2 || a.y2 + margin <= b.y1 || a.y1 - margin >= b.y2);
}

function arrowSvg(dx, dy) {
  const angle = Math.round((Math.atan2(dy, dx) * 180) / Math.PI);
  return h('svg:svg', { class: 'chip-arrow', viewBox: '0 0 10 10', 'aria-hidden': 'true' },
    h('svg:g', { transform: `rotate(${angle} 5 5)` }, h('svg:path', { d: 'M1.5 5h7M6 2.5L8.5 5 6 7.5' })));
}

export async function init(root) {
  activeRoot = root;
  const img = h('img', { class: 'sheet-img', alt: 'Schematic sheet', draggable: 'false' });
  const gTint = h('svg:g', { class: 'sheet-tint' });
  const gSelUnder = h('svg:g', { class: 'sheet-sel-under' });
  const gWires = h('svg:g', { class: 'sheet-wires' });
  const gRings = h('svg:g', { class: 'sheet-rings' });
  const gBoxes = h('svg:g', { class: 'sheet-boxes' });
  const gBenchLines = h('svg:g', { class: 'sheet-bench-lines' });
  const gTraces = h('svg:g', { class: 'sheet-traces' });
  const overlay = h('svg:svg', { class: 'sheet-overlay', preserveAspectRatio: 'none' }, gTint, gSelUnder, gWires, gRings, gBoxes, gBenchLines, gTraces);
  const stage = h('div', { class: 'sheet-stage' }, img, overlay);
  const chipLayer = h('div', { class: 'sheet-chips' });
  const alsoOn = h('div', { class: 'also-on', hidden: true });
  const voltScale = createVoltScale();
  const tip = createTooltip();

  const zoomBy = (factor) => {
    const cx = root.clientWidth / 2;
    const cy = root.clientHeight / 2;
    zoomAt(cx, cy, cam.scale * factor);
  };
  const controls = h('div', { class: 'view-controls' },
    h('div', { class: 'view-buttons' },
      h('button', { class: 'btn small icon-only', title: 'Zoom in', 'aria-label': 'Zoom in', onclick: () => zoomBy(1.25) }, icon('plus')),
      h('button', { class: 'btn small icon-only', title: 'Zoom out', 'aria-label': 'Zoom out', onclick: () => zoomBy(0.8) }, icon('minus')),
      h('button', { class: 'btn small icon-only', title: 'Show all (F)', 'aria-label': 'Show all', onclick: () => fit() }, icon('fit'))));

  root.replaceChildren(stage, chipLayer, alsoOn, voltScale.el, controls);

  let baseScale = 1;
  let wireByNet = new Map();
  let powerRefs = new Set();
  let settleTimer = null;
  let animFrame = 0;
  let lastSize = { w: root.clientWidth, h: root.clientHeight };
  let placedChips = []; // { el, x, y } in mm for fast pan repositioning

  const applyTransform = () => {
    const ratio = cam.scale / baseScale;
    stage.style.transform = `translate(${cam.tx}px, ${cam.ty}px) scale(${ratio})`;
    for (const c of placedChips) {
      const [sx, sy] = mmToLocal(c.x, c.y);
      c.el.style.transform = `translate(${sx}px, ${sy}px) translate(-50%, -50%)`;
    }
  };

  const commitStageSize = () => {
    baseScale = cam.scale;
    stage.style.width = `${viewBox[2] * baseScale}px`;
    stage.style.height = `${viewBox[3] * baseScale}px`;
    stage.style.transform = `translate(${cam.tx}px, ${cam.ty}px)`;
    drawWires();
    drawChips();
  };

  const scheduleSettle = () => {
    clearTimeout(settleTimer);
    settleTimer = setTimeout(commitStageSize, SETTLE_MS);
  };

  const saveCamera = () => {
    if (activeIndex !== null) cameras.set(activeIndex, { ...cam });
  };

  const zoomAt = (px, py, nextScale, immediate = false) => {
    const clamped = clamp(nextScale, MIN_SCALE, MAX_SCALE);
    const [wx, wy] = localToMm(px, py);
    cam.scale = clamped;
    cam.tx = px - (wx - viewBox[0]) * clamped;
    cam.ty = py - (wy - viewBox[1]) * clamped;
    cam.auto = false;
    saveCamera();
    if (immediate) {
      clearTimeout(settleTimer);
      commitStageSize();
    } else {
      applyTransform();
      scheduleSettle();
    }
  };

  const fit = () => {
    if (!activeData || !root.clientWidth || !root.clientHeight) return;
    const [x1, y1, x2, y2] = usedBounds(activeData);
    const bw = Math.max(1, x2 - x1);
    const bh = Math.max(1, y2 - y1);
    const scale = clamp(Math.min(root.clientWidth / bw, root.clientHeight / bh), MIN_SCALE, MAX_SCALE);
    cam.scale = scale;
    cam.tx = (root.clientWidth - bw * scale) / 2 - (x1 - viewBox[0]) * scale;
    cam.ty = (root.clientHeight - bh * scale) / 2 - (y1 - viewBox[1]) * scale;
    cam.auto = true; // until the user moves the view, it follows the size of the window
    saveCamera();
    clearTimeout(settleTimer);
    commitStageSize();
  };

  const animateTo = (wx, wy) => {
    cancelAnimationFrame(animFrame);
    cam.auto = false;
    const targetTx = root.clientWidth / 2 - (wx - viewBox[0]) * cam.scale;
    const targetTy = root.clientHeight / 2 - (wy - viewBox[1]) * cam.scale;
    if (reducedMotion()) {
      cam.tx = targetTx;
      cam.ty = targetTy;
      saveCamera();
      commitStageSize();
      return;
    }
    const startTx = cam.tx;
    const startTy = cam.ty;
    const t0 = performance.now();
    const step = (now) => {
      const p = clamp((now - t0) / PAN_MS, 0, 1);
      const ease = 1 - (1 - p) * (1 - p);
      cam.tx = startTx + (targetTx - startTx) * ease;
      cam.ty = startTy + (targetTy - startTy) * ease;
      applyTransform();
      if (p < 1) animFrame = requestAnimationFrame(step);
      else {
        saveCamera();
        commitStageSize();
      }
    };
    animFrame = requestAnimationFrame(step);
  };

  // ---- drawing layers -------------------------------------------------------------------------------------------------------------

  const wirePathD = (segs) => segs.map(([x1, y1, x2, y2]) => `M${x1} ${y1}L${x2} ${y2}`).join('');

  const drawWires = () => {
    gWires.replaceChildren();
    if (!activeData || (app.mode !== 'V' && app.mode !== 'dV')) return;
    const strokeW = Math.max(0.35, 1.5 / cam.scale);
    const dash = `${Math.max(1.2, 5 / cam.scale)} ${Math.max(0.8, 3.5 / cam.scale)}`;
    for (const [net, segs] of wireByNet) {
      const v = displayVoltage(net);
      if (v === undefined) continue;
      gWires.append(h('svg:path', {
        class: 'wire-v',
        data: { net },
        d: wirePathD(segs),
        fill: 'none',
        stroke: voltColor(v),
        'stroke-width': strokeW,
        'stroke-opacity': 0.6,
        'stroke-linecap': 'round',
        'stroke-linejoin': 'round',
        'stroke-dasharray': v === null ? dash : undefined,
      }));
    }
  };

  const drawHighlights = () => {
    gSelUnder.replaceChildren();
    gRings.replaceChildren();
    gBoxes.replaceChildren();
    gTint.replaceChildren();
    if (!activeData) return;
    const marker = cssVar('--marker');
    const markerEdge = cssVar('--marker-edge');
    const selNet = selectedNetOf(app.sel);
    const hoverNet = selectedNetOf(app.hover);
    const selPart = app.sel?.kind === 'part' ? app.sel.ref : '';

    // Mode P tinting behind boxes
    if (app.mode === 'P') {
      const { map: powers, max } = partPowers();
      const weak = cssVar('--warn-weak');
      const bad = cssVar('--bad-weak');
      for (const s of activeData.symbols) {
        if (s.power || !powers.has(s.ref)) continue;
        const p = Math.abs(powers.get(s.ref));
        const [x1, y1, x2, y2] = normBox(s.box);
        gTint.append(h('svg:rect', { x: x1, y: y1, width: x2 - x1, height: y2 - y1, fill: mixRgb(weak, bad, Math.sqrt(p / max)), 'fill-opacity': 0.45, rx: 0.4 }));
      }
    }

    // Selected and hovered nets
    if (hoverNet && hoverNet !== selNet && wireByNet.has(hoverNet)) {
      gSelUnder.append(h('svg:path', {
        d: wirePathD(wireByNet.get(hoverNet)), fill: 'none', stroke: marker,
        'stroke-width': Math.max(1.4, 6 / cam.scale), 'stroke-opacity': 0.45, 'stroke-linecap': 'round', 'stroke-linejoin': 'round',
      }));
    }
    if (selNet && wireByNet.has(selNet)) {
      gSelUnder.append(h('svg:path', {
        d: wirePathD(wireByNet.get(selNet)), fill: 'none', stroke: marker,
        'stroke-width': Math.max(1.6, 7 / cam.scale), 'stroke-opacity': 0.9, 'stroke-linecap': 'round', 'stroke-linejoin': 'round',
      }));
    }
    if (selNet) {
      for (const pin of activeData.pins) {
        if (pin.hidden || pin.net !== selNet) continue;
        gRings.append(
          h('svg:circle', { cx: pin.x, cy: pin.y, r: 1.1, fill: 'none', stroke: markerEdge, 'stroke-width': 0.75 }),
          h('svg:circle', { cx: pin.x, cy: pin.y, r: 1.1, fill: 'none', stroke: marker, 'stroke-width': 0.45 }));
      }
    }

    // Problem outlines, selected part outline, DNP cross
    const probs = buildProblems();
    for (const s of activeData.symbols) {
      const [x1, y1, x2, y2] = normBox(s.box);
      const w = x2 - x1;
      const ht = y2 - y1;
      if (s.dnp) {
        const ink2 = cssVar('--ink-2');
        gBoxes.append(
          h('svg:line', { x1, y1, x2, y2, stroke: ink2, 'stroke-width': Math.max(0.35, 1.5 / cam.scale), 'stroke-linecap': 'round' }),
          h('svg:line', { x1: x2, y1, x2: x1, y2, stroke: ink2, 'stroke-width': Math.max(0.35, 1.5 / cam.scale), 'stroke-linecap': 'round' }));
      }
      if (!s.power) {
        const level = worstLevel(probs.parts.get(s.ref));
        if (level) {
          gBoxes.append(h('svg:rect', {
            x: x1 - 0.3, y: y1 - 0.3, width: w + 0.6, height: ht + 0.6, fill: 'none', rx: 0.4,
            stroke: cssVar(level === 'error' ? '--bad' : '--warn'), 'stroke-width': Math.max(0.3, 1.5 / cam.scale),
          }));
        }
      }
      if (selPart && s.ref === selPart && !s.power) {
        gBoxes.append(
          h('svg:rect', { x: x1 - 0.4, y: y1 - 0.4, width: w + 0.8, height: ht + 0.8, fill: 'none', rx: 0.5, stroke: markerEdge, 'stroke-width': Math.max(0.8, 3.5 / cam.scale) }),
          h('svg:rect', { x: x1 - 0.4, y: y1 - 0.4, width: w + 0.8, height: ht + 0.8, fill: 'none', rx: 0.5, stroke: marker, 'stroke-width': Math.max(0.5, 2.2 / cam.scale) }));
      }
    }
  };

  const drawTraces = () => {
    gTraces.replaceChildren();
    if (!activeData) return;
    const { nets, pins, parts } = parseTraces();
    const paper = cssVar('--paper');
    const seen = new Map();
    const dotAt = (x, y, color) => {
      const key = `${Math.round(x * 10)},${Math.round(y * 10)}`;
      const n = seen.get(key) || 0;
      seen.set(key, n + 1);
      gTraces.append(h('svg:circle', { cx: x + n * 1.4, cy: y, r: 1.1, fill: color, stroke: paper, 'stroke-width': 0.25 }));
    };
    for (const [net, colors] of nets) {
      const pin = activeData.pins.find((p) => p.net === net && !p.hidden) || activeData.pins.find((p) => p.net === net);
      const pt = pin ? [pin.x, pin.y] : itemMmPoint(activeData, { kind: 'net', net });
      if (pt) for (const c of colors) dotAt(pt[0], pt[1], c);
    }
    for (const [id, colors] of pins) {
      const dot = id.lastIndexOf('.');
      const ref = id.slice(0, dot);
      const num = id.slice(dot + 1);
      const pin = activeData.pins.find((p) => p.ref === ref && p.num === num);
      if (pin) for (const c of colors) dotAt(pin.x, pin.y, c);
    }
    for (const [ref, colors] of parts) {
      const sym = activeData.symbols.find((s) => s.ref === ref && !s.power);
      if (!sym) continue;
      const [, y1, x2] = normBox(sym.box);
      for (const c of colors) dotAt(x2, y1, c);
    }
  };

  const drawChips = () => {
    chipLayer.replaceChildren();
    gBenchLines.replaceChildren();
    placedChips = [];
    if (!activeData) return;

    const addChip = (el, x, y) => {
      const [sx, sy] = mmToLocal(x, y);
      el.style.transform = `translate(${sx}px, ${sy}px) translate(-50%, -50%)`;
      chipLayer.append(el);
      placedChips.push({ el, x, y });
    };

    const symRects = activeData.symbols.map((s) => {
      const [x1, y1, x2, y2] = normBox(s.box);
      const [sx1, sy1] = mmToLocal(x1, y1);
      const [sx2, sy2] = mmToLocal(x2, y2);
      return { x1: sx1, y1: sy1, x2: sx2, y2: sy2 };
    });
    const placedRects = [];

    // Voltage / dV chips
    if ((app.mode === 'V' || app.mode === 'dV') && cam.scale >= CHIP_MIN_SCALE) {
      const netsSorted = [...wireByNet.entries()].map(([net, segs]) => {
        const total = segs.reduce((sum, [x1, y1, x2, y2]) => sum + Math.hypot(x2 - x1, y2 - y1), 0);
        return { net, segs: [...segs].sort((a, b) => Math.hypot(b[2] - b[0], b[3] - b[1]) - Math.hypot(a[2] - a[0], a[3] - a[1])), total };
      }).sort((a, b) => b.total - a.total);

      for (const { net, segs } of netsSorted) {
        if (net === app.state?.ground) continue;
        const v = displayVoltage(net);
        if (v === undefined || v === null) continue; // the dashed line says that a net is floating
        const text = fmtVolts(v, 3);
        const w = text.length * 6.2 + 12;
        const ht = 17;
        let spot = null;
        for (const [x1, y1, x2, y2] of segs) {
          for (const t of [0.5, 0.35, 0.65, 0.2, 0.8]) {
            const mx = x1 + (x2 - x1) * t;
            const my = y1 + (y2 - y1) * t;
            const [sx, sy] = mmToLocal(mx, my);
            const rect = { x1: sx - w / 2, y1: sy - ht / 2, x2: sx + w / 2, y2: sy + ht / 2 };
            if (placedRects.some((r) => rectsOverlap(rect, r, 2))) continue;
            if (symRects.some((r) => rectsOverlap(rect, r, 1))) continue;
            spot = { mx, my, rect };
            break;
          }
          if (spot) break;
        }
        if (spot) {
          placedRects.push(spot.rect);
          addChip(h('div', { class: 'view-chip volt', style: { '--chip-color': voltColor(v) } }, text), spot.mx, spot.my);
        }
      }
    }

    // Black lead tag in dV mode
    if (app.mode === 'dV' && app.minus) {
      const pt = itemMmPoint(activeData, { kind: 'net', net: app.minus });
      if (pt) addChip(h('div', { class: 'view-chip minus', title: `Black lead: ${netLabel(app.minus)}` }, '−'), pt[0], pt[1]);
    }

    // Mode I current chips
    if (app.mode === 'I' && cam.scale >= CHIP_MIN_SCALE) {
      // A part can have several symbols, for example the two op-amps of one case: the pin belongs to the nearest one.
      const ownerOf = (pin) => {
        const away = ([x1, y1, x2, y2]) => Math.hypot(Math.max(x1 - pin.x, 0, pin.x - x2), Math.max(y1 - pin.y, 0, pin.y - y2));
        return activeData.symbols.filter((s) => s.ref === pin.ref && !s.power).map((s) => [away(normBox(s.box)), s]).sort((a, b) => a[0] - b[0])[0]?.[1];
      };
      const twoPinDone = new Set();
      for (const pin of activeData.pins) {
        if (pin.hidden || powerRefs.has(pin.ref)) continue;
        const part = partOf(pin.ref);
        if (!part) continue;
        const i = currentOf(`${pin.ref}.${pin.num}`);
        if (i === undefined || Math.abs(i) < MIN_CURRENT) continue;
        if (part.two_pin) {
          if (twoPinDone.has(pin.ref)) continue;
          const other = part.pins.find((p) => p.num !== pin.num);
          const otherI = other ? currentOf(`${pin.ref}.${other.num}`) : undefined;
          if (i < 0 && otherI !== undefined && otherI > 0) continue;
          twoPinDone.add(pin.ref);
        }
        const sym = ownerOf(pin);
        let dx = 1;
        let dy = 0;
        if (sym) {
          const [x1, y1, x2, y2] = normBox(sym.box);
          const vx = (x1 + x2) / 2 - pin.x;
          const vy = (y1 + y2) / 2 - pin.y;
          const len = Math.hypot(vx, vy) || 1;
          dx = vx / len;
          dy = vy / len;
        }
        // Positive current goes into the symbol; negative leaves it.
        const adx = i >= 0 ? dx : -dx;
        const ady = i >= 0 ? dy : -dy;
        const offMm = 18 / cam.scale;
        const cx = pin.x - dx * offMm;
        const cy = pin.y - dy * offMm;
        addChip(h('div', { class: 'view-chip current' }, arrowSvg(adx, ady), fmt(Math.abs(i), 'A', 3)), cx, cy);
      }
    }

    // Mode P power chips (one chip per part, preferring unit 1)
    if (app.mode === 'P' && cam.scale >= 1.2) {
      const { map: powers } = partPowers();
      const shown = new Set();
      const ordered = [...activeData.symbols].sort((a, b) => (a.unit || 1) - (b.unit || 1));
      for (const s of ordered) {
        if (s.power || !powers.has(s.ref) || shown.has(s.ref)) continue;
        shown.add(s.ref);
        const [x1, y1, x2, y2] = normBox(s.box);
        addChip(h('div', { class: 'view-chip power' }, fmt(powers.get(s.ref), 'W', 3)), (x1 + x2) / 2, (y1 + y2) / 2);
      }
    }

    // Bench chips (active sources, loads, instruments)
    const bench = app.state?.bench;
    if (bench) {
      const entries = [...(bench.sources || []), ...(bench.loads || []), ...(bench.instruments || [])].filter((e) => e.on !== false && e.plus);
      const pinUsed = new Map();
      const ink2 = cssVar('--ink-2');
      for (const entry of entries) {
        const pin = activeData.pins.find((p) => p.net === entry.plus && !p.hidden) || activeData.pins.find((p) => p.net === entry.plus);
        if (!pin) continue;
        const n = pinUsed.get(entry.plus) || 0;
        pinUsed.set(entry.plus, n + 1);
        const info = benchChipInfo(entry);
        const bw = info.text.length * 6.2 + 22;
        const bh = 18;
        let cx = pin.x + n * 16;
        let cy = pin.y - 10 - n * 6;
        // Try a few offsets above/below the pin to avoid covering symbols or voltage chips.
        for (const [ox, oy] of [[0, -10], [8, -10], [-8, -10], [0, -16], [10, 10], [-10, 10]]) {
          const tx = pin.x + ox + n * 14;
          const ty = pin.y + oy;
          const [sx, sy] = mmToLocal(tx, ty);
          const rect = { x1: sx - bw / 2, y1: sy - bh / 2, x2: sx + bw / 2, y2: sy + bh / 2 };
          if (!placedRects.some((r) => rectsOverlap(rect, r, 2)) && !symRects.some((r) => rectsOverlap(rect, r, 2))) {
            cx = tx;
            cy = ty;
            placedRects.push(rect);
            break;
          }
        }
        const dash = `${Math.max(0.6, 2 / cam.scale)} ${Math.max(0.5, 1.5 / cam.scale)}`;
        gBenchLines.append(h('svg:line', { x1: pin.x, y1: pin.y, x2: cx, y2: cy, stroke: ink2, 'stroke-width': Math.max(0.2, 1 / cam.scale), 'stroke-dasharray': dash }));
        const btn = h('button', {
          type: 'button',
          class: 'view-chip bench',
          title: `${entry.id} on ${netLabel(entry.plus)}`,
          onclick: (e) => {
            e.stopPropagation();
            openTab('power', { id: entry.id });
          },
        }, icon(info.icon), info.text);
        addChip(btn, cx, cy);
      }
    }
  };

  const updateAlsoOn = async () => {
    const pages = app.state?.pages || [];
    if (pages.length < 2 || !app.sel || !activeData || sheetHasItem(activeData, app.sel)) {
      alsoOn.hidden = true;
      return;
    }
    const selNow = app.sel;
    const found = [];
    for (const p of pages) {
      if (p.index === activeIndex) continue;
      try {
        const d = await sheetData(p.index);
        if (sheetHasItem(d, selNow)) found.push(p);
      } catch { /* ignore sheet fetch failure */ }
    }
    if (app.sel !== selNow || !found.length) {
      alsoOn.hidden = true;
      return;
    }
    const pageBtn = (p) => h('button', { type: 'button', class: 'btn small', onclick: () => setSheet(p.index) }, p.name === '/' ? 'Root sheet' : p.name);
    alsoOn.replaceChildren('Also on:', ...found.map(pageBtn));
    alsoOn.hidden = false;
  };

  const redrawAll = () => {
    voltScale.update();
    drawWires();
    drawHighlights();
    drawTraces();
    drawChips();
    updateAlsoOn();
    tip.refresh();
  };

  // ---- sheet loading --------------------------------------------------------------------------------------------------------------

  let loadToken = 0;
  const loadSheet = async (index, { focusItem = null } = {}) => {
    const token = ++loadToken;
    const data = await sheetData(index);
    if (token !== loadToken) return;
    activeIndex = index;
    activeData = data;
    viewBox = data.view || [0, 0, 297, 210];
    wireByNet = wireMapOf(data);
    powerRefs = new Set(data.symbols.filter((s) => s.power).map((s) => s.ref));
    overlay.setAttribute('viewBox', viewBox.join(' '));
    img.src = sheetUrl(index);
    if (cameras.has(index)) {
      cam = { ...cameras.get(index) };
      commitStageSize();
    } else if (root.clientWidth && root.clientHeight) {
      fit();
    } else {
      commitStageSize();
    }
    redrawAll();
    if (focusItem) {
      const pt = itemMmPoint(data, focusItem);
      if (pt) animateTo(pt[0], pt[1]);
    }
  };

  const revealItem = async (item) => {
    if (!item || !activeData) return;
    const pt = itemMmPoint(activeData, item);
    if (pt) {
      animateTo(pt[0], pt[1]);
      return;
    }
    const pages = app.state?.pages || [];
    for (const p of pages) {
      if (p.index === activeIndex) continue;
      try {
        const d = await sheetData(p.index);
        if (sheetHasItem(d, item)) {
          setSheet(p.index);
          pendingFocus = item;
          return;
        }
      } catch { /* ignore */ }
    }
  };

  let pendingFocus = null;

  // ---- hit testing ----------------------------------------------------------------------------------------------------------------

  const hitAt = (sx, sy) => {
    if (!activeData) return null;
    const [mx, my] = localToMm(sx, sy);

    // 1. Pins
    let bestPin = null;
    let bestPinD = PIN_HIT_MM;
    for (const p of activeData.pins) {
      if (p.hidden) continue;
      const d = Math.hypot(mx - p.x, my - p.y);
      if (d <= bestPinD) {
        bestPinD = d;
        bestPin = p;
      }
    }
    if (bestPin) {
      if (powerRefs.has(bestPin.ref)) return bestPin.net ? { kind: 'net', net: bestPin.net } : null;
      if (app.mode === 'I' || app.mode === 'P') return { kind: 'pin', ref: bestPin.ref, num: bestPin.num, net: bestPin.net || '' };
      return bestPin.net ? { kind: 'net', net: bestPin.net } : { kind: 'pin', ref: bestPin.ref, num: bestPin.num, net: '' };
    }

    // 2. Wires
    let bestWire = null;
    let bestWireD = WIRE_HIT_MM;
    for (const [x1, y1, x2, y2, net] of activeData.wires) {
      if (!net) continue;
      const d = distToSegment(mx, my, x1, y1, x2, y2);
      if (d <= bestWireD) {
        bestWireD = d;
        bestWire = net;
      }
    }
    if (bestWire) return { kind: 'net', net: bestWire };

    // 3. Label text
    for (const l of activeData.labels) {
      if (!l.net) continue;
      const w = Math.max(4, String(l.text || '').length * 1.4);
      const ht = 2.8;
      if (mx >= l.x - w / 2 && mx <= l.x + w / 2 && my >= l.y - ht / 2 && my <= l.y + ht / 2) return { kind: 'net', net: l.net };
    }

    // 4. Symbol boxes (smallest box wins)
    let bestSym = null;
    let bestArea = Infinity;
    for (const s of activeData.symbols) {
      const [x1, y1, x2, y2] = normBox(s.box);
      if (mx >= x1 && mx <= x2 && my >= y1 && my <= y2) {
        const area = (x2 - x1) * (y2 - y1);
        if (area < bestArea) {
          bestArea = area;
          bestSym = s;
        }
      }
    }
    if (bestSym) {
      if (bestSym.power) {
        const pin = activeData.pins.find((p) => p.ref === bestSym.ref && p.net);
        return pin ? { kind: 'net', net: pin.net } : null;
      }
      return { kind: 'part', ref: bestSym.ref };
    }
    return null;
  };

  // ---- pointer, touch and wheel events --------------------------------------------------------------------------------------------

  const pointers = new Map();
  let dragging = false;
  let moved = false;
  let downPt = { x: 0, y: 0 };
  let panStart = { tx: 0, ty: 0 };
  let pinchDist = 0;

  const localPos = (e) => {
    const r = root.getBoundingClientRect();
    return [e.clientX - r.left, e.clientY - r.top];
  };

  root.addEventListener('wheel', (e) => {
    if (!activeData) return;
    e.preventDefault();
    const [lx, ly] = localPos(e);
    const step = e.ctrlKey ? -e.deltaY * 0.01 : -e.deltaY * 0.002;
    const factor = Math.exp(clamp(step, -0.5, 0.5));
    zoomAt(lx, ly, cam.scale * factor);
  }, { passive: false });

  root.addEventListener('pointerdown', (e) => {
    if (e.target.closest?.('.view-controls, .also-on, .view-chip.bench')) return;
    if (e.button !== 0 && e.button !== 1) return;
    if (e.button === 1) e.preventDefault();
    const [lx, ly] = localPos(e);
    pointers.set(e.pointerId, { x: lx, y: ly });
    root.setPointerCapture(e.pointerId);
    if (pointers.size === 1) {
      dragging = true;
      moved = false;
      downPt = { x: lx, y: ly };
      panStart = { tx: cam.tx, ty: cam.ty };
    } else if (pointers.size === 2) {
      moved = true;
      const [a, b] = [...pointers.values()];
      pinchDist = Math.hypot(b.x - a.x, b.y - a.y) || 1;
    }
  });

  root.addEventListener('pointermove', (e) => {
    const [lx, ly] = localPos(e);
    if (pointers.has(e.pointerId)) {
      const prev = pointers.get(e.pointerId);
      pointers.set(e.pointerId, { x: lx, y: ly });
      if (pointers.size === 2) {
        const [a, b] = [...pointers.values()];
        const dist = Math.hypot(b.x - a.x, b.y - a.y) || 1;
        const midX = (a.x + b.x) / 2;
        const midY = (a.y + b.y) / 2;
        zoomAt(midX, midY, cam.scale * (dist / pinchDist));
        pinchDist = dist;
        return;
      }
      if (dragging) {
        const dx = lx - downPt.x;
        const dy = ly - downPt.y;
        if (!moved && Math.hypot(dx, dy) >= DRAG_PX) {
          moved = true;
          root.classList.add('dragging');
          tip.hide();
        }
        if (moved) {
          cam.tx = panStart.tx + dx;
          cam.ty = panStart.ty + dy;
          cam.auto = false;
          saveCamera();
          applyTransform();
          scheduleSettle();
        }
        return;
      }
      if (Math.hypot(lx - prev.x, ly - prev.y) === 0) return;
    }
    const hit = hitAt(lx, ly);
    hover(hit);
    tip.show(hit, e.clientX, e.clientY);
  });

  const endPointer = (e) => {
    if (!pointers.has(e.pointerId)) return;
    pointers.delete(e.pointerId);
    if (pointers.size === 0) {
      const wasMoved = moved;
      dragging = false;
      root.classList.remove('dragging');
      if (!wasMoved && e.button === 0 && e.type === 'pointerup') {
        const [lx, ly] = localPos(e);
        const hit = hitAt(lx, ly);
        if (hit) pick(hit, e);
        else select(null, 'click');
      }
      moved = false;
    }
  };
  root.addEventListener('pointerup', endPointer);
  root.addEventListener('pointercancel', endPointer);
  root.addEventListener('pointerleave', () => {
    if (!dragging) {
      hover(null);
      tip.hide();
    }
  });

  root.addEventListener('dblclick', (e) => {
    if (e.target.closest?.('.view-controls, .also-on, .view-chip.bench')) return;
    const [lx, ly] = localPos(e);
    const hit = hitAt(lx, ly);
    if (hit && hit.ref) openTab('parts', { ref: hit.ref });
  });

  root.addEventListener('contextmenu', (e) => {
    if (e.target.closest?.('.view-controls, .also-on, .view-chip.bench')) return;
    e.preventDefault();
    const [lx, ly] = localPos(e);
    const hit = hitAt(lx, ly);
    if (!hit) return;
    if (hit.kind === 'net' && hit.net) netMenu(hit.net, e.clientX, e.clientY);
    else if (hit.kind === 'pin' && hit.net) netMenu(hit.net, e.clientX, e.clientY);
    else if (hit.kind === 'part' && hit.ref) partMenu(hit.ref, e.clientX, e.clientY);
  });

  // ---- resize and events ----------------------------------------------------------------------------------------------------------

  const ro = new ResizeObserver(() => {
    const w = root.clientWidth;
    const ht = root.clientHeight;
    if (!w || !ht || !activeData) return;
    if (!lastSize.w || !lastSize.h) {
      lastSize = { w, h: ht };
      if (!cameras.has(activeIndex) || cam.auto) fit();
      else commitStageSize();
      return;
    }
    if (cam.auto) {
      lastSize = { w, h: ht };
      fit();
      return;
    }
    const cx = (lastSize.w / 2 - cam.tx) / cam.scale + viewBox[0];
    const cy = (lastSize.h / 2 - cam.ty) / cam.scale + viewBox[1];
    cam.tx = w / 2 - (cx - viewBox[0]) * cam.scale;
    cam.ty = ht / 2 - (cy - viewBox[1]) * cam.scale;
    lastSize = { w, h: ht };
    saveCamera();
    commitStageSize();
  });
  ro.observe(root);

  on('sheet', (index) => {
    const focus = pendingFocus;
    pendingFocus = null;
    loadSheet(index, { focusItem: focus }).catch(report);
  });
  on('sheets', () => loadSheet(app.sheet).catch(report));
  on('op', redrawAll);
  on('state', redrawAll);
  on('mode', redrawAll);
  on('traces', drawTraces);
  on('theme', redrawAll);
  on('hover', drawHighlights);
  on('select', ({ item, source }) => {
    drawHighlights();
    updateAlsoOn();
    if (source === 'link' || source === 'kicad') revealItem(item);
  });
  on('kicad-select', (data) => {
    if (data.nets?.length) revealItem({ kind: 'net', net: data.nets[0] });
    else if (data.pads?.length) {
      const dot = data.pads[0].lastIndexOf('.');
      revealItem({ kind: 'pin', ref: data.pads[0].slice(0, dot), num: data.pads[0].slice(dot + 1) });
    } else if (data.refs?.length) revealItem({ kind: 'part', ref: data.refs[0] });
  });
  on('fit', () => {
    if (!root.hidden) fit();
  });
  on('view', () => {
    if (!root.hidden && activeData && !cameras.has(activeIndex)) fit();
  });

  await loadSheet(app.sheet);
}
