// PCB canvas view with spatial hit index and offscreen static copper cache.

import { app, cssVar, currentOf, fmt, fmtDbChange, fmtField, fmtVolts, h, hasEmiChange, hover, hToDbua, icon, needBoard, netColor, netMenu, on, openTab, partOf, pick, report, select, setEmiMap, setHeatMap, showInKiCad } from './core.js';
import {
  SCALE_ROOM, buildProblems, clamp, createTooltip, createVoltScale, displayVoltage, distToSegment, mixRgb,
  parseTraces, partMenu, partPowers, rectsOverlap, reducedMotion, selectedNetOf, worstLevel,
} from './sheet.js';

const MIN_SCALE = 0.5;
const MAX_SCALE = 120;
const DRAG_PX = 4;
const CELL_MM = 2;
const SETTLE_MS = 60;
const PAN_MS = 150;
const MIN_CURRENT = 1e-6;
const CHIP_HIGH = 16;
const CHIP_COST = 4; // a chip that covers more than this stays away: a reference costs more, a pad of another net too
const STORE_LAYERS = 'kispice.board.layers';
const STORE_FLIP = 'kispice.board.flip';

const cellKey = (cx, cy) => (cx + 32768) * 65536 + (cy + 32768);

function readStored(key, fallback) {
  try {
    return localStorage.getItem(key) ?? fallback;
  } catch {
    return fallback;
  }
}

function writeStored(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch { /* ignore storage errors */ }
}

/** Chain unordered Edge.Cuts segments into closed loops so the board outline can be filled cleanly. */
function buildEdgeLoops(edges) {
  const remaining = edges.filter((e) => e.length >= 2).map((e) => e.map(([x, y]) => [x, y]));
  const loops = [];
  const near = (a, b) => Math.hypot(a[0] - b[0], a[1] - b[1]) <= 0.1;
  while (remaining.length) {
    const loop = remaining.shift().slice();
    let grew = true;
    while (grew) {
      grew = false;
      const tail = loop.at(-1);
      if (loop.length >= 3 && near(tail, loop[0])) break;
      for (let i = 0; i < remaining.length; i++) {
        const seg = remaining[i];
        if (near(tail, seg[0])) {
          loop.push(...seg.slice(1));
          remaining.splice(i, 1);
          grew = true;
          break;
        }
        if (near(tail, seg.at(-1))) {
          loop.push(...seg.slice(0, -1).reverse());
          remaining.splice(i, 1);
          grew = true;
          break;
        }
      }
    }
    if (loop.length >= 3) loops.push(loop);
  }
  return loops;
}

function pointInFlatPoly(x, y, pts) {
  let inside = false;
  for (let i = 0, j = pts.length - 2; i < pts.length; j = i, i += 2) {
    const xi = pts[i];
    const yi = pts[i + 1];
    const xj = pts[j];
    const yj = pts[j + 1];
    const hit = yi > y !== yj > y && x < ((xj - xi) * (y - yi)) / (yj - yi) + xi;
    if (hit) inside = !inside;
  }
  return inside;
}

function flatPolyBbox(pts) {
  let x1 = Infinity;
  let y1 = Infinity;
  let x2 = -Infinity;
  let y2 = -Infinity;
  for (let i = 0; i < pts.length; i += 2) {
    const x = pts[i];
    const y = pts[i + 1];
    if (x < x1) x1 = x;
    if (y < y1) y1 = y;
    if (x > x2) x2 = x;
    if (y > y2) y2 = y;
  }
  return [x1, y1, x2, y2];
}

function padContains(pad, mx, my, padMargin) {
  const dx = mx - pad.x;
  const dy = my - pad.y;
  // Pad rotation is CCW in KiCad (y down), so inverse rotation to pad-local is +rot.
  const rad = (pad.rot * Math.PI) / 180;
  const c = Math.cos(rad);
  const s = Math.sin(rad);
  const lx = dx * c - dy * s;
  const ly = dx * s + dy * c;
  const hw = pad.w / 2 + padMargin;
  const hh = pad.h / 2 + padMargin;
  if (pad.shape === 'circle') {
    const r = Math.max(hw, hh);
    return lx * lx + ly * ly <= r * r;
  }
  if (pad.shape === 'oval') {
    const rx = Math.max(hw, 1e-4);
    const ry = Math.max(hh, 1e-4);
    return (lx * lx) / (rx * rx) + (ly * ly) / (ry * ry) <= 1;
  }
  return Math.abs(lx) <= hw && Math.abs(ly) <= hh;
}

function tracePadShape(ctx, pad) {
  const hw = pad.w / 2;
  const hh = pad.h / 2;
  ctx.beginPath();
  if (pad.shape === 'circle') {
    ctx.arc(0, 0, Math.min(hw, hh), 0, Math.PI * 2);
  } else if (pad.shape === 'oval') {
    if (Math.abs(pad.w - pad.h) < 1e-4) {
      ctx.arc(0, 0, hw, 0, Math.PI * 2);
    } else if (pad.w > pad.h) {
      const r = hh;
      const off = hw - r;
      ctx.arc(-off, 0, r, Math.PI / 2, (Math.PI * 3) / 2);
      ctx.arc(off, 0, r, -Math.PI / 2, Math.PI / 2);
      ctx.closePath();
    } else {
      const r = hw;
      const off = hh - r;
      ctx.arc(0, -off, r, Math.PI, 0);
      ctx.arc(0, off, r, 0, Math.PI);
      ctx.closePath();
    }
  } else if (pad.shape === 'roundrect') {
    const rr = pad.rr ?? 0.25;
    const r = Math.min(pad.w, pad.h) * rr;
    if (ctx.roundRect) ctx.roundRect(-hw, -hh, pad.w, pad.h, r);
    else ctx.rect(-hw, -hh, pad.w, pad.h);
  } else {
    ctx.rect(-hw, -hh, pad.w, pad.h);
  }
}

function traceDrillHole(ctx, pad) {
  const drill = pad.drill;
  if (!drill?.length) return;
  const ox = pad.off?.[0] || 0;
  const oy = pad.off?.[1] || 0;
  const dw = drill[0];
  const dh = drill.length > 1 ? drill[1] : dw;
  if (dw <= 0) return;
  ctx.beginPath();
  if (Math.abs(dw - dh) < 1e-4) {
    ctx.arc(ox, oy, dw / 2, 0, Math.PI * 2);
  } else if (dw > dh) {
    const r = dh / 2;
    const off = dw / 2 - r;
    ctx.arc(ox - off, oy, r, Math.PI / 2, (Math.PI * 3) / 2);
    ctx.arc(ox + off, oy, r, -Math.PI / 2, Math.PI / 2);
    ctx.closePath();
  } else {
    const r = dw / 2;
    const off = dh / 2 - r;
    ctx.arc(ox, oy - off, r, Math.PI, 0);
    ctx.arc(ox, oy + off, r, 0, Math.PI);
    ctx.closePath();
  }
  ctx.fill();
}

function buildSpatialIndex(board) {
  const pads = new Map();
  const vias = new Map();
  const tracks = new Map();
  const arcs = new Map();
  const zones = new Map();
  const fps = new Map();
  const put = (map, x1, y1, x2, y2, idx) => {
    const cx1 = Math.floor(x1 / CELL_MM);
    const cy1 = Math.floor(y1 / CELL_MM);
    const cx2 = Math.floor(x2 / CELL_MM);
    const cy2 = Math.floor(y2 / CELL_MM);
    for (let cx = cx1; cx <= cx2; cx++) {
      for (let cy = cy1; cy <= cy2; cy++) {
        const k = cellKey(cx, cy);
        let list = map.get(k);
        if (!list) {
          list = [];
          map.set(k, list);
        }
        list.push(idx);
      }
    }
  };
  for (let i = 0; i < board.pads.length; i++) {
    const p = board.pads[i];
    const r = Math.hypot(p.w, p.h) / 2 + 0.5;
    put(pads, p.x - r, p.y - r, p.x + r, p.y + r, i);
  }
  for (let i = 0; i < board.vias.length; i++) {
    const v = board.vias[i];
    const r = v[3] / 2 + 0.5;
    put(vias, v[1] - r, v[2] - r, v[1] + r, v[2] + r, i);
  }
  for (let i = 0; i < board.tracks.length; i++) {
    const t = board.tracks[i];
    const r = t[2] / 2 + 0.5;
    put(tracks, Math.min(t[3], t[5]) - r, Math.min(t[4], t[6]) - r, Math.max(t[3], t[5]) + r, Math.max(t[4], t[6]) + r, i);
  }
  for (let i = 0; i < board.arcs.length; i++) {
    const a = board.arcs[i];
    const [x1, y1, x2, y2] = flatPolyBbox(a[3]);
    const r = a[2] / 2 + 0.5;
    put(arcs, x1 - r, y1 - r, x2 + r, y2 + r, i);
  }
  for (let i = 0; i < board.zones.length; i++) {
    const [x1, y1, x2, y2] = flatPolyBbox(board.zones[i][2]);
    put(zones, x1, y1, x2, y2, i);
  }
  for (let i = 0; i < board.footprints.length; i++) {
    const [x1, y1, x2, y2] = board.footprints[i].box;
    put(fps, x1, y1, x2, y2, i);
  }
  return { pads, vias, tracks, arcs, zones, fps, netPads: groupByNet(board.pads, (p) => p.net), netTracks: groupByNet(board.tracks, (t) => t[1]) };
}

function groupByNet(items, netOf) {
  const map = new Map();
  for (const item of items) {
    const list = map.get(netOf(item));
    if (list) list.push(item);
    else map.set(netOf(item), [item]);
  }
  return map;
}

// ---- module state -----------------------------------------------------------------------------------------------------------------

let activeRoot = null;
let activeBoard = null;
let bbox = [0, 0, 100, 100];
let cam = { scale: 1, tx: 0, ty: 0 };
let flip = readStored(STORE_FLIP, 'false') === 'true';
let refBoxes = []; // the references on the picture: { ref, x1, y1, x2, y2 } in pixels of the view
let chips = []; // the values on the picture: { text, color, width, at }, at is the centre in mm

function mmToLocal(x, y) {
  const ox = bbox[0];
  const oy = bbox[1];
  const bw = bbox[2] - bbox[0];
  const mx = flip ? ox + bw - (x - ox) : x;
  return [(mx - ox) * cam.scale + cam.tx, (y - oy) * cam.scale + cam.ty];
}

function localToMm(sx, sy) {
  const ox = bbox[0];
  const oy = bbox[1];
  const bw = bbox[2] - bbox[0];
  const mx = (sx - cam.tx) / cam.scale + ox;
  const x = flip ? ox + bw - (mx - ox) : mx;
  return [x, (sy - cam.ty) / cam.scale + oy];
}

function itemMmPoint(board, item) {
  if (!board || !item) return null;
  if (item.kind === 'pin') {
    const pad = board.pads.find((p) => p.ref === item.ref && p.num === String(item.num));
    return pad ? [pad.x, pad.y] : null;
  }
  if (item.kind === 'net' && item.net) {
    const nid = board.nets.indexOf(item.net);
    if (nid < 0) return null;
    const pad = board.pads.find((p) => p.net === nid);
    if (pad) return [pad.x, pad.y];
    const tr = board.tracks.find((t) => t[1] === nid);
    if (tr) return [(tr[3] + tr[5]) / 2, (tr[4] + tr[6]) / 2];
    const via = board.vias.find((v) => v[0] === nid);
    return via ? [via[1], via[2]] : null;
  }
  if (item.kind === 'part' && item.ref) {
    const fp = board.footprints.find((f) => f.ref === item.ref);
    if (!fp) return null;
    const [x1, y1, x2, y2] = fp.box;
    return [(x1 + x2) / 2, (y1 + y2) / 2];
  }
  return null;
}

/** Window pixel coordinates of a net (first pad), pin centre (pad), or footprint box centre. */
export function screenOf(item) {
  if (!activeRoot || !activeBoard || !item) return null;
  const pt = itemMmPoint(activeBoard, item);
  if (!pt) return null;
  const rect = activeRoot.getBoundingClientRect();
  const [lx, ly] = mmToLocal(pt[0], pt[1]);
  return { x: rect.left + lx, y: rect.top + ly };
}

const chipBox = (chip) => {
  const [x, y] = mmToLocal(...chip.at);
  return { x1: x - chip.width / 2, y1: y - CHIP_HIGH / 2, x2: x + chip.width / 2, y2: y + CHIP_HIGH / 2 };
};

/** The values and the references on the picture, with their boxes in pixels of the view. */
export const labels = () => ({ chips: chips.map((chip) => ({ text: chip.text, ...chipBox(chip) })), refs: refBoxes });

export async function init(root) {
  activeRoot = root;
  const canvas = h('canvas', { class: 'board-canvas', 'aria-label': 'PCB layout' });
  const ctx = canvas.getContext('2d');
  const staticCanvas = document.createElement('canvas');
  const sctx = staticCanvas.getContext('2d');
  const emptyEl = h('p', { class: 'board-empty', hidden: true }, 'This project has no PCB file.');
  const voltScale = createVoltScale();
  const tip = createTooltip();
  const heatTipEl = h('div', { class: 'tip view-tip heat-tip', role: 'tooltip', hidden: true });
  const heatCanvas = document.createElement('canvas');
  const hctx = heatCanvas.getContext('2d');
  let heatCache = { map: null, layer: '', theme: '' };
  let copperCache = { copper: null, theme: '', stops: null, low: 0, high: 0, tracks: [], vias: [] };
  let heatVersion = 0;
  const emiCanvases = new Map();
  let emiCacheOwner = null;
  let emiCacheTheme = '';
  let emiVersion = 0;

  const heatLowEl = h('span', null, '');
  const heatHighEl = h('span', null, '');
  const heatStaleEl = h('span', { class: 'heat-scale-stale', hidden: true }, 'out of date');
  const heatScaleEl = h('div', { class: 'heat-scale', hidden: true },
    heatLowEl,
    h('div', { class: 'heat-scale-bar' }),
    heatHighEl,
    heatStaleEl);
  const copperLowEl = h('span', null, '');
  const copperHighEl = h('span', null, '');
  const copperStaleEl = h('span', { class: 'heat-scale-stale', hidden: true }, 'out of date');
  const copperScaleEl = h('div', { class: 'heat-scale copper-scale', hidden: true },
    copperLowEl,
    h('div', { class: 'heat-scale-bar' }),
    copperHighEl,
    copperStaleEl);
  const emiScaleNameEl = h('span', { class: 'heat-scale-name' }, '');
  const emiLowEl = h('span', null, '');
  const emiScaleBarEl = h('div', { class: 'heat-scale-bar' });
  const emiHighEl = h('span', null, '');
  const emiStaleEl = h('span', { class: 'heat-scale-stale', hidden: true }, 'out of date');
  const emiScaleEl = h('div', { class: 'heat-scale emi-scale', hidden: true },
    emiScaleNameEl,
    emiLowEl,
    emiScaleBarEl,
    emiHighEl,
    emiStaleEl);
  const heatScalesEl = h('div', { class: 'heat-scales' }, heatScaleEl, copperScaleEl, emiScaleEl);

  let layerMode = readStored(STORE_LAYERS, 'both');
  if (!['front', 'back', 'both'].includes(layerMode)) layerMode = 'both';
  let loaded = false;
  let fitted = false;
  let edgeLoops = [];
  let index = null;
  let cacheKey = '';
  let cacheCam = { scale: 1, tx: 0, ty: 0 };
  let settleTimer = null;
  let animFrame = 0;
  let lastSize = { w: 0, h: 0 };

  const layerButtons = [['front', 'Front'], ['back', 'Back'], ['both', 'Both']].map(([id, label]) =>
    h('button', {
      type: 'button',
      data: { layer: id },
      'aria-pressed': String(layerMode === id),
      onclick: () => {
        layerMode = id;
        writeStored(STORE_LAYERS, id);
        updateControls();
        render(true);
      },
    }, label));

  const flipBtn = h('button', {
    type: 'button',
    class: 'btn small icon-only',
    title: 'Flip horizontally',
    'aria-label': 'Flip horizontally',
    'aria-pressed': String(flip),
    onclick: () => {
      flip = !flip;
      writeStored(STORE_FLIP, String(flip));
      updateControls();
      render(true);
    },
  }, icon('flip'));

  const kicadBtn = h('button', {
    type: 'button',
    class: 'btn small icon-only',
    title: 'Show in KiCad',
    'aria-label': 'Show in KiCad',
    hidden: true,
    onclick: () => app.sel && showInKiCad(app.sel),
  }, icon('link'));

  const heatBtn = h('button', {
    type: 'button',
    class: 'btn small heat-toggle',
    title: 'Show temperature map on the PCB',
    'aria-label': 'Show temperature map on the PCB',
    'aria-pressed': String(Boolean(app.heatMap)),
    hidden: !app.heat?.map,
    onclick: () => setHeatMap(!app.heatMap),
  }, 'Heat');

  const emiBtn = h('button', {
    type: 'button',
    class: 'btn small emi-toggle',
    title: 'Show magnetic field map on the PCB',
    'aria-label': 'Show magnetic field map on the PCB',
    'aria-pressed': String(Boolean(app.emiMap)),
    hidden: !(app.emi?.ready && app.emi?.grid && (app.emi?.lines || []).some((l) => !l.refused && Array.isArray(l.h))),
    onclick: () => setEmiMap(!app.emiMap),
  }, 'EMI');

  const controls = h('div', { class: 'view-controls' },
    h('div', { class: 'seg', role: 'group', 'aria-label': 'Copper layers' }, layerButtons),
    h('div', { class: 'view-map-buttons' }, heatBtn, emiBtn),
    h('div', { class: 'view-buttons' },
      flipBtn,
      h('button', { type: 'button', class: 'btn small icon-only', title: 'Zoom in', 'aria-label': 'Zoom in', onclick: () => zoomBy(1.25) }, icon('plus')),
      h('button', { type: 'button', class: 'btn small icon-only', title: 'Zoom out', 'aria-label': 'Zoom out', onclick: () => zoomBy(0.8) }, icon('minus')),
      h('button', { type: 'button', class: 'btn small icon-only', title: 'Show all (F)', 'aria-label': 'Show all', onclick: () => fit() }, icon('fit')),
      kicadBtn));

  root.replaceChildren(canvas, emptyEl, voltScale.el, heatScalesEl, controls);

  const heatStops = () => Array.from({ length: 8 }, (_, i) => cssVar(`--heat-${i}`).match(/[\d.]+/g).slice(0, 3).map(Number));

  const heatRgbAt = (stops, share) => {
    const clamped = Math.min(1, Math.max(0, share));
    const at = clamped * (stops.length - 1);
    const idx = Math.min(Math.floor(at), stops.length - 2);
    const t = at - idx;
    const a = stops[idx];
    const b = stops[idx + 1];
    return [
      Math.round(a[0] + (b[0] - a[0]) * t),
      Math.round(a[1] + (b[1] - a[1]) * t),
      Math.round(a[2] + (b[2] - a[2]) * t),
    ];
  };

  const ensureCopperData = (copper) => {
    if (copperCache.copper === copper && copperCache.theme === app.theme) return copperCache;
    const stops = heatStops();
    const tracks = [];
    const vias = [];
    let low = Infinity;
    let high = -Infinity;
    for (const net of copper?.nets || []) {
      for (const t of net.tracks || []) {
        tracks.push({ ...t, net: net.net });
        if (t.density < low) low = t.density;
        if (t.density > high) high = t.density;
      }
      for (const v of net.vias || []) {
        vias.push({ ...v, net: net.net });
        if (v.density < low) low = v.density;
        if (v.density > high) high = v.density;
      }
    }
    if (!Number.isFinite(low)) {
      low = 0;
      high = 0;
    }
    const span = (high - low) || 1;
    for (const item of tracks) {
      const [r, g, b] = heatRgbAt(stops, high === low ? (high > 0 ? 1 : 0) : (item.density - low) / span);
      item.color = `rgb(${r}, ${g}, ${b})`;
    }
    for (const item of vias) {
      const [r, g, b] = heatRgbAt(stops, high === low ? (high > 0 ? 1 : 0) : (item.density - low) / span);
      item.color = `rgb(${r}, ${g}, ${b})`;
    }
    copperCache = { copper, theme: app.theme, stops, low, high, tracks, vias };
    return copperCache;
  };

  const copperViaVisible = (v) => layerMode === 'both' || !v.layers?.length || v.layers.some((l) => layerVisible(l));

  const copperViaRadius = (v) => {
    if (activeBoard?.vias) {
      const hit = activeBoard.vias.find((bv) => Math.hypot(bv[1] - v.x, bv[2] - v.y) <= 0.05);
      if (hit) return hit[3] / 2;
    }
    return v.drill / 2 + 0.15;
  };

  const heatLayer = () => {
    const layers = app.heat?.map?.layers;
    if (!layers?.length) return null;
    if (layerMode === 'front') return layers[0];
    if (layerMode === 'back') return layers.at(-1);
    const topName = activeBoard ? layerOrder().at(-1) : 'F.Cu';
    return layers.find((l) => l.name === topName) || layers[0];
  };

  const ensureHeatCanvas = (map, layer) => {
    if (heatCache.map === map && heatCache.layer === layer.name && heatCache.theme === app.theme) return;
    heatCache = { map, layer: layer.name, theme: app.theme };
    heatCanvas.width = map.nx;
    heatCanvas.height = map.ny;
    const stops = heatStops();
    const span = (map.high - map.low) || 1;
    const img = hctx.createImageData(map.nx, map.ny);
    const data = img.data;
    const values = layer.values || [];
    for (let i = 0; i < map.nx * map.ny; i++) {
      const v = values[i];
      if (v === null || v === undefined) continue;
      const [r, g, b] = heatRgbAt(stops, (v - map.low) / span);
      const o = i * 4;
      data[o] = r;
      data[o + 1] = g;
      data[o + 2] = b;
      data[o + 3] = 255;
    }
    hctx.putImageData(img, 0, 0);
  };

  const heatTextAt = (lx, ly) => {
    const map = app.heat?.map;
    if (!app.heatMap || !map) return '';
    const layer = heatLayer();
    if (!layer) return '';
    const [mx, my] = localToMm(lx, ly);
    const ix = Math.floor((mx - map.x) / map.cell);
    const iy = Math.floor((my - map.y) / map.cell);
    if (ix < 0 || iy < 0 || ix >= map.nx || iy >= map.ny) return '';
    const v = layer.values[iy * map.nx + ix];
    if (v === null || v === undefined) return '';
    return `${v.toFixed(1)} °C, ${layer.name}`;
  };

  const copperTextAt = (lx, ly) => {
    const copper = app.heat?.copper;
    if (!app.heatMap || !copper) return '';
    const info = ensureCopperData(copper);
    if (!info.tracks.length && !info.vias.length) return '';
    const [mx, my] = localToMm(lx, ly);
    const minPxMm = 5 / cam.scale;
    let best = null;
    let bestD = Infinity;
    for (const v of info.vias) {
      if (!copperViaVisible(v)) continue;
      const r = Math.max(copperViaRadius(v), minPxMm);
      const d = Math.hypot(mx - v.x, my - v.y);
      if (d <= r && d < bestD) {
        bestD = d;
        best = v;
      }
    }
    if (!best) {
      for (const t of info.tracks) {
        if (!layerVisible(t.layer)) continue;
        const tol = Math.max(t.width / 2 + 0.15, minPxMm);
        const d = distToSegment(mx, my, t.ax, t.ay, t.bx, t.by);
        if (d <= tol && d < bestD) {
          bestD = d;
          best = t;
        }
      }
    }
    if (!best) return '';
    return `${best.net}: ${fmt(best.current, 'A', 3)}, ${fmt(best.density < 0.001 ? 0 : best.density, '', 3)} A/mm², ${fmt(best.loss, 'W', 3)}`;
  };

  const activeEmiLine = () => {
    const emi = app.emi;
    if (!emi?.ready || !emi.grid || !Array.isArray(emi.lines)) return null;
    const idx = app.emiLine;
    if (idx === null || idx < 0 || idx >= emi.lines.length) return null;
    const line = emi.lines[idx];
    if (!line || line.refused || !Array.isArray(line.h)) return null;
    const changeList = emi.change && !emi.change.refused ? emi.change.lines : null;
    const changeLine = Array.isArray(changeList)
      ? (changeList.find((c) => c.harmonic === line.harmonic && Math.abs((c.freq ?? 0) - (line.freq ?? 0)) <= 1e-6 * Math.max(1, line.freq ?? 0))
        || changeList.find((c) => c.harmonic === line.harmonic)
        || changeList[idx]
        || null)
      : null;
    const isChange = app.emiView === 'change' && hasEmiChange(emi) && Array.isArray(changeLine?.map);
    return { index: idx, line, changeLine, isChange, grid: emi.grid };
  };

  const parseCssRgb = (name) => cssVar(name).match(/[\d.]+/g).slice(0, 3).map(Number);

  const ensureEmiCanvas = (info) => {
    if (emiCacheOwner !== app.emi || emiCacheTheme !== app.theme) {
      emiCanvases.clear();
      emiCacheOwner = app.emi;
      emiCacheTheme = app.theme;
    }
    const key = `${info.index}|${info.isChange ? 'c' : 'n'}|${app.theme}`;
    if (emiCanvases.has(key)) return emiCanvases.get(key);
    const { nx, ny } = info.grid;
    const off = document.createElement('canvas');
    off.width = nx;
    off.height = ny;
    const octx = off.getContext('2d');
    const img = octx.createImageData(nx, ny);
    const data = img.data;
    let low = 0;
    let high = 0;
    if (info.isChange) {
      low = -20;
      high = 20;
      const blue = parseCssRgb('--v-low');
      const mid = parseCssRgb('--panel');
      const red = parseCssRgb('--v-max');
      const rows = info.changeLine.map || [];
      for (let iy = 0; iy < ny; iy++) {
        const row = rows[iy] || [];
        for (let ix = 0; ix < nx; ix++) {
          const d = row[ix];
          if (typeof d !== 'number' || !Number.isFinite(d)) continue;
          const t = clamp(Math.abs(d) / 20, 0, 1);
          const target = d < 0 ? blue : red;
          const o = (iy * nx + ix) * 4;
          data[o] = Math.round(mid[0] + (target[0] - mid[0]) * t);
          data[o + 1] = Math.round(mid[1] + (target[1] - mid[1]) * t);
          data[o + 2] = Math.round(mid[2] + (target[2] - mid[2]) * t);
          data[o + 3] = Math.round(90 + 165 * t);
        }
      }
    } else {
      const rows = info.line.h || [];
      let peakH = typeof info.line.peak === 'number' && info.line.peak > 0 ? info.line.peak : 0;
      if (peakH <= 0) {
        for (let iy = 0; iy < ny; iy++) {
          const row = rows[iy] || [];
          for (let ix = 0; ix < nx; ix++) {
            const v = row[ix];
            if (typeof v === 'number' && v > peakH) peakH = v;
          }
        }
      }
      high = peakH > 0 ? hToDbua(peakH) : 0;
      low = high - 40;
      const stops = heatStops();
      for (let iy = 0; iy < ny; iy++) {
        const row = rows[iy] || [];
        for (let ix = 0; ix < nx; ix++) {
          const v = row[ix];
          if (typeof v !== 'number' || !Number.isFinite(v) || v <= 0) continue;
          const db = hToDbua(v);
          if (db < low) continue;
          const [r, g, b] = heatRgbAt(stops, (db - low) / 40);
          const o = (iy * nx + ix) * 4;
          data[o] = r;
          data[o + 1] = g;
          data[o + 2] = b;
          data[o + 3] = 255;
        }
      }
    }
    octx.putImageData(img, 0, 0);
    const entry = { canvas: off, grid: info.grid, low, high, isChange: info.isChange };
    emiCanvases.set(key, entry);
    return entry;
  };

  const emiTextAt = (lx, ly) => {
    if (!app.emiMap) return '';
    const info = activeEmiLine();
    if (!info) return '';
    const [mx, my] = localToMm(lx, ly);
    const { nx, ny, x0, y0, dx, dy } = info.grid;
    const ix = Math.round((mx - x0) / dx);
    const iy = Math.round((my - y0) / dy);
    if (ix < 0 || iy < 0 || ix >= nx || iy >= ny) return '';
    if (info.isChange) {
      const d = info.changeLine.map[iy]?.[ix];
      return typeof d === 'number' && Number.isFinite(d) ? fmtDbChange(d) : '';
    }
    const v = info.line.h[iy]?.[ix];
    return typeof v === 'number' && Number.isFinite(v) && v > 0 ? fmtField(v) : '';
  };

  const hideHeatTip = () => {
    heatTipEl.hidden = true;
    document.querySelector('.tip.view-tip:not(.heat-tip) .tip-heat')?.remove();
    document.querySelector('.tip.view-tip:not(.heat-tip) .tip-copper')?.remove();
    document.querySelector('.tip.view-tip:not(.heat-tip) .tip-emi')?.remove();
  };

  const showHeatTip = (hit, heatText, copperText, emiText, x, y) => {
    if (!heatText && !copperText && !emiText) {
      hideHeatTip();
      return;
    }
    if (hit) {
      heatTipEl.hidden = true;
      const tipEl = document.querySelector('.tip.view-tip:not(.heat-tip)');
      if (tipEl && !tipEl.hidden) {
        for (const [cls, text] of [['tip-heat', heatText], ['tip-copper', copperText], ['tip-emi', emiText]]) {
          let sub = tipEl.querySelector(`.${cls}`);
          if (!text) {
            sub?.remove();
            continue;
          }
          if (!sub) {
            sub = h('div', { class: `tip-sub ${cls}` });
            tipEl.append(sub);
          }
          sub.textContent = text;
        }
      }
      return;
    }
    if (!heatTipEl.isConnected) document.body.append(heatTipEl);
    heatTipEl.replaceChildren(...[heatText, copperText, emiText].filter(Boolean).map((text) => h('div', null, text)));
    heatTipEl.hidden = false;
    const w = heatTipEl.offsetWidth;
    const ht = heatTipEl.offsetHeight;
    let left = x + 12;
    let top = y + 12;
    if (left + w > innerWidth - 6) left = Math.max(6, x - w - 12);
    if (top + ht > innerHeight - 6) top = Math.max(6, y - ht - 12);
    heatTipEl.style.left = `${left}px`;
    heatTipEl.style.top = `${top}px`;
  };

  /** With a heat or field map on the board, the voltages stay away: two colour scales in one picture mislead. */
  const mapShown = () => Boolean((app.heatMap && (app.heat?.map || app.heat?.copper)) || (app.emiMap && activeEmiLine()));

  const updateVoltScale = () => {
    voltScale.update();
    if (mapShown() && (app.mode === 'V' || app.mode === 'dV')) voltScale.el.hidden = true;
  };

  const updateControls = () => {
    for (const b of layerButtons) b.setAttribute('aria-pressed', String(b.dataset.layer === layerMode));
    flipBtn.setAttribute('aria-pressed', String(flip));
    kicadBtn.hidden = !(app.link.status === 'on' && app.sel);
    const map = app.heat?.map;
    const copper = app.heat?.copper;
    heatBtn.hidden = !(map || copper);
    heatBtn.setAttribute('aria-pressed', String(Boolean(app.heatMap)));
    const showScale = Boolean(app.heatMap && map && activeBoard);
    heatScaleEl.hidden = !showScale;
    if (showScale) {
      heatLowEl.textContent = fmt(map.low, 'degC', 3);
      heatHighEl.textContent = fmt(map.high, 'degC', 3);
      heatStaleEl.hidden = !app.heat.stale;
    }
    const copperInfo = app.heatMap && copper && activeBoard ? ensureCopperData(copper) : null;
    const showCopperScale = Boolean(copperInfo && (copperInfo.tracks.length || copperInfo.vias.length));
    copperScaleEl.hidden = !showCopperScale;
    if (showCopperScale) {
      copperLowEl.textContent = `${fmt(copperInfo.low, '', 3)} A/mm²`;
      copperHighEl.textContent = `${fmt(copperInfo.high, '', 3)} A/mm²`;
      copperStaleEl.hidden = !app.heat.stale;
    }
    const emiInfo = activeEmiLine();
    emiBtn.hidden = !(app.emi?.ready && app.emi?.grid && (app.emi?.lines || []).some((l) => !l.refused && Array.isArray(l.h)));
    emiBtn.setAttribute('aria-pressed', String(Boolean(app.emiMap)));
    const showEmiScale = Boolean(app.emiMap && emiInfo && activeBoard);
    emiScaleEl.hidden = !showEmiScale;
    if (showEmiScale) {
      const cached = ensureEmiCanvas(emiInfo);
      const freqLabel = fmt(emiInfo.line.freq, 'Hz', 3);
      if (cached.isChange) {
        emiScaleNameEl.textContent = `${freqLabel}, change`;
        emiLowEl.textContent = '−20\u00a0dB';
        emiHighEl.textContent = '+20\u00a0dB';
        emiScaleBarEl.className = 'heat-scale-bar emi-change-bar';
      } else {
        const heightLabel = typeof app.emi.height === 'number' ? `, ${Number(app.emi.height.toPrecision(3))}\u00a0mm` : '';
        emiScaleNameEl.textContent = `${freqLabel}${heightLabel}`;
        emiLowEl.textContent = `${Math.round(cached.low).toString().replace('-', '−')}\u00a0dBµA/m`;
        emiHighEl.textContent = `${Math.round(cached.high).toString().replace('-', '−')}\u00a0dBµA/m`;
        emiScaleBarEl.className = 'heat-scale-bar';
      }
      emiStaleEl.hidden = !app.emi.stale;
    }
    updateVoltScale();
  };

  // ---- visibility and colour helpers ----------------------------------------------------------------------------------------------

  const layerVisible = (layer) => {
    if (layerMode === 'front') return layer !== 'B.Cu' && layer !== 'B.SilkS';
    if (layerMode === 'back') return layer !== 'F.Cu' && layer !== 'F.SilkS';
    return true;
  };

  const padVisible = (side) => {
    if (side === '*') return true;
    if (layerMode === 'front') return side !== 'B';
    if (layerMode === 'back') return side !== 'F';
    return true;
  };

  const layerOrder = () => {
    const layers = activeBoard.layers || ['F.Cu', 'B.Cu'];
    const inner = layers.filter((l) => l !== 'F.Cu' && l !== 'B.Cu');
    return layerMode === 'back' ? ['F.Cu', ...inner, 'B.Cu'] : ['B.Cu', ...inner, 'F.Cu'];
  };

  const baseCopperColor = (layer) => {
    if (layer === 'F.Cu') return cssVar('--copper-f');
    if (layer === 'B.Cu') return cssVar('--copper-b');
    return cssVar('--copper-in');
  };

  /** Return a function that gives the colour of the copper of a net on a layer. */
  const copperColors = () => {
    if (app.mode === 'I' || app.mode === 'P' || mapShown()) return () => cssVar('--v-none');
    const colors = activeBoard.nets.map((net) => {
      const volts = displayVoltage(net);
      return volts === undefined ? '' : netColor(net, volts);
    });
    return (netIdx, layer) => colors[netIdx] || baseCopperColor(layer);
  };

  // ---- camera and transforms ------------------------------------------------------------------------------------------------------

  const applyWorldTransform = (targetCtx, dpr) => {
    const ox = bbox[0];
    const oy = bbox[1];
    const bw = bbox[2] - bbox[0];
    targetCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
    targetCtx.translate(cam.tx, cam.ty);
    targetCtx.scale(cam.scale, cam.scale);
    if (flip) {
      targetCtx.translate(ox + bw, -oy);
      targetCtx.scale(-1, 1);
    } else {
      targetCtx.translate(-ox, -oy);
    }
  };

  const fit = () => {
    if (!activeBoard || !root.clientWidth || !root.clientHeight) return;
    const padMm = 3;
    const bw = Math.max(1, bbox[2] - bbox[0] + padMm * 2);
    const bh = Math.max(1, bbox[3] - bbox[1] + padMm * 2);
    const high = Math.max(1, root.clientHeight - SCALE_ROOM);
    const scale = clamp(Math.min(root.clientWidth / bw, high / bh), MIN_SCALE, MAX_SCALE);
    cam.scale = scale;
    cam.tx = (root.clientWidth - (bbox[2] - bbox[0]) * scale) / 2;
    cam.ty = (high - (bbox[3] - bbox[1]) * scale) / 2;
    cam.auto = true; // until the user moves the view, it follows the size of the window
    fitted = true;
    clearTimeout(settleTimer);
    render(true);
  };

  const zoomAt = (px, py, nextScale) => {
    const clamped = clamp(nextScale, MIN_SCALE, MAX_SCALE);
    const [wx, wy] = localToMm(px, py);
    cam.scale = clamped;
    const ox = bbox[0];
    const oy = bbox[1];
    const bw = bbox[2] - bbox[0];
    const mx = flip ? ox + bw - (wx - ox) : wx;
    cam.tx = px - (mx - ox) * clamped;
    cam.ty = py - (wy - oy) * clamped;
    cam.auto = false;
    render(false);
    scheduleSettle();
  };

  const zoomBy = (factor) => zoomAt(root.clientWidth / 2, root.clientHeight / 2, cam.scale * factor);

  const scheduleSettle = () => {
    clearTimeout(settleTimer);
    settleTimer = setTimeout(() => render(true), SETTLE_MS);
  };

  const revealPoint = (pt, force = false) => {
    if (!activeBoard || !pt || !root.clientWidth || !root.clientHeight) return;
    const [sx, sy] = mmToLocal(pt[0], pt[1]);
    const margin = 24;
    if (!force && sx >= margin && sx <= root.clientWidth - margin && sy >= margin && sy <= root.clientHeight - margin) return;
    const ox = bbox[0];
    const oy = bbox[1];
    const bw = bbox[2] - bbox[0];
    const mx = flip ? ox + bw - (pt[0] - ox) : pt[0];
    const targetTx = root.clientWidth / 2 - (mx - ox) * cam.scale;
    const targetTy = root.clientHeight / 2 - (pt[1] - oy) * cam.scale;
    cancelAnimationFrame(animFrame);
    cam.auto = false;
    if (reducedMotion()) {
      cam.tx = targetTx;
      cam.ty = targetTy;
      render(true);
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
      render(false);
      if (p < 1) animFrame = requestAnimationFrame(step);
      else render(true);
    };
    animFrame = requestAnimationFrame(step);
  };

  const revealIfOutside = (item) => {
    if (!activeBoard || !item) return;
    revealPoint(itemMmPoint(activeBoard, item));
  };

  // ---- drawing --------------------------------------------------------------------------------------------------------------------

  const strokePoly = (c, pts) => {
    if (pts.length < 4) return;
    c.beginPath();
    c.moveTo(pts[0], pts[1]);
    for (let i = 2; i < pts.length; i += 2) c.lineTo(pts[i], pts[i + 1]);
    c.stroke();
  };

  const fillPoly = (c, pts) => {
    if (pts.length < 6) return;
    c.beginPath();
    c.moveTo(pts[0], pts[1]);
    for (let i = 2; i < pts.length; i += 2) c.lineTo(pts[i], pts[i + 1]);
    c.closePath();
    c.fill();
  };

  const drawStatic = (w, ht, dpr) => {
    staticCanvas.width = Math.max(1, Math.round(w * dpr));
    staticCanvas.height = Math.max(1, Math.round(ht * dpr));
    sctx.setTransform(1, 0, 0, 1, 0, 0);
    sctx.clearRect(0, 0, staticCanvas.width, staticCanvas.height);
    if (!activeBoard) return;

    applyWorldTransform(sctx, dpr);
    const selNet = selectedNetOf(app.sel);
    const selNetIdx = selNet ? activeBoard.nets.indexOf(selNet) : -1;
    const dimOther = selNetIdx >= 0;
    const marker = cssVar('--marker');
    const hole = cssVar('--hole');
    const order = layerOrder();
    const colorOf = copperColors();

    // 1. Board area inside edges
    sctx.fillStyle = cssVar('--board');
    if (edgeLoops.length) {
      sctx.beginPath();
      for (const loop of edgeLoops) {
        sctx.moveTo(loop[0][0], loop[0][1]);
        for (let i = 1; i < loop.length; i++) sctx.lineTo(loop[i][0], loop[i][1]);
        sctx.closePath();
      }
      sctx.fill('evenodd');
    } else {
      sctx.fillRect(bbox[0], bbox[1], bbox[2] - bbox[0], bbox[3] - bbox[1]);
    }

    // 2. Zones (lower layers first, 35% opacity)
    for (const layer of order) {
      if (!layerVisible(layer)) continue;
      for (const z of activeBoard.zones) {
        if (z[0] !== layer) continue;
        const isSel = dimOther && z[1] === selNetIdx;
        sctx.globalAlpha = dimOther && !isSel ? 0.14 : isSel ? 0.5 : 0.35;
        sctx.fillStyle = colorOf(z[1], layer);
        fillPoly(sctx, z[2]);
      }
    }
    sctx.globalAlpha = 1;

    // 3. Tracks and arcs (round caps). Selected net gets a wide marker halo first.
    sctx.lineCap = 'round';
    sctx.lineJoin = 'round';
    if (dimOther) {
      sctx.strokeStyle = marker;
      sctx.globalAlpha = 0.85;
      for (const t of activeBoard.tracks) {
        if (t[1] !== selNetIdx || !layerVisible(t[0])) continue;
        sctx.lineWidth = t[2] + Math.max(0.5, 4 / cam.scale);
        sctx.beginPath();
        sctx.moveTo(t[3], t[4]);
        sctx.lineTo(t[5], t[6]);
        sctx.stroke();
      }
      for (const a of activeBoard.arcs) {
        if (a[1] !== selNetIdx || !layerVisible(a[0])) continue;
        sctx.lineWidth = a[2] + Math.max(0.5, 4 / cam.scale);
        strokePoly(sctx, a[3]);
      }
      sctx.globalAlpha = 1;
    }

    for (const layer of order) {
      if (!layerVisible(layer)) continue;
      for (const t of activeBoard.tracks) {
        if (t[0] !== layer) continue;
        sctx.globalAlpha = dimOther && t[1] !== selNetIdx ? 0.35 : 1;
        sctx.strokeStyle = colorOf(t[1], layer);
        sctx.lineWidth = Math.max(t[2], 1 / cam.scale);
        sctx.beginPath();
        sctx.moveTo(t[3], t[4]);
        sctx.lineTo(t[5], t[6]);
        sctx.stroke();
      }
      for (const a of activeBoard.arcs) {
        if (a[0] !== layer) continue;
        sctx.globalAlpha = dimOther && a[1] !== selNetIdx ? 0.35 : 1;
        sctx.strokeStyle = colorOf(a[1], layer);
        sctx.lineWidth = Math.max(a[2], 1 / cam.scale);
        strokePoly(sctx, a[3]);
      }
    }
    sctx.globalAlpha = 1;

    // 3b. Heat map (under pads and references so parts stay readable)
    if (app.heatMap && app.heat?.map) {
      const layer = heatLayer();
      if (layer) {
        ensureHeatCanvas(app.heat.map, layer);
        sctx.save();
        sctx.globalAlpha = 0.75;
        sctx.drawImage(heatCanvas, app.heat.map.x, app.heat.map.y, app.heat.map.nx * app.heat.map.cell, app.heat.map.ny * app.heat.map.cell);
        sctx.restore();
      }
    }

    // 3b2. EMI magnetic field map (off-screen canvas cached per line)
    if (app.emiMap) {
      const emiInfo = activeEmiLine();
      if (emiInfo) {
        const cached = ensureEmiCanvas(emiInfo);
        const { nx, ny, x0, y0, dx, dy } = cached.grid;
        sctx.save();
        sctx.globalAlpha = 0.75;
        sctx.drawImage(cached.canvas, x0 - dx / 2, y0 - dy / 2, nx * dx, ny * dy);
        sctx.restore();
      }
    }

    // 3c. Copper current density tracks on the active layer
    const copperOverlay = app.heatMap && app.heat?.copper ? ensureCopperData(app.heat.copper) : null;
    if (copperOverlay && copperOverlay.tracks.length) {
      sctx.save();
      sctx.lineCap = 'round';
      sctx.lineJoin = 'round';
      const drawn = copperOverlay.tracks.filter((t) => layerVisible(t.layer)).sort((a, b) => order.indexOf(a.layer) - order.indexOf(b.layer));
      for (const t of drawn) {
        sctx.strokeStyle = t.color;
        sctx.lineWidth = Math.max(t.width, 1.5 / cam.scale);
        sctx.beginPath();
        sctx.moveTo(t.ax, t.ay);
        sctx.lineTo(t.bx, t.by);
        sctx.stroke();
      }
      sctx.restore();
    }

    // Selected net halo under pads and vias
    if (dimOther) {
      sctx.fillStyle = marker;
      sctx.globalAlpha = 0.85;
      const halo = Math.max(0.45, 3.5 / cam.scale);
      for (const p of activeBoard.pads) {
        if (p.net !== selNetIdx || !padVisible(p.side)) continue;
        sctx.save();
        sctx.translate(p.x, p.y);
        sctx.rotate((-p.rot * Math.PI) / 180);
        tracePadShape(sctx, { ...p, w: p.w + halo * 2, h: p.h + halo * 2 });
        sctx.fill();
        sctx.restore();
      }
      for (const v of activeBoard.vias) {
        if (v[0] !== selNetIdx) continue;
        sctx.beginPath();
        sctx.arc(v[1], v[2], v[3] / 2 + halo, 0, Math.PI * 2);
        sctx.fill();
      }
      sctx.globalAlpha = 1;
    }

    // 4. Pads (single-layer pads in layer order, through pads on top)
    const padLayer = (side) => (side === 'F' ? 'F.Cu' : side === 'B' ? 'B.Cu' : 'In1.Cu');
    for (const p of activeBoard.pads) {
      if (!padVisible(p.side)) continue;
      sctx.globalAlpha = dimOther && p.net !== selNetIdx ? 0.35 : 1;
      sctx.fillStyle = colorOf(p.net, padLayer(p.side));
      sctx.save();
      sctx.translate(p.x, p.y);
      sctx.rotate((-p.rot * Math.PI) / 180);
      tracePadShape(sctx, p);
      sctx.fill();
      sctx.restore();
    }
    sctx.globalAlpha = 1;

    // 5. Holes in pads
    sctx.fillStyle = hole;
    for (const p of activeBoard.pads) {
      if (!p.drill?.length || !padVisible(p.side)) continue;
      sctx.save();
      sctx.translate(p.x, p.y);
      sctx.rotate((-p.rot * Math.PI) / 180);
      traceDrillHole(sctx, p);
      sctx.restore();
    }

    // 6. Vias
    for (const v of activeBoard.vias) {
      sctx.globalAlpha = dimOther && v[0] !== selNetIdx ? 0.35 : 1;
      sctx.fillStyle = colorOf(v[0], 'In1.Cu');
      sctx.beginPath();
      sctx.arc(v[1], v[2], v[3] / 2, 0, Math.PI * 2);
      sctx.fill();
      if (v[4] > 0) {
        sctx.globalAlpha = 1;
        sctx.fillStyle = hole;
        sctx.beginPath();
        sctx.arc(v[1], v[2], v[4] / 2, 0, Math.PI * 2);
        sctx.fill();
      }
    }
    if (copperOverlay && copperOverlay.vias.length) {
      for (const v of copperOverlay.vias) {
        if (!copperViaVisible(v)) continue;
        const r = Math.max(copperViaRadius(v), 2.5 / cam.scale);
        sctx.globalAlpha = 1;
        sctx.fillStyle = v.color;
        sctx.beginPath();
        sctx.arc(v.x, v.y, r, 0, Math.PI * 2);
        sctx.fill();
        if (v.drill > 0) {
          sctx.fillStyle = hole;
          sctx.beginPath();
          sctx.arc(v.x, v.y, v.drill / 2, 0, Math.PI * 2);
          sctx.fill();
        }
      }
    }
    sctx.globalAlpha = 1;

    // 7. Silkscreen
    sctx.strokeStyle = cssVar('--silk');
    for (const s of activeBoard.silk) {
      if (!layerVisible(s[0])) continue;
      sctx.lineWidth = Math.max(s[1] || 0.12, 0.8 / cam.scale);
      strokePoly(sctx, s[2]);
    }

    // 8. Board edges
    sctx.strokeStyle = cssVar('--edge');
    sctx.lineWidth = Math.max(0.15, 1 / cam.scale);
    for (const e of activeBoard.edges) {
      if (e.length < 2) continue;
      sctx.beginPath();
      sctx.moveTo(e[0][0], e[0][1]);
      for (let i = 1; i < e.length; i++) sctx.lineTo(e[i][0], e[i][1]);
      sctx.stroke();
    }

    // 9. Power of the parts
    if (app.mode === 'P') {
      const { map: powers, max } = partPowers();
      sctx.globalAlpha = 0.58;
      for (const fp of activeBoard.footprints) {
        if (!powers.has(fp.ref)) continue;
        const [x1, y1, x2, y2] = fp.box;
        sctx.fillStyle = mixRgb(cssVar('--warn-weak'), cssVar('--bad-weak'), Math.sqrt(Math.abs(powers.get(fp.ref)) / max));
        sctx.fillRect(x1, y1, x2 - x1, y2 - y1);
      }
      sctx.globalAlpha = 1;
    }

    // 10. Footprint references (screen-space so flipped board text stays readable)
    sctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    refBoxes = [];
    const refPx = clamp(cam.scale * 1.1, 0, 12);
    if (refPx >= 7) {
      sctx.font = `500 ${refPx.toFixed(1)}px ${getComputedStyle(root).fontFamily}`;
      sctx.textAlign = 'center';
      sctx.textBaseline = 'middle';
      sctx.lineJoin = 'round';
      sctx.lineWidth = 3;
      sctx.strokeStyle = cssVar('--board');
      sctx.fillStyle = cssVar('--ink');
      for (const fp of activeBoard.footprints) {
        if (!fp.ref || !padVisible(fp.side)) continue;
        const [sx, sy] = middleOf(fp);
        const half = sctx.measureText(fp.ref).width / 2;
        refBoxes.push({ ref: fp.ref, x1: sx - half, y1: sy - refPx / 2, x2: sx + half, y2: sy + refPx / 2 });
        sctx.strokeText(fp.ref, sx, sy);
        sctx.fillText(fp.ref, sx, sy);
      }
    }
    if (app.mode === 'P') chips = place(powerChips());
    else chips = app.mode === 'I' || mapShown() ? [] : place(voltageChips());

    cacheCam = { ...cam };
    cacheKey = currentCacheKey(w, ht, dpr);
  };

  const currentCacheKey = (w, ht, dpr) => [
    activeBoard?.file || '', w, ht, dpr, layerMode, flip, app.mode, app.minus,
    app.op?.rev ?? -1, app.theme, selectedNetOf(app.sel),
    app.heatMap ? heatVersion : 0, app.heat?.stale ? 's' : '',
    app.emiMap ? emiVersion : 0, app.emi?.stale ? 'es' : '', app.emiLine ?? '', app.emiView,
  ].join('|');

  // ---- values on the picture ------------------------------------------------------------------------------------------------------

  const middleOf = (fp) => mmToLocal((fp.box[0] + fp.box[2]) / 2, (fp.box[1] + fp.box[3]) / 2);

  /** The four places beside a box with the middle x, y and the half sizes hw, hh. */
  const beside = (x, y, hw, hh, width) => [
    [x, y + hh + CHIP_HIGH / 2 + 3], [x, y - hh - CHIP_HIGH / 2 - 3], [x + hw + width / 2 + 3, y], [x - hw - width / 2 - 3, y],
  ];

  const besidePad = (p, width) => {
    const turned = Math.abs(Math.sin((p.rot * Math.PI) / 180)) > 0.7;
    return beside(...mmToLocal(p.x, p.y), ((turned ? p.h : p.w) / 2) * cam.scale, ((turned ? p.w : p.h) / 2) * cam.scale, width);
  };

  /** What a chip would cover: references, pads and tracks. own(net, ref) is true for copper that belongs to the value. */
  const costOf = (box, own) => {
    let cost = refBoxes.some((r) => rectsOverlap(box, r)) ? CHIP_COST : 0;
    for (let i = 0; i < 21 && cost < CHIP_COST; i++) {
      const [x, y] = localToMm(box.x1 + ((box.x2 - box.x1) * (i % 7)) / 6, box.y1 + (CHIP_HIGH * Math.floor(i / 7)) / 2);
      const cell = cellKey(Math.floor(x / CELL_MM), Math.floor(y / CELL_MM));
      for (const n of index.pads.get(cell) || []) {
        const p = activeBoard.pads[n];
        if (padVisible(p.side) && padContains(p, x, y, 0)) cost += own(p.net, p.ref) ? 0.1 : 2;
      }
      for (const n of index.tracks.get(cell) || []) {
        const [layer, net, width, x1, y1, x2, y2] = activeBoard.tracks[n];
        if (!own(net) && layerVisible(layer) && distToSegment(x, y, x1, y1, x2, y2) < width / 2) cost += 1;
      }
    }
    return cost;
  };

  /** Find the best place for each value. wanted: { text, color, own, spots }, spots(width) gives the places to try. */
  const place = (wanted) => {
    const view = root.getBoundingClientRect();
    const taken = [voltScale.el, ...controls.children].filter((el) => el.offsetParent).map((el) => {
      const r = el.getBoundingClientRect();
      return { x1: r.left - view.left, y1: r.top - view.top, x2: r.right - view.left, y2: r.bottom - view.top };
    });
    ctx.font = `500 11px ${getComputedStyle(root).fontFamily}`;
    const placed = [];
    for (const { text, color, own, spots } of wanted) {
      const width = ctx.measureText(text).width + (color ? 12 : 10);
      let best = null;
      let least = CHIP_COST;
      for (const [x, y] of spots(width)) {
        const box = { x1: x - width / 2, y1: y - CHIP_HIGH / 2, x2: x + width / 2, y2: y + CHIP_HIGH / 2 };
        if (box.x1 < 2 || box.y1 < 2 || box.x2 > view.width - 2 || box.y2 > view.height - 2 || taken.some((r) => rectsOverlap(box, r, 2))) continue;
        const cost = costOf(box, own);
        if (cost >= least) continue;
        least = cost;
        best = { box, at: localToMm(x, y) };
        if (!cost) break;
      }
      if (!best) continue;
      taken.push(best.box);
      placed.push({ text, color, width, at: best.at });
    }
    return placed;
  };

  /** One voltage for each net: on a track, else beside a pad. Nets with few places come first. */
  const voltageChips = () => {
    if (cam.scale < 4) return [];
    const wanted = [];
    for (const [n, net] of activeBoard.nets.entries()) {
      const volts = net && net !== app.state?.ground ? displayVoltage(net) : null;
      if (volts === undefined || volts === null) continue; // the colour says that a net is floating
      const pads = (index.netPads.get(n) || []).filter((p) => padVisible(p.side));
      const tracks = (index.netTracks.get(n) || []).filter((t) => layerVisible(t[0]));
      const spots = (width) => {
        const lines = tracks.map((t) => [...mmToLocal(t[3], t[4]), ...mmToLocal(t[5], t[6])])
          .map(([x1, y1, x2, y2]) => ({ x1, y1, x2, y2, length: Math.hypot(x2 - x1, y2 - y1) })).filter((l) => l.length > 24).sort((a, b) => b.length - a.length);
        return [
          ...lines.flatMap(({ x1, y1, x2, y2 }) => [0.5, 0.3, 0.7].map((k) => [x1 + (x2 - x1) * k, y1 + (y2 - y1) * k])),
          ...pads.flatMap((p) => besidePad(p, width)), ...pads.map((p) => mmToLocal(p.x, p.y)),
        ];
      };
      wanted.push({ text: fmtVolts(volts, 3), color: netColor(net, volts), own: (other) => other === n, spots, room: pads.length + tracks.length });
    }
    return wanted.sort((a, b) => a.room - b.room);
  };

  const powerChips = () => {
    const { map: powers } = partPowers();
    if (cam.scale < 2) return [];
    return activeBoard.footprints.filter((fp) => powers.has(fp.ref) && padVisible(fp.side)).map((fp) => ({
      text: fmt(powers.get(fp.ref), 'W', 3), color: cssVar('--warn'), own: (net, ref) => !ref || ref === fp.ref, // the tracks say nothing here
      spots: (width) => {
        const ref = refBoxes.find((r) => r.ref === fp.ref);
        return ref ? beside((ref.x1 + ref.x2) / 2, (ref.y1 + ref.y2) / 2, (ref.x2 - ref.x1) / 2, (ref.y2 - ref.y1) / 2, width) : [middleOf(fp)];
      },
    }));
  };

  const currentChips = (ref) => activeBoard.pads.filter((p) => p.ref === ref && padVisible(p.side)).map((p) => ({ pad: p, amps: currentOf(`${ref}.${p.num}`) }))
    .filter(({ amps }) => Math.abs(amps) >= MIN_CURRENT)
    .map(({ pad, amps }) => ({ text: `${fmt(Math.abs(amps), 'A', 3)} ${amps >= 0 ? 'in' : 'out'}`, color: '', own: (net, other) => net === pad.net || other === ref, spots: (width) => besidePad(pad, width) }));

  const drawOverlay = (w, ht, dpr) => {
    if (!activeBoard) return;
    const marker = cssVar('--marker');
    const markerEdge = cssVar('--marker-edge');
    const paper = cssVar('--paper');
    const raised = cssVar('--raised');
    const ink = cssVar('--ink');
    const line = cssVar('--line');
    const font = getComputedStyle(root).fontFamily;

    applyWorldTransform(ctx, dpr);

    // Hover net thin halo
    const hoverNet = selectedNetOf(app.hover);
    const selNet = selectedNetOf(app.sel);
    if (hoverNet && hoverNet !== selNet) {
      const hIdx = activeBoard.nets.indexOf(hoverNet);
      if (hIdx >= 0) {
        ctx.strokeStyle = marker;
        ctx.lineCap = 'round';
        ctx.lineJoin = 'round';
        ctx.globalAlpha = 0.55;
        for (const t of activeBoard.tracks) {
          if (t[1] !== hIdx || !layerVisible(t[0])) continue;
          ctx.lineWidth = t[2] + Math.max(0.25, 2 / cam.scale);
          ctx.beginPath();
          ctx.moveTo(t[3], t[4]);
          ctx.lineTo(t[5], t[6]);
          ctx.stroke();
        }
        ctx.globalAlpha = 1;
      }
    }

    // Problem outlines & selected part outline
    const probs = buildProblems();
    const selRef = app.sel?.kind === 'part' ? app.sel.ref : '';
    for (const fp of activeBoard.footprints) {
      const [x1, y1, x2, y2] = fp.box;
      const lvl = worstLevel(probs.parts.get(fp.ref));
      if (lvl) {
        ctx.strokeStyle = cssVar(lvl === 'error' ? '--bad' : '--warn');
        ctx.lineWidth = Math.max(0.25, 1.5 / cam.scale);
        ctx.strokeRect(x1, y1, x2 - x1, y2 - y1);
      }
      if (selRef && fp.ref === selRef) {
        ctx.strokeStyle = markerEdge;
        ctx.lineWidth = Math.max(0.55, 3.5 / cam.scale);
        ctx.strokeRect(x1, y1, x2 - x1, y2 - y1);
        ctx.strokeStyle = marker;
        ctx.lineWidth = Math.max(0.32, 2 / cam.scale);
        ctx.strokeRect(x1, y1, x2 - x1, y2 - y1);
      }
    }

    // Pixels of the view for the EMI loop, gap marks, dots and chips
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    // EMI selected loop path: the main way with a marker halo, the spread in a plane or a zone as thin lines
    const loop = app.emi?.ready && app.emiLoop !== null ? app.emi.loops?.[app.emiLoop] : null;
    if (loop?.path?.length) {
      ctx.save();
      ctx.lineCap = 'round';
      ctx.lineJoin = 'round';
      for (const seg of [...loop.path].reverse()) { // the largest share on top
        if (!seg || seg.length < 4) continue;
        const [sx1, sy1] = mmToLocal(seg[0], seg[1]);
        const [sx2, sy2] = mmToLocal(seg[2], seg[3]);
        const share = typeof seg[4] === 'number' && Number.isFinite(seg[4]) ? clamp(seg[4], 0, 1) : 0.5;
        const main = share >= 0.3;
        const lw = main ? 2 + 3 * share : 1;
        if (main) {
          ctx.strokeStyle = marker;
          ctx.globalAlpha = 0.85;
          ctx.lineWidth = lw + 4;
          ctx.beginPath();
          ctx.moveTo(sx1, sy1);
          ctx.lineTo(sx2, sy2);
          ctx.stroke();
        }
        ctx.strokeStyle = cssVar('--marker-ink');
        ctx.globalAlpha = main ? 1 : clamp(2.5 * share, 0.2, 0.7);
        ctx.lineWidth = lw;
        ctx.beginPath();
        ctx.moveTo(sx1, sy1);
        ctx.lineTo(sx2, sy2);
        ctx.stroke();
      }
      ctx.restore();
    }

    // EMI gap crossing marks while the EMI tab is open
    if (app.tab === 'emi' && app.emi?.ready && Array.isArray(app.emi.gaps) && app.emi.gaps.length) {
      ctx.save();
      for (const gap of app.emi.gaps) {
        if (typeof gap?.x !== 'number' || typeof gap?.y !== 'number') continue;
        const [gx, gy] = mmToLocal(gap.x, gap.y);
        ctx.strokeStyle = paper;
        ctx.lineWidth = 4;
        ctx.beginPath();
        ctx.arc(gx, gy, 6, 0, Math.PI * 2);
        ctx.stroke();
        ctx.strokeStyle = cssVar('--bad');
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.arc(gx, gy, 6, 0, Math.PI * 2);
        ctx.stroke();
      }
      ctx.restore();
    }

    // Trace dots
    const { nets: tNets, pins: tPins, parts: tParts } = parseTraces();
    const dotAt = (wx, wy, color) => {
      const [sx, sy] = mmToLocal(wx, wy);
      ctx.beginPath();
      ctx.arc(sx, sy, 5, 0, Math.PI * 2);
      ctx.fillStyle = color;
      ctx.fill();
      ctx.lineWidth = 1.5;
      ctx.strokeStyle = paper;
      ctx.stroke();
    };
    for (const [net, colors] of tNets) {
      const pt = itemMmPoint(activeBoard, { kind: 'net', net });
      if (pt) colors.forEach((c, i) => dotAt(pt[0] + i * (11 / cam.scale), pt[1], c));
    }
    for (const [id, colors] of tPins) {
      const dot = id.lastIndexOf('.');
      const pt = itemMmPoint(activeBoard, { kind: 'pin', ref: id.slice(0, dot), num: id.slice(dot + 1) });
      if (pt) colors.forEach((c, i) => dotAt(pt[0] + i * (11 / cam.scale), pt[1], c));
    }
    for (const [ref, colors] of tParts) {
      const fp = activeBoard.footprints.find((f) => f.ref === ref);
      if (fp) colors.forEach((c, i) => dotAt(fp.box[2] + i * (11 / cam.scale), fp.box[1], c));
    }

    // Chips
    if (app.mode === 'I') chips = place(currentChips(app.hover?.ref || app.sel?.ref || ''));
    ctx.font = `500 11px ${font}`;
    ctx.textAlign = 'left';
    ctx.textBaseline = 'middle';
    for (const chip of chips) {
      const { x1, y1 } = chipBox(chip);
      ctx.fillStyle = raised;
      ctx.fillRect(x1, y1, chip.width, CHIP_HIGH);
      ctx.strokeStyle = line;
      ctx.lineWidth = 1;
      ctx.strokeRect(x1 + 0.5, y1 + 0.5, chip.width - 1, CHIP_HIGH - 1);
      if (chip.color) {
        ctx.fillStyle = chip.color;
        ctx.fillRect(x1, y1, 3, CHIP_HIGH);
      }
      ctx.fillStyle = ink;
      ctx.fillText(chip.text, x1 + (chip.color ? 7 : 5), y1 + CHIP_HIGH / 2 + 0.5);
    }
  };

  const render = (rebuildStatic = false) => {
    const w = root.clientWidth;
    const ht = root.clientHeight;
    if (!w || !ht || !activeBoard) return;
    const dpr = window.devicePixelRatio || 1;
    const cw = Math.round(w * dpr);
    const ch = Math.round(ht * dpr);
    if (canvas.width !== cw || canvas.height !== ch) {
      canvas.width = cw;
      canvas.height = ch;
    }
    const wantKey = currentCacheKey(w, ht, dpr);
    if (rebuildStatic || cacheKey !== wantKey) drawStatic(w, ht, dpr);

    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, cw, ch);
    const scaleRatio = cam.scale / cacheCam.scale;
    const offX = (cam.tx - cacheCam.tx * scaleRatio) * dpr;
    const offY = (cam.ty - cacheCam.ty * scaleRatio) * dpr;
    ctx.drawImage(staticCanvas, offX, offY, staticCanvas.width * scaleRatio, staticCanvas.height * scaleRatio);
    drawOverlay(w, ht, dpr);
  };

  // ---- hit testing ----------------------------------------------------------------------------------------------------------------

  const hitAt = (sx, sy) => {
    if (!activeBoard || !index) return null;
    const [mx, my] = localToMm(sx, sy);
    const k = cellKey(Math.floor(mx / CELL_MM), Math.floor(my / CELL_MM));
    const minPxMm = 5 / cam.scale;

    // 1. Pads
    const padList = index.pads.get(k);
    if (padList) {
      for (const i of padList) {
        const p = activeBoard.pads[i];
        if (!padVisible(p.side)) continue;
        if (padContains(p, mx, my, Math.max(0.1, 2 / cam.scale))) {
          const net = p.net >= 0 ? activeBoard.nets[p.net] : '';
          if (app.mode === 'I' || app.mode === 'P' || !net) return { kind: 'pin', ref: p.ref, num: p.num, net };
          return { kind: 'net', net };
        }
      }
    }

    // 2. Vias
    const viaList = index.vias.get(k);
    if (viaList) {
      let best = null;
      let bestD = Infinity;
      for (const i of viaList) {
        const v = activeBoard.vias[i];
        const r = Math.max(v[3] / 2, minPxMm);
        const d = Math.hypot(mx - v[1], my - v[2]);
        if (d <= r && d < bestD && v[0] >= 0) {
          bestD = d;
          best = { kind: 'net', net: activeBoard.nets[v[0]] };
        }
      }
      if (best) return best;
    }

    // 3. Tracks and arcs
    let bestTrack = null;
    let bestTrackD = Infinity;
    const trackList = index.tracks.get(k);
    if (trackList) {
      for (const i of trackList) {
        const t = activeBoard.tracks[i];
        if (!layerVisible(t[0]) || t[1] < 0) continue;
        const tol = Math.max(t[2] / 2 + 0.15, minPxMm);
        const d = distToSegment(mx, my, t[3], t[4], t[5], t[6]);
        if (d <= tol && d < bestTrackD) {
          bestTrackD = d;
          bestTrack = { kind: 'net', net: activeBoard.nets[t[1]] };
        }
      }
    }
    const arcList = index.arcs.get(k);
    if (arcList) {
      for (const i of arcList) {
        const a = activeBoard.arcs[i];
        if (!layerVisible(a[0]) || a[1] < 0) continue;
        const tol = Math.max(a[2] / 2 + 0.15, minPxMm);
        const pts = a[3];
        for (let j = 0; j < pts.length - 2; j += 2) {
          const d = distToSegment(mx, my, pts[j], pts[j + 1], pts[j + 2], pts[j + 3]);
          if (d <= tol && d < bestTrackD) {
            bestTrackD = d;
            bestTrack = { kind: 'net', net: activeBoard.nets[a[1]] };
          }
        }
      }
    }
    if (bestTrack) return bestTrack;

    // 4. Zones (front layer first)
    const zoneList = index.zones.get(k);
    if (zoneList) {
      const order = layerOrder().reverse();
      for (const layer of order) {
        if (!layerVisible(layer)) continue;
        for (const i of zoneList) {
          const z = activeBoard.zones[i];
          if (z[0] !== layer || z[1] < 0) continue;
          if (pointInFlatPoly(mx, my, z[2])) return { kind: 'net', net: activeBoard.nets[z[1]] };
        }
      }
    }

    // 5. Footprint boxes (smallest box wins)
    const fpList = index.fps.get(k);
    if (fpList) {
      let bestFp = null;
      let bestArea = Infinity;
      for (const i of fpList) {
        const fp = activeBoard.footprints[i];
        if (!fp.ref) continue;
        const [x1, y1, x2, y2] = fp.box;
        if (mx >= x1 && mx <= x2 && my >= y1 && my <= y2) {
          const area = (x2 - x1) * (y2 - y1);
          if (area < bestArea) {
            bestArea = area;
            bestFp = { kind: 'part', ref: fp.ref };
          }
        }
      }
      if (bestFp) return bestFp;
    }

    return null;
  };

  // ---- board loading --------------------------------------------------------------------------------------------------------------

  const applyBoard = (board) => {
    activeBoard = board;
    if (!board) {
      emptyEl.hidden = false;
      canvas.hidden = true;
      controls.hidden = true;
      voltScale.el.hidden = true;
      heatScaleEl.hidden = true;
      copperScaleEl.hidden = true;
      emiScaleEl.hidden = true;
      return;
    }
    emptyEl.hidden = true;
    canvas.hidden = false;
    controls.hidden = false;
    bbox = board.bbox || [0, 0, 100, 100];
    edgeLoops = buildEdgeLoops(board.edges || []);
    index = buildSpatialIndex(board);
    cacheKey = '';
    updateControls();
    if (!fitted && root.clientWidth && root.clientHeight) fit();
    else render(true);
  };

  const ensureLoaded = async () => {
    if (loaded || root.hidden) return;
    loaded = true;
    try {
      applyBoard(await needBoard());
    } catch (error) {
      loaded = false;
      report(error);
    }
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
    if (!activeBoard) return;
    e.preventDefault();
    const [lx, ly] = localPos(e);
    const step = e.ctrlKey ? -e.deltaY * 0.01 : -e.deltaY * 0.002;
    zoomAt(lx, ly, cam.scale * Math.exp(clamp(step, -0.5, 0.5)));
  }, { passive: false });

  root.addEventListener('pointerdown', (e) => {
    if (!activeBoard || e.target.closest?.('.view-controls')) return;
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
    if (!activeBoard) return;
    const [lx, ly] = localPos(e);
    if (pointers.has(e.pointerId)) {
      pointers.set(e.pointerId, { x: lx, y: ly });
      if (pointers.size === 2) {
        const [a, b] = [...pointers.values()];
        const dist = Math.hypot(b.x - a.x, b.y - a.y) || 1;
        zoomAt((a.x + b.x) / 2, (a.y + b.y) / 2, cam.scale * (dist / pinchDist));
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
          render(false);
          scheduleSettle();
        }
        return;
      }
    }
    const hit = hitAt(lx, ly);
    hover(hit);
    tip.show(hit, e.clientX, e.clientY);
    showHeatTip(hit, heatTextAt(lx, ly), copperTextAt(lx, ly), emiTextAt(lx, ly), e.clientX, e.clientY);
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
      hideHeatTip();
    }
  });

  root.addEventListener('dblclick', (e) => {
    if (!activeBoard || e.target.closest?.('.view-controls')) return;
    const [lx, ly] = localPos(e);
    const hit = hitAt(lx, ly);
    if (hit && hit.ref && partOf(hit.ref)) openTab('parts', { ref: hit.ref });
  });

  root.addEventListener('contextmenu', (e) => {
    if (!activeBoard || e.target.closest?.('.view-controls')) return;
    e.preventDefault();
    const [lx, ly] = localPos(e);
    const hit = hitAt(lx, ly);
    if (!hit) return;
    if (hit.kind === 'net' && hit.net) netMenu(hit.net, e.clientX, e.clientY);
    else if (hit.kind === 'pin' && hit.net) netMenu(hit.net, e.clientX, e.clientY);
    else if (hit.kind === 'part' && hit.ref && partOf(hit.ref)) partMenu(hit.ref, e.clientX, e.clientY);
  });

  // ---- resize and events ----------------------------------------------------------------------------------------------------------

  const ro = new ResizeObserver(() => {
    const w = root.clientWidth;
    const ht = root.clientHeight;
    if (!w || !ht || !activeBoard) return;
    if (!fitted || !lastSize.w || !lastSize.h) {
      lastSize = { w, h: ht };
      if (!fitted || cam.auto) fit();
      else render(true);
      return;
    }
    if (cam.auto) {
      lastSize = { w, h: ht };
      fit();
      return;
    }
    const [cx, cy] = localToMm(lastSize.w / 2, lastSize.h / 2);
    const ox = bbox[0];
    const oy = bbox[1];
    const bw = bbox[2] - bbox[0];
    const mx = flip ? ox + bw - (cx - ox) : cx;
    cam.tx = w / 2 - (mx - ox) * cam.scale;
    cam.ty = ht / 2 - (cy - oy) * cam.scale;
    lastSize = { w, h: ht };
    render(true);
  });
  ro.observe(root);

  on('view', () => {
    tip.hide();
    hideHeatTip();
    if (app.view === 'pcb' || app.view === 'both') ensureLoaded();
  });
  on('board', (b) => {
    loaded = true;
    applyBoard(b);
  });
  on('heat', () => {
    heatVersion++;
    updateControls();
    if (activeBoard && !root.hidden) render(true);
  });
  on('emi', () => {
    emiVersion++;
    updateControls();
    if (activeBoard && !root.hidden) render(true);
  });
  on('tab', () => {
    if (activeBoard && !root.hidden) render(false);
  });
  on('board-focus', ({ x, y }) => {
    if (activeBoard && typeof x === 'number' && typeof y === 'number') revealPoint([x, y], true);
  });
  on('op', () => {
    updateVoltScale();
    tip.refresh();
    if (activeBoard && !root.hidden) render(true);
  });
  on('state', () => {
    tip.refresh();
    if (activeBoard && !root.hidden) render(true);
  });
  on('mode', () => {
    updateControls();
    tip.refresh();
    if (activeBoard && !root.hidden) render(true);
  });
  on('theme', () => {
    updateControls();
    if (activeBoard && !root.hidden) render(true);
  });
  on('traces', () => {
    if (activeBoard && !root.hidden) render(false);
  });
  on('hover', () => {
    if (activeBoard && !root.hidden) render(false);
  });
  on('link', updateControls);
  on('select', ({ item, source }) => {
    updateControls();
    if (activeBoard && !root.hidden) {
      render(true);
      if (source === 'link' || source === 'kicad' || source === 'click') revealIfOutside(item);
    }
  });
  on('kicad-select', (data) => {
    if (!activeBoard) return;
    if (data.nets?.length) revealIfOutside({ kind: 'net', net: data.nets[0] });
    else if (data.pads?.length) {
      const dot = data.pads[0].lastIndexOf('.');
      revealIfOutside({ kind: 'pin', ref: data.pads[0].slice(0, dot), num: data.pads[0].slice(dot + 1) });
    } else if (data.refs?.length) revealIfOutside({ kind: 'part', ref: data.refs[0] });
  });
  on('fit', () => {
    if (!root.hidden && activeBoard) fit();
  });

  if (app.view === 'pcb' || app.view === 'both') await ensureLoaded();
}
