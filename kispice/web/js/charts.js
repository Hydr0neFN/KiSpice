// Small SVG charts for the panels. Pure functions that return an SVG element.

import { fmt, h } from './core.js';

const FONT = { 'font-family': 'var(--text)', 'font-size': '11px' };

function emptySvg(width, height, label, message = 'No data') {
  return h('svg:svg', {
    class: 'chart',
    viewBox: `0 0 ${width} ${height}`,
    width,
    height,
    role: 'img',
    'aria-label': label,
    style: { ...FONT, 'max-width': '100%' },
  },
  h('svg:text', { x: width / 2, y: height / 2, 'text-anchor': 'middle', 'dominant-baseline': 'middle', fill: 'var(--ink-2)' }, message));
}

function quantile(sorted, q) {
  if (!sorted.length) return 0;
  const pos = (sorted.length - 1) * q;
  const lo = Math.floor(pos);
  const hi = Math.ceil(pos);
  return sorted[lo] + (sorted[hi] - sorted[lo]) * (pos - lo);
}

function calcStats(sorted) {
  const n = sorted.length;
  const mean = sorted.reduce((a, b) => a + b, 0) / n;
  const variance = sorted.reduce((a, b) => a + (b - mean) ** 2, 0) / n;
  return { mean, sigma: Math.sqrt(variance) };
}

function clamp(v, lo, hi) {
  return Math.max(lo, Math.min(hi, v));
}

/** Histogram with Freedman-Diaconis bins, mean/sigma markers and optional [low, high] limits. */
export function histogram(values, { unit = '', stats = null, limits = null, width = 320, height = 130 } = {}) {
  const clean = (values || []).filter((v) => typeof v === 'number' && Number.isFinite(v)).sort((a, b) => a - b);
  if (!clean.length) return emptySvg(width, height, 'Empty histogram');

  const computed = calcStats(clean);
  const mean = Number.isFinite(stats?.mean) ? stats.mean : computed.mean;
  const sigma = Number.isFinite(stats?.sigma) ? stats.sigma : computed.sigma;

  const dataMin = clean[0];
  const dataMax = clean[clean.length - 1];
  const iqr = quantile(clean, 0.75) - quantile(clean, 0.25);
  const spread = dataMax - dataMin;

  let binCount = 12;
  if (spread > 0 && iqr > 0) {
    const fdWidth = 2 * iqr * Math.cbrt(1 / clean.length);
    if (fdWidth > 0) binCount = clamp(Math.round(spread / fdWidth), 12, 30);
  }

  let lo = dataMin;
  let hi = dataMax;
  if (limits) {
    if (Number.isFinite(limits[0])) lo = Math.min(lo, limits[0]);
    if (Number.isFinite(limits[1])) hi = Math.max(hi, limits[1]);
  }
  if (hi <= lo) {
    const pad = Math.max(Math.abs(lo) * 0.05, 1e-6);
    lo -= pad;
    hi += pad;
  } else {
    const pad = (hi - lo) * 0.02;
    lo -= pad;
    hi += pad;
  }

  const bins = new Array(binCount).fill(0);
  const span = hi - lo;
  for (const v of clean) {
    const idx = clamp(Math.floor(((v - lo) / span) * binCount), 0, binCount - 1);
    bins[idx]++;
  }
  const maxCount = Math.max(1, ...bins);

  const ml = 8;
  const mr = 8;
  const mt = 14;
  const mb = 22;
  const pw = Math.max(10, width - ml - mr);
  const ph = Math.max(10, height - mt - mb);
  const sx = (v) => ml + ((v - lo) / span) * pw;
  const barW = pw / binCount;

  const label = `Histogram of ${clean.length} values, mean ${fmt(mean, unit, 3)}, sigma ${fmt(sigma, unit, 3)}`;
  const children = [
    h('svg:line', { x1: ml, y1: mt + ph, x2: ml + pw, y2: mt + ph, stroke: 'var(--line)', 'stroke-width': 1 }),
  ];

  for (let i = 0; i < binCount; i++) {
    if (!bins[i]) continue;
    const bh = (bins[i] / maxCount) * ph;
    children.push(h('svg:rect', {
      x: (ml + i * barW + 0.5).toFixed(2),
      y: (mt + ph - bh).toFixed(2),
      width: Math.max(1, barW - 1).toFixed(2),
      height: bh.toFixed(2),
      fill: 'var(--trace-1)',
      opacity: '0.82',
      rx: '1',
    }));
  }

  if (sigma > 0) {
    for (const edge of [mean - sigma, mean + sigma]) {
      if (edge < lo || edge > hi) continue;
      const x = sx(edge).toFixed(2);
      children.push(h('svg:line', {
        x1: x, y1: mt, x2: x, y2: mt + ph,
        stroke: 'var(--ink-2)', 'stroke-width': 1.2, 'stroke-dasharray': '2 3',
      }));
    }
  }

  if (mean >= lo && mean <= hi) {
    const mx = sx(mean).toFixed(2);
    children.push(h('svg:line', { x1: mx, y1: mt - 2, x2: mx, y2: mt + ph, stroke: 'var(--ink)', 'stroke-width': 1.5 }));
  }

  if (limits) {
    for (const lim of limits) {
      if (!Number.isFinite(lim)) continue;
      const lx = sx(lim).toFixed(2);
      children.push(h('svg:line', { x1: lx, y1: mt - 4, x2: lx, y2: mt + ph, stroke: 'var(--bad)', 'stroke-width': 1.6 }));
    }
  }

  const mid = (lo + hi) / 2;
  const ticks = [
    { x: ml, anchor: 'start', text: fmt(lo, unit, 3) },
    { x: ml + pw / 2, anchor: 'middle', text: fmt(mid, unit, 3) },
    { x: ml + pw, anchor: 'end', text: fmt(hi, unit, 3) },
  ];
  for (const t of ticks) {
    children.push(h('svg:text', { x: t.x.toFixed(2), y: height - 5, 'text-anchor': t.anchor, fill: 'var(--ink-2)' }, t.text));
  }

  return h('svg:svg', {
    class: 'chart',
    viewBox: `0 0 ${width} ${height}`,
    width,
    height,
    role: 'img',
    'aria-label': label,
    style: { ...FONT, 'max-width': '100%', display: 'block' },
  }, children);
}

/** Horizontal bar chart, largest magnitude first, signed values left and right of a zero line. */
export function bars(rows, { unit = '', width = 320 } = {}) {
  const clean = (rows || [])
    .filter((r) => r && typeof r.value === 'number' && Number.isFinite(r.value))
    .slice()
    .sort((a, b) => Math.abs(b.value) - Math.abs(a.value));
  if (!clean.length) return emptySvg(width, 60, 'Empty bar chart');

  const rowH = 22;
  const pt = 6;
  const pb = 6;
  const height = pt + clean.length * rowH + pb;

  const labelW = Math.min(110, Math.round(width * 0.34));
  const valueW = 62;
  const plotX = labelW + 6;
  const plotW = Math.max(40, width - plotX - valueW - 6);

  const minV = Math.min(0, ...clean.map((r) => r.value));
  const maxV = Math.max(0, ...clean.map((r) => r.value));
  const span = maxV - minV || 1;
  const sx = (v) => plotX + ((v - minV) / span) * plotW;
  const zeroX = sx(0);

  const summary = `Bar chart with ${clean.length} items. Top: ${clean[0].label} ${fmt(clean[0].value, unit, 3)}`;
  const children = [
    h('svg:line', { x1: zeroX.toFixed(2), y1: pt, x2: zeroX.toFixed(2), y2: height - pb, stroke: 'var(--line)', 'stroke-width': 1 }),
  ];

  clean.forEach((row, i) => {
    const cy = pt + i * rowH + rowH / 2;
    const barY = cy - 6;
    const barH = 12;
    const endX = sx(row.value);
    const x = Math.min(zeroX, endX);
    const w = Math.max(1.5, Math.abs(endX - zeroX));
    const valText = fmt(row.value, unit, 3);
    const textOnRight = row.value >= 0;
    const labelText = String(row.label ?? '');
    const clippedLabel = labelText.length > 15 ? `${labelText.slice(0, 14)}…` : labelText;

    const groupProps = row.onclick
      ? {
        class: 'chart-bar-row',
        role: 'button',
        tabindex: '0',
        style: { cursor: 'pointer' },
        onclick: () => row.onclick(row),
        onkeydown: (e) => {
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            row.onclick(row);
          }
        },
      }
      : { class: 'chart-bar-row' };

    const g = h('svg:g', groupProps,
      row.title ? h('svg:title', null, row.title) : null,
      h('svg:rect', { x: 0, y: pt + i * rowH, width, height: rowH, fill: 'transparent' }),
      h('svg:text', { x: labelW, y: cy, 'text-anchor': 'end', 'dominant-baseline': 'middle', fill: 'var(--ink)' }, clippedLabel),
      h('svg:rect', {
        x: x.toFixed(2),
        y: barY.toFixed(2),
        width: w.toFixed(2),
        height: barH,
        fill: 'var(--trace-1)',
        opacity: textOnRight ? '0.88' : '0.62',
        rx: '1.5',
      }),
      h('svg:text', {
        x: (textOnRight ? endX + 5 : Math.max(plotX + 2, zeroX + 5)).toFixed(2),
        y: cy,
        'text-anchor': 'start',
        'dominant-baseline': 'middle',
        fill: 'var(--ink-2)',
      }, textOnRight ? valText : ''),
      !textOnRight ? h('svg:text', {
        x: (endX - 5).toFixed(2),
        y: cy,
        'text-anchor': 'end',
        'dominant-baseline': 'middle',
        fill: 'var(--ink-2)',
      }, valText) : null);

    // Keep negative labels from colliding with the row label on the left when bars fill left side.
    if (!textOnRight && endX - 5 < plotX + 42) {
      g.lastChild.remove();
      g.append(h('svg:text', {
        x: (zeroX + 5).toFixed(2),
        y: cy,
        'text-anchor': 'start',
        'dominant-baseline': 'middle',
        fill: 'var(--ink-2)',
      }, valText));
    }

    children.push(g);
  });

  return h('svg:svg', {
    class: 'chart',
    viewBox: `0 0 ${width} ${height}`,
    width,
    height,
    role: 'img',
    'aria-label': summary,
    style: { ...FONT, 'max-width': '100%', display: 'block' },
  }, children);
}

/** Line chart with optional log axes, dots, target dashed line, ring mark and custom y formatter. */
export function line(points, { xUnit = '', yUnit = '', log = false, logY = false, dots = true, mark = null, target = null, yFormat = null, leftMargin = 50, width = 320, height = 150 } = {}) {
  const clean = (points || [])
    .filter((p) => Array.isArray(p) && Number.isFinite(p[0]) && Number.isFinite(p[1]) && (!log || p[0] > 0) && (!logY || p[1] > 0))
    .slice()
    .sort((a, b) => a[0] - b[0]);
  if (!clean.length) return emptySvg(width, height, 'Empty line chart');

  const tx = (x) => (log ? Math.log10(x) : x);
  const ty = (y) => (logY ? Math.log10(y) : y);
  const xs = clean.map((p) => tx(p[0]));
  const ys = clean.map((p) => ty(p[1]));
  if (Number.isFinite(target) && (!logY || target > 0)) ys.push(ty(target));
  if (mark && Number.isFinite(mark.y) && (!logY || mark.y > 0)) ys.push(ty(mark.y));
  if (mark && Number.isFinite(mark.x) && (!log || mark.x > 0)) xs.push(tx(mark.x));

  let xLo = Math.min(...xs);
  let xHi = Math.max(...xs);
  let yLo = Math.min(...ys);
  let yHi = Math.max(...ys);

  if (xHi <= xLo) {
    const pad = Math.max(Math.abs(xLo) * 0.1, 1e-6);
    xLo -= pad;
    xHi += pad;
  }
  if (yHi <= yLo) {
    const pad = Math.max(Math.abs(yLo) * 0.1, 1e-6);
    yLo -= pad;
    yHi += pad;
  } else {
    const pad = (yHi - yLo) * 0.08;
    yLo -= pad;
    yHi += pad;
  }

  const ml = leftMargin;
  const mr = 10;
  const mt = 10;
  const mb = 22;
  const pw = Math.max(10, width - ml - mr);
  const ph = Math.max(10, height - mt - mb);
  const sx = (x) => ml + ((tx(x) - xLo) / (xHi - xLo)) * pw;
  const sy = (y) => mt + ph - ((ty(y) - yLo) / (yHi - yLo)) * ph;

  const formatY = yFormat || ((v) => fmt(v, yUnit, 3));
  const d = clean.map((p, i) => `${i === 0 ? 'M' : 'L'}${sx(p[0]).toFixed(2)},${sy(p[1]).toFixed(2)}`).join(' ');
  const ariaLabel = `Line chart with ${clean.length} points${Number.isFinite(target) ? `, target ${formatY(target)}` : ''}`;

  const children = [
    h('svg:line', { x1: ml, y1: mt, x2: ml, y2: mt + ph, stroke: 'var(--line)', 'stroke-width': 1 }),
    h('svg:line', { x1: ml, y1: mt + ph, x2: ml + pw, y2: mt + ph, stroke: 'var(--line)', 'stroke-width': 1 }),
    h('svg:line', { x1: ml, y1: mt, x2: ml + pw, y2: mt, stroke: 'var(--line)', 'stroke-width': 0.5, opacity: '0.6' }),
  ];

  if (Number.isFinite(target) && (!logY || target > 0)) {
    const tyPx = sy(target).toFixed(2);
    children.push(h('svg:line', {
      x1: ml, y1: tyPx, x2: ml + pw, y2: tyPx,
      stroke: 'var(--ink-2)', 'stroke-width': 1.2, 'stroke-dasharray': '4 3',
    }));
  }

  children.push(h('svg:path', { d, fill: 'none', stroke: 'var(--trace-1)', 'stroke-width': 1.5, 'stroke-linejoin': 'round', 'stroke-linecap': 'round' }));

  if (dots) {
    for (const p of clean) {
      children.push(h('svg:circle', { cx: sx(p[0]).toFixed(2), cy: sy(p[1]).toFixed(2), r: '2.2', fill: 'var(--trace-1)' }));
    }
  }

  if (mark && Number.isFinite(mark.x) && Number.isFinite(mark.y) && (!log || mark.x > 0) && (!logY || mark.y > 0)) {
    children.push(h('svg:circle', {
      cx: sx(mark.x).toFixed(2),
      cy: sy(mark.y).toFixed(2),
      r: '4.8',
      fill: 'none',
      stroke: 'var(--ink)',
      'stroke-width': 2,
    }));
  }

  const rawXLo = log ? 10 ** xLo : xLo;
  const rawXHi = log ? 10 ** xHi : xHi;
  const rawYLo = logY ? 10 ** yLo : yLo;
  const rawYHi = logY ? 10 ** yHi : yHi;
  children.push(
    h('svg:text', { x: ml - 5, y: mt + 4, 'text-anchor': 'end', 'dominant-baseline': 'middle', fill: 'var(--ink-2)' }, formatY(rawYHi)),
    h('svg:text', { x: ml - 5, y: mt + ph, 'text-anchor': 'end', 'dominant-baseline': 'middle', fill: 'var(--ink-2)' }, formatY(rawYLo)),
    h('svg:text', { x: ml, y: height - 5, 'text-anchor': 'start', fill: 'var(--ink-2)' }, fmt(rawXLo, xUnit, 3)),
    h('svg:text', { x: ml + pw, y: height - 5, 'text-anchor': 'end', fill: 'var(--ink-2)' }, fmt(rawXHi, xUnit, 3)),
  );

  return h('svg:svg', {
    class: 'chart',
    viewBox: `0 0 ${width} ${height}`,
    width,
    height,
    role: 'img',
    'aria-label': ariaLabel,
    style: { ...FONT, 'max-width': '100%', display: 'block' },
  }, children);
}

/** Small preview waveform of fn(t) between from and to. */
export function wave(fn, { from = 0, to = 1, width = 120, height = 34 } = {}) {
  const samples = 96;
  const pts = [];
  for (let i = 0; i <= samples; i++) {
    const t = from + ((to - from) * i) / samples;
    const y = typeof fn === 'function' ? fn(t) : NaN;
    pts.push([t, typeof y === 'number' && Number.isFinite(y) ? y : null]);
  }
  const finite = pts.filter((p) => p[1] !== null).map((p) => p[1]);
  if (!finite.length) return emptySvg(width, height, 'Empty waveform preview', '—');

  let lo = Math.min(...finite);
  let hi = Math.max(...finite);
  if (hi <= lo) {
    const pad = Math.max(Math.abs(lo) * 0.1, 1);
    lo -= pad;
    hi += pad;
  } else {
    const pad = (hi - lo) * 0.1;
    lo -= pad;
    hi += pad;
  }

  const px = 2;
  const py = 3;
  const pw = Math.max(4, width - px * 2);
  const ph = Math.max(4, height - py * 2);
  const sx = (t) => px + ((t - from) / (to - from || 1)) * pw;
  const sy = (y) => py + ph - ((y - lo) / (hi - lo)) * ph;

  let d = '';
  let pen = false;
  for (const [t, y] of pts) {
    if (y === null) {
      pen = false;
      continue;
    }
    d += `${pen ? 'L' : 'M'}${sx(t).toFixed(2)},${sy(y).toFixed(2)} `;
    pen = true;
  }

  const children = [];
  if (lo < 0 && hi > 0) {
    const zy = sy(0).toFixed(2);
    children.push(h('svg:line', { x1: px, y1: zy, x2: px + pw, y2: zy, stroke: 'var(--line)', 'stroke-width': 0.8 }));
  }
  children.push(h('svg:path', { d: d.trim(), fill: 'none', stroke: 'var(--trace-1)', 'stroke-width': 1.5, 'stroke-linejoin': 'round', 'stroke-linecap': 'round' }));

  return h('svg:svg', {
    class: 'chart',
    viewBox: `0 0 ${width} ${height}`,
    width,
    height,
    role: 'img',
    'aria-label': 'Waveform preview',
    style: { ...FONT, 'max-width': '100%', display: 'block' },
  }, children);
}
