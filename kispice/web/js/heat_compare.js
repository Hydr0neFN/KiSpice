// Heat tab: compare temperatures of two boards side by side.

import { api, cssVar, degrees, fmtFlow, h, on, report } from './core.js';
import { runHeatStudy } from './heat_reach.js';

const running = { row: null, error: '' };
const PAGE_ROWS = 12;

let draw = () => {};
let mode = 'rev'; // 'rev' or 'project'
let revisions = null; // null before first load
let selectedRev = '';
let projectPath = '';
let ownBench = false;
let result = { ready: false };
let showAll = false;

function parseColor(text) {
  const s = (text || '').trim();
  if (s.startsWith('#') && s.length === 7) {
    return [parseInt(s.slice(1, 3), 16), parseInt(s.slice(3, 5), 16), parseInt(s.slice(5, 7), 16)];
  }
  const nums = s.match(/[\d.]+/g);
  return nums && nums.length >= 3 ? nums.slice(0, 3).map(Number) : [0, 0, 0];
}

function heatStops() {
  return Array.from({ length: 8 }, (_, i) => parseColor(cssVar(`--heat-${i}`)));
}

function heatRgbAt(stops, share) {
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
}

function drawMapCanvas(mapData, low, high, label) {
  const layer = mapData?.layers?.[0];
  if (!layer || !mapData.nx || !mapData.ny) {
    return h('div', { class: 'hint' }, `${label}: no board`);
  }
  const canvas = h('canvas', {
    width: mapData.nx,
    height: mapData.ny,
    'aria-label': `${label} heat map`,
    style: {
      width: '100%',
      height: 'auto',
      display: 'block',
      'image-rendering': 'pixelated',
      border: '1px solid var(--line-weak)',
      'border-radius': '3px',
      background: 'var(--board)',
    },
  });
  const ctx = canvas.getContext('2d');
  if (ctx) {
    const img = ctx.createImageData(mapData.nx, mapData.ny);
    const stops = heatStops();
    const span = (high - low) || 1;
    const values = layer.values || [];
    for (let i = 0; i < values.length; i++) {
      const v = values[i];
      if (v === null || v === undefined) continue;
      const [r, g, b] = heatRgbAt(stops, (v - low) / span);
      const off = i * 4;
      img.data[off] = r;
      img.data[off + 1] = g;
      img.data[off + 2] = b;
      img.data[off + 3] = 255;
    }
    ctx.putImageData(img, 0, 0);
  }
  return h('div', { style: { 'min-width': '0', display: 'flex', 'flex-direction': 'column', gap: '3px' } },
    h('span', { class: 'hint' }, label),
    canvas);
}

function renderMaps(data) {
  const low = data.low;
  const high = data.high;
  if ((!data.map_a && !data.map_b) || typeof low !== 'number' || typeof high !== 'number') return null;
  const gradient = `linear-gradient(to right, ${Array.from({ length: 8 }, (_, i) => `var(--heat-${i})`).join(', ')})`;
  return h('div', { style: { 'margin-top': '8px', display: 'flex', 'flex-direction': 'column', gap: '4px' } },
    h('div', { style: { display: 'grid', 'grid-template-columns': 'repeat(auto-fit, minmax(140px, 1fr))', gap: '8px', 'align-items': 'start' } },
      drawMapCanvas(data.map_a, low, high, `Before (${data.label_a})`),
      drawMapCanvas(data.map_b, low, high, `Now (${data.label_b})`)),
    h('div', { style: { display: 'flex', 'align-items': 'center', gap: '6px' } },
      h('span', { class: 'hint' }, tempText(low)),
      h('div', {
        'aria-hidden': 'true',
        style: { flex: '1', height: '8px', 'border-radius': '2px', background: gradient, border: '1px solid var(--line-weak)' },
      }),
      h('span', { class: 'hint' }, tempText(high))));
}

function tempText(value) {
  return `${value.toFixed(1).replace('-', '−')}\u00a0°C`;
}

function tempCell(value) {
  return typeof value === 'number' && Number.isFinite(value) ? tempText(value) : '—';
}

function changeCell(row) {
  if (row.only === 'a') return h('td', { class: 'num hint' }, 'only before');
  if (row.only === 'b') return h('td', { class: 'num hint' }, 'only now');
  const d = row.change;
  if (typeof d !== 'number' || !Number.isFinite(d)) return h('td', { class: 'num hint' }, '—');
  if (d >= 0.05) return h('td', { class: 'num bad' }, `+${d.toFixed(1)}\u00a0K`);
  if (d <= -0.05) return h('td', { class: 'num good' }, `−${Math.abs(d).toFixed(1)}\u00a0K`);
  return h('td', { class: 'num' }, '0.0\u00a0K');
}

async function loadRevisions() {
  try {
    const list = await api('GET', '/api/heat/revisions');
    revisions = Array.isArray(list) ? list : [];
    if (!selectedRev && revisions.length) selectedRev = revisions[0].hash;
  } catch {
    revisions = [];
  }
  draw();
}

async function loadCompare() {
  try {
    result = await api('GET', '/api/heat/compare');
  } catch (error) {
    report(error);
  }
  draw();
}

async function runCompare() {
  const body = mode === 'rev'
    ? { rev: selectedRev, own_bench: ownBench }
    : { project: projectPath.trim(), own_bench: ownBench };
  if (mode === 'rev' && !body.rev) {
    running.error = 'Choose a git revision first.';
    draw();
    return;
  }
  if (mode === 'project' && !body.project) {
    running.error = 'Type the path of another KiCad project.';
    draw();
    return;
  }
  const job = await runHeatStudy(running, draw, '/api/heat/compare', body);
  if (job) await loadCompare();
}

function renderSummary(data) {
  const hotA = tempCell(data.hottest_a);
  const hotB = tempCell(data.hottest_b);
  const hasCu = data.copper_loss_a !== null || data.copper_loss_b !== null;
  const nameOf = (label, state) => (state && state !== 'settled' ? `${label} (${state})` : label);
  const cuText = (loss, state) => (typeof loss === 'number' && Number.isFinite(loss) ? `${fmtFlow(loss, 'W', 3)}${state && state !== 'settled' ? ` (${state})` : ''}` : '—');

  return [
    h('div', { class: 'heat-summary' },
      h('strong', null, `${nameOf(data.label_a, data.state_a)} vs ${nameOf(data.label_b, data.state_b)}`),
      data.doubts?.length > 0 && h('span', { class: 'badge warn', title: data.doubts.join('; ') }, 'not complete'),
      data.stale && h('span', { class: 'badge warn' }, 'out of date')),
    (data.hottest_a !== null || data.hottest_b !== null) && h('p', { class: 'hint' }, `Hottest cell: ${hotA} before, ${hotB} now.`),
    hasCu && h('p', { class: 'hint' }, `Copper loss: ${cuText(data.copper_loss_a, data.copper_state_a)} before, ${cuText(data.copper_loss_b, data.copper_state_b)} now.`),
  ];
}

function renderNotes(data) {
  return data.notes?.length > 0 && h('div', { class: 'heat-notes' },
    data.notes.map((n) => h('p', { class: 'note' }, degrees(n))));
}

function renderTable(data) {
  const rows = data.rows || [];
  if (!rows.length) return [h('p', { class: 'panel-empty' }, 'No parts to compare.')];
  const visible = showAll ? rows : rows.slice(0, PAGE_ROWS);
  return [
    h('table', { class: 'heat-compare-table' },
      h('thead', null, h('tr', null,
        h('th', null, 'Part'),
        h('th', { class: 'num' }, 'Before'),
        h('th', { class: 'num' }, 'Now'),
        h('th', { class: 'num' }, 'Change'))),
      h('tbody', null, visible.map((row) => h('tr', { title: row.note || undefined },
        h('td', { style: { 'font-weight': '600', 'white-space': 'nowrap' } }, row.ref),
        h('td', { class: 'num' }, tempCell(row.high_a)),
        h('td', { class: 'num' }, tempCell(row.high_b)),
        changeCell(row))))),
    !showAll && rows.length > PAGE_ROWS && h('button', {
      class: 'btn small heat-show-all',
      type: 'button',
      onclick: () => {
        showAll = true;
        draw();
      },
    }, `Show all ${rows.length}`),
  ];
}

export function renderCompareGroup() {
  const revList = revisions || [];
  const modeSeg = h('div', { class: 'seg', role: 'group', 'aria-label': 'Compare source' },
    [['rev', 'Revision'], ['project', 'Project']].map(([id, label]) => h('button', {
      type: 'button',
      'aria-pressed': String(mode === id),
      onclick: () => {
        mode = id;
        running.error = '';
        if (mode === 'rev' && revisions === null) loadRevisions();
        draw();
      },
    }, label)));

  const sourceControl = mode === 'rev'
    ? (revList.length
      ? h('select', {
        'aria-label': 'Git revision',
        onchange: (e) => { selectedRev = e.currentTarget.value; },
      }, revList.map((r) => {
        const shortHash = (r.hash || '').slice(0, 7);
        const date = (r.date || '').slice(0, 10);
        const text = [shortHash, date, r.subject].filter(Boolean).join(' ');
        return h('option', { value: r.hash, selected: r.hash === selectedRev }, text);
      }))
      : h('span', { class: 'hint' }, revisions === null ? 'Loading revisions...' : 'No git revisions found.'))
    : h('input', {
      type: 'text',
      class: 'code',
      'aria-label': 'Other KiCad project path',
      placeholder: 'path/to/other.kicad_pro',
      value: projectPath,
      oninput: (e) => { projectPath = e.currentTarget.value; },
      onkeydown: (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          runCompare();
        }
      },
    });

  return h('div', { class: 'group heat-compare-group' },
    h('header', null, h('h3', null, 'Compare')),
    h('div', { class: 'panel-form' },
      h('label', null, 'With'),
      modeSeg,
      h('label', null, mode === 'rev' ? 'Revision' : 'Path'),
      sourceControl),
    h('div', { class: 'panel-run' },
      h('button', {
        class: 'btn primary',
        type: 'button',
        disabled: Boolean(running.row),
        onclick: runCompare,
      }, 'Compare temperatures'),
      h('label', { class: 'tick hint' },
        h('input', {
          type: 'checkbox',
          checked: ownBench,
          onchange: (e) => { ownBench = e.currentTarget.checked; },
        }),
        'Use other bench')),
    running.row,
    running.error && h('p', { class: 'error-inline' }, running.error),
    result.ready && h('div', { class: 'study-result' },
      ...renderSummary(result),
      renderMaps(result),
      ...renderTable(result),
      renderNotes(result)));
}

export function initCompare(redraw) {
  draw = redraw;
  loadRevisions();
  loadCompare();
  on('state', () => {
    if (result.ready) loadCompare();
  });
  on('board', () => {
    if (result.ready) loadCompare();
  });
  on('theme', () => {
    if (result.ready) draw();
  });
}
