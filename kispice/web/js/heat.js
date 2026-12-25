// Heat tab: board and part temperature study.

import { api, app, editBench, editText, fmt, fmtFlow, h, numberBox, on, panel, readHeat, report, runStudy, select } from './core.js';
import { line } from './charts.js';

const running = { row: null, error: '' };
const PAGE_ROWS = 12;

let draw = () => {};
let showAll = false;
let selectedRef = '';
let moreOpen = false;
let networkErrors = new Map();

const STATE_BADGE = {
  ok: ['ok', 'good'],
  'near limit': ['near limit', 'warn'],
  'too hot': ['too hot', 'bad'],
  runaway: ['runaway', 'bad'],
  none: ['none', ''],
  'no data': ['no data', ''],
};

function editHeat(change) {
  return editBench((bench) => {
    bench.heat = bench.heat || {};
    change(bench.heat);
    if (bench.heat.parts) {
      for (const [ref, entry] of Object.entries(bench.heat.parts)) {
        if (!entry || !Object.keys(entry).length) delete bench.heat.parts[ref];
      }
      if (!Object.keys(bench.heat.parts).length) delete bench.heat.parts;
    }
  }).catch(report);
}

function setBoardKey(key, value) {
  return editHeat((heat) => {
    if (value === null || value === undefined || value === '') delete heat[key];
    else heat[key] = value;
  });
}

function setPartKey(ref, key, value) {
  return editHeat((heat) => {
    heat.parts = heat.parts || {};
    heat.parts[ref] = heat.parts[ref] || {};
    if (value === null || value === undefined || value === '') delete heat.parts[ref][key];
    else heat.parts[ref][key] = value;
  });
}

const tempText = (value) => (typeof value === 'number' && Number.isFinite(value) ? fmt(value, 'degC', 3) : 'no data');

const hottest = (p) => (typeof p.top === 'number' && p.top > p.high ? `${tempText(p.top)} at the peak` : tempText(p.high));

function resultLine(heat) {
  const parts = (heat.parts || []).filter((p) => p.source !== 'none');
  if (heat.state === 'runaway') {
    const p = parts.find((x) => x.state === 'runaway') || parts[0];
    return p ? `Thermal runaway: ${p.ref} heats itself faster than the board cools it` : 'Thermal runaway';
  }
  if (heat.state === 'too hot') {
    const p = parts.find((x) => x.state === 'too hot') || parts[0];
    if (p) {
      const lim = typeof p.limit === 'number' ? ` (limit ${tempText(p.limit)})` : '';
      return `Too hot: ${p.ref}, ${hottest(p)}${lim}`;
    }
    return 'Too hot';
  }
  if (heat.state === 'settled') {
    if ((heat.blind || []).length) return `Not complete: ${heat.blind.slice(0, 4).join(', ')} can be too hot`;
    if ((heat.unknown || []).length) return `Not complete: the power of ${heat.unknown.slice(0, 4).join(', ')}${heat.unknown.length > 4 ? ' and more' : ''} is unknown`;
    const p = parts.find((x) => typeof x.high === 'number');
    return p ? `Settled. Hottest: ${p.ref}, ${hottest(p)}` : 'Settled';
  }
  return 'Not settled';
}

function rangeText(part) {
  const { low, high, how, top } = part;
  if (typeof top === 'number' && top - high >= 0.05) return `peak ${fmt(top, 'degC', 3)}`;
  if (typeof low !== 'number' || !Number.isFinite(low)) return 'no data';
  const hi = typeof high === 'number' && Number.isFinite(high) ? high : low;
  const base = Math.abs(hi - low) >= 0.05 ? `${fmt(low, '', 3)} to ${fmt(hi, 'degC', 3)}` : fmt(low, 'degC', 3);
  return how === 'board' ? `${base} board` : base;
}

function powerText(part) {
  if (part.source === 'unknown' || part.power === null || part.power === undefined) return 'unknown';
  return fmtFlow(part.power, 'W', 3);
}

function pairsText(pairs) {
  if (!Array.isArray(pairs) || !pairs.length) return '';
  return pairs.map(([r, tau]) => `${editText(r)} ${editText(tau)}`).join('; ');
}

const curvePoints = (curve) => (curve ? curve[0].map((t, i) => [t, curve[1][i]]) : []); // the API gives [times, temperatures]

async function runHeat() {
  const job = await runStudy(running, draw, '/api/heat', {});
  if (job) {
    try {
      await readHeat();
    } catch (error) {
      report(error);
    }
  }
}

function renderRunGroup() {
  const heat = app.heat || { ready: false };
  const btn = h('button', {
    class: 'btn primary',
    type: 'button',
    disabled: Boolean(running.row),
    onclick: runHeat,
  }, 'Work out temperatures');

  const summary = heat.ready
    ? [
      h('div', { class: 'heat-summary' },
        h('strong', null, resultLine(heat)),
        heat.stale && h('span', { class: 'badge warn' }, 'out of date')),
      heat.window && h('p', { class: 'hint heat-window' }, heat.window),
      heat.notes?.length > 0 && h('div', { class: 'heat-notes' },
        heat.notes.map((n) => h('p', { class: 'note' }, n))),
    ]
    : [h('p', { class: 'hint', style: { 'margin-top': '6px' } }, 'Run to work out board and part temperatures.')];

  return h('div', { class: 'group' },
    h('header', null, h('h3', null, 'Heat')),
    btn,
    h('p', { class: 'hint' }, 'Use it to compare layouts. A single temperature can be wrong by 40 % of the rise, or more.'),
    running.row,
    running.error && h('p', { class: 'error-inline' }, running.error),
    ...summary);
}

function renderBoardGroup() {
  const heat = app.state.bench.heat || {};
  const benchTemp = app.state.bench.temperature ?? 27;
  const position = heat.position || 'upright';
  const cellValue = heat.cell === undefined || heat.cell === null || heat.cell === 'auto' ? 'auto' : String(heat.cell);

  const posSeg = h('div', { class: 'seg', role: 'group', 'aria-label': 'Board position' },
    ['upright', 'flat'].map((id) => h('button', {
      type: 'button',
      'aria-pressed': String(position === id),
      onclick: () => setBoardKey('position', id === 'upright' ? null : id),
    }, id === 'upright' ? 'Upright' : 'Flat')));

  const cellSeg = h('div', { class: 'seg', role: 'group', 'aria-label': 'Cell size' },
    [['auto', 'Auto'], ['1', '1 mm'], ['0.5', '0.5 mm']].map(([id, label]) => h('button', {
      type: 'button',
      'aria-pressed': String(cellValue === id),
      onclick: () => setBoardKey('cell', id === 'auto' ? null : Number(id)),
    }, label)));

  const details = h('details', {
    class: 'heat-more',
    open: moreOpen,
    ontoggle: (e) => { moreOpen = e.currentTarget.open; },
  },
  h('summary', null, 'More board settings'),
  h('div', { class: 'panel-form' },
    h('label', null, 'Air h (W/m²K)'),
    numberBox({ value: heat.h ?? null, title: 'Air h (W/m²K)', empty: 'still air', min: 0, onChange: (v) => setBoardKey('h', v) }),
    h('label', null, 'Copper (µm)'),
    numberBox({ value: heat.copper ?? null, title: 'Copper (µm)', empty: 'from the file', min: 0, onChange: (v) => setBoardKey('copper', v) }),
    h('label', null, 'Thickness (mm)'),
    numberBox({ value: heat.thickness ?? null, title: 'Thickness (mm)', empty: 'from the file', min: 0, onChange: (v) => setBoardKey('thickness', v) }),
    h('label', null, 'Cell'),
    cellSeg));

  return h('div', { class: 'group' },
    h('header', null, h('h3', null, 'Board')),
    h('div', { class: 'panel-form' },
      h('label', null, 'Ambient (°C)'),
      numberBox({ value: heat.ambient ?? null, unit: 'degC', title: 'Ambient (°C)', empty: fmt(benchTemp, 'degC', 4), onChange: (v) => setBoardKey('ambient', v) }),
      h('label', null, 'Position'),
      posSeg),
    details);
}

function renderPartDetails(part) {
  const ref = part.ref;
  const saved = app.state.bench.heat?.parts?.[ref] || {};
  const err = networkErrors.get(ref) || '';
  const netInput = h('input', {
    type: 'text',
    class: ['code', err && 'wrong'],
    value: pairsText(saved.pairs),
    placeholder: 'K/W s; K/W s',
    'aria-label': `${ref} network`,
    title: err || 'Pairs of K/W and seconds, separated by semicolons',
  });

  const applyNetwork = async (text) => {
    const trimmed = text.trim();
    if (!trimmed) {
      networkErrors.delete(ref);
      await setPartKey(ref, 'pairs', null);
      return;
    }
    try {
      const answer = await api('POST', '/api/heat/network', { text: trimmed });
      networkErrors.delete(ref);
      await setPartKey(ref, 'pairs', answer.pairs);
    } catch (error) {
      networkErrors.set(ref, error.message || String(error));
      draw();
    }
  };

  netInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      netInput.blur(); // the event change does the work
    }
  });
  netInput.addEventListener('change', () => applyNetwork(netInput.value));

  const fileInput = h('input', {
    type: 'file',
    accept: '.xml,.plecs',
    hidden: true,
    onchange: async (e) => {
      const file = e.target.files?.[0];
      if (!file) return;
      await applyNetwork(await file.text());
      e.target.value = '';
    },
  });

  const pts = curvePoints(part.curve);
  const actsText = part.acts ? String(part.acts) : 'The heat changes this part in the circuit';

  return h('tr', { class: 'heat-detail-row' },
    h('td', { colspan: '5' },
      h('div', { class: 'heat-detail' },
        part.basis && h('p', { class: 'hint' }, part.basis),
        part.source !== undefined && h('p', { class: 'hint' }, actsText),
        part.notes?.length > 0 && part.notes.map((n) => h('p', { class: 'note' }, n)),
        h('div', { class: 'panel-form' },
          h('label', null, 'Power (W)'),
          numberBox({ value: saved.power ?? null, unit: 'W', title: `${ref} power (W)`, empty: 'from the simulation', min: 0, onChange: (v) => setPartKey(ref, 'power', v) }),
          h('label', null, 'RthJB (K/W)'),
          numberBox({ value: saved.jb ?? null, title: `${ref} RthJB (K/W)`, empty: 'auto', min: 0, onChange: (v) => setPartKey(ref, 'jb', v) }),
          h('label', null, 'RthJC (K/W)'),
          numberBox({ value: saved.jc ?? null, title: `${ref} RthJC (K/W)`, empty: 'auto', min: 0, onChange: (v) => setPartKey(ref, 'jc', v) }),
          h('label', null, 'RthJA (K/W)'),
          numberBox({ value: saved.ja ?? null, title: `${ref} RthJA (K/W)`, empty: 'auto', min: 0, onChange: (v) => setPartKey(ref, 'ja', v) }),
          h('label', null, 'Limit (°C)'),
          numberBox({ value: saved.limit ?? null, unit: 'degC', title: `${ref} limit (°C)`, empty: 'auto', onChange: (v) => setPartKey(ref, 'limit', v) }),
          h('label', null, 'Tempco (1/K)'),
          numberBox({ value: saved.tc ?? null, title: `${ref} tempco (1/K)`, empty: 'auto', onChange: (v) => setPartKey(ref, 'tc', v) }),
          h('label', null, 'Network'),
          h('div', { class: 'heat-net' },
            netInput,
            h('button', { class: 'btn small', type: 'button', onclick: () => fileInput.click() }, 'XML'),
            fileInput)),
        err && h('p', { class: 'error-inline' }, err),
        pts.length > 0 && h('div', { class: 'heat-curve' },
          h('p', { class: 'hint' }, typeof part.top === 'number' ? `Peak: ${tempText(part.top)}` : 'Temperature over time'),
          line(pts, { xUnit: 's', yUnit: 'degC', width: 320, height: 130 })))));
}

function listParts() {
  const heat = app.heat || { ready: false };
  if (heat.ready && Array.isArray(heat.parts) && heat.parts.length) {
    return { calculated: true, rows: heat.parts.filter((p) => p.source !== 'none') };
  }
  const selRef = app.sel?.ref || '';
  const fallback = (app.state?.parts || []).filter((p) => (p.origin && p.origin !== 'open' && p.origin !== 'ideal') || p.ref === selRef);
  return { calculated: false, rows: fallback.map((p) => ({ ref: p.ref })) };
}

function renderPartsGroup() {
  const { calculated, rows } = listParts();
  const visible = showAll ? rows : rows.slice(0, PAGE_ROWS);
  if (selectedRef && !visible.some((p) => p.ref === selectedRef) && rows.some((p) => p.ref === selectedRef)) {
    visible.push(rows.find((p) => p.ref === selectedRef));
  }

  const body = [];
  for (const part of visible) {
    const isSel = selectedRef === part.ref;
    const [badgeText, badgeClass] = STATE_BADGE[part.state] || [part.state || 'no data', ''];
    const marginTitle = part.limit_typical ? 'Margin to typical limit' : 'Margin to limit';
    const tempTitle = part.how === 'board'
      ? 'Board temperature under this part'
      : part.typical ? 'Calculated from typical thermal resistance' : undefined;
    const marginText = typeof part.margin === 'number' && Number.isFinite(part.margin) ? fmt(part.margin, 'degC', 3) : '—';

    body.push(h('tr', {
      class: ['link', isSel && 'marked'],
      data: { ref: part.ref },
      onclick: () => {
        selectedRef = isSel ? '' : part.ref;
        if (selectedRef) select({ kind: 'part', ref: part.ref }, 'link');
        draw();
      },
    },
    h('td', { class: 'heat-ref' }, part.ref),
    h('td', { class: 'num' }, calculated ? powerText(part) : '—'),
    h('td', { class: 'num heat-temp', title: tempTitle }, calculated ? rangeText(part) : '—'),
    h('td', { class: 'num heat-margin', title: calculated ? marginTitle : undefined }, calculated ? marginText : '—'),
    h('td', { class: 'heat-state' }, calculated ? h('span', { class: ['badge', badgeClass] }, badgeText) : '—')));

    if (isSel) body.push(renderPartDetails(part));
  }

  return h('div', { class: 'group' },
    h('header', null, h('h3', null, 'Parts')),
    rows.length
      ? h('table', { class: 'heat-table' },
        h('thead', null, h('tr', null,
          h('th', null, 'Part'),
          h('th', { class: 'num' }, 'Power'),
          h('th', { class: 'num' }, 'Temperature'),
          h('th', { class: 'num' }, 'Margin'),
          h('th', { class: 'num' }, 'State'))),
        h('tbody', null, body))
      : h('p', { class: 'panel-empty' }, 'No parts to show.'),
    !showAll && rows.length > PAGE_ROWS && h('button', {
      class: 'btn small heat-show-all',
      type: 'button',
      onclick: () => {
        showAll = true;
        draw();
      },
    }, `Show all ${rows.length}`));
}

export async function init(root) {
  const p = panel(root, () => [renderRunGroup(), renderBoardGroup(), renderPartsGroup()]);
  draw = p.draw;
  draw();
  on('heat', p.later);
  on('state', p.later);
  on('select', ({ item }) => {
    if (app.tab === 'heat' && item?.ref) {
      selectedRef = item.ref;
      p.later();
    }
  });
}
