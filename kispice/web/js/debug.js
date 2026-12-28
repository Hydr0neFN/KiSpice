// Debug tab: first power-on bringup table and fault finder.

import { api, app, dialog, editBench, fmt, h, icon, netLabel, netOfPin, numberBox, on, openTab, panel, report, runStudy, select, showInKiCad, single } from './core.js';

let view = null;
let bringupRows = [];
let bringupError = '';
let lastFetch = 0;
let fetchTimer = null;
let findRunId = 0;
let findStarting = false;

const findState = { row: null, error: '', result: null, rev: 0 };

function readingLabel(expr) {
  const m = /^V\(([^()]+)\)$/.exec(expr || '');
  return m ? netLabel(m[1]) : expr;
}

function splitPad(pad) {
  const dot = String(pad || '').lastIndexOf('.');
  if (dot < 0) return [String(pad || ''), ''];
  return [pad.slice(0, dot), pad.slice(dot + 1)];
}

function selectPad(pad) {
  const [ref, num] = splitPad(pad);
  const net = num ? netOfPin(ref, num) : '';
  const item = num ? { kind: 'pin', ref, num, net } : { kind: 'part', ref };
  select(item, 'link');
  if (app.link.status === 'on') showInKiCad(item);
}

function saveReading(expr, value) {
  editBench((bench) => {
    if (!bench.readings) bench.readings = {};
    if (value === null || value === undefined) delete bench.readings[expr];
    else bench.readings[expr] = value;
  }).catch(report);
}

function scheduleBringup() {
  if (app.tab !== 'debug') return;
  const wait = Math.max(0, 500 - (Date.now() - lastFetch));
  if (fetchTimer) return;
  fetchTimer = setTimeout(() => {
    fetchTimer = null;
    if (app.tab === 'debug') fetchBringup();
  }, wait);
}

const fetchBringup = single(async () => {
  lastFetch = Date.now();
  try {
    const nextRows = await api('GET', '/api/debug/bringup');
    const changed = JSON.stringify(nextRows) !== JSON.stringify(bringupRows) || bringupError !== '';
    bringupRows = nextRows;
    bringupError = '';
    if (changed) view.later();
  } catch (err) {
    bringupRows = [];
    bringupError = err.message || String(err);
    view.later();
  }
});

function formatUnsure(list) {
  if (!Array.isArray(list) || !list.length) return '';
  return `depends on ${list.map((u) => (typeof u === 'string' ? u : `${u.ref} (${u.why || 'typical model'})`)).join(', ')}`;
}

/** A tick for a good reading, or the difference to the simulation. */
function markIcon(expected, reading, tol, unit) {
  if (typeof reading !== 'number' || typeof expected !== 'number') return null;
  const off = reading - expected;
  if (Math.abs(off) <= tol) return h('span', { class: 'good', title: 'Within the tolerance' }, icon('ok'));
  return h('span', { class: 'bad', title: 'Difference to the simulation' }, `${off > 0 ? '+' : ''}${fmt(off, unit, 2)}`);
}

function renderBringupRow(row, readings) {
  const isCurrent = row.expr.startsWith('I(');
  const unit = isCurrent ? 'A' : 'V';
  const expected = isCurrent ? row.amps : row.volts;
  const val = readings[row.expr] ?? null;
  const moves = Array.isArray(row.moves) && row.moves.length ? row.moves : null;
  const depends = !moves && !row.floating && row.depends?.length ? row.depends : null;
  const noValue = moves || depends; // no number to compare with
  const label = isCurrent ? row.expr.slice(2, -1) : netLabel(row.net);
  const nameCell = isCurrent
    ? h('td', { title: row.expr }, label)
    : h('td', { title: row.net }, h('button', { class: 'ref', type: 'button', onclick: () => select({ kind: 'net', net: row.net }, 'link') }, label));
  const expText = moves
    ? `moves with ${moves.join(', ')}`
    : depends ? `depends on ${depends.slice(0, 2).map(netLabel).join(', ')}${depends.length > 2 ? ` and ${depends.length - 2} more` : ''}`
    : row.floating ? 'unknown'
      : typeof expected === 'number' ? `${fmt(expected, unit, 3)} ± ${fmt(row.tolerance, unit, 2)}`
        : 'no data';
  const box = numberBox({
    value: val,
    unit,
    empty: '',
    title: `Measured ${row.expr}`,
    onChange: (v) => saveReading(row.expr, v),
  });
  const rows = [h('tr', null,
    nameCell,
    h('td', null, row.pad ? h('button', { class: 'bringup-pad', type: 'button', title: `Select pad ${row.pad}`, onclick: () => selectPad(row.pad) }, row.pad) : ''),
    h('td', { class: noValue ? 'exp moves' : 'exp', title: depends ? `Depends on ${depends.map(netLabel).join(', ')}, without a known voltage. Connect a supply or the ground to it.` : null }, expText),
    h('td', null, box),
    h('td', { class: 'mark' }, noValue ? null : markIcon(row.floating ? null : expected, val, row.tolerance ?? (isCurrent ? 1e-3 : 0.02), unit)))];
  if (row.unsure?.length) {
    rows.push(h('tr', { class: 'unsure-row' }, h('td', { colspan: 5 }, formatUnsure(row.unsure))));
  }
  return rows;
}

function renderBringup() {
  const readings = app.state.bench.readings || {};
  const byGroup = new Map();
  for (const row of bringupRows) {
    const g = row.group || 'Other nets';
    if (!byGroup.has(g)) byGroup.set(g, []);
    byGroup.get(g).push(row);
  }

  const sections = [];
  for (const [groupName, rows] of byGroup) {
    const tbody = h('tbody');
    for (const row of rows) {
      tbody.append(...renderBringupRow(row, readings));
    }
    sections.push(h('div', { class: 'bringup-group' },
      h('h4', null, groupName),
      h('table', { class: 'bringup-table' }, tbody)));
  }

  const hasReadings = Object.keys(readings).length > 0;
  const clearBtn = hasReadings && h('button', {
    class: 'btn small',
    type: 'button',
    onclick: async () => {
      const ok = await dialog({
        title: 'Clear the readings',
        body: 'Remove all measured readings from this bench?',
        buttons: [{ label: 'Cancel', value: null }, { label: 'Clear', value: true, kind: 'danger' }],
      });
      if (!ok) return;
      findRunId += 1;
      findStarting = false;
      findState.result = null;
      findState.error = '';
      findState.row = null;
      view.later();
      editBench((bench) => { bench.readings = {}; }).catch(report);
    },
  }, 'Clear the readings');

  return h('div', { class: 'group' },
    h('header', null, h('h3', null, 'First power-on'), clearBtn),
    bringupError && h('p', { class: 'error-inline' }, bringupError),
    sections.length ? sections : !bringupError && h('p', { class: 'panel-empty' }, 'Waiting for operating point.'),
    h('p', { class: 'hint', style: { 'margin-top': '8px' } }, 'Measure with the board powered as on this bench. Use the same ground.'));
}

function nextWhyText(item) {
  const splits = item.splits || [];
  if (splits.length > 1) {
    const total = splits.reduce((sum, s) => sum + (s.count || 0), 0);
    return `Splits the ${total} causes that are left into ${splits.length} groups.`;
  }
  if (splits.length === 1) {
    return `Helps narrow the remaining causes (${Math.round((item.gain || 0) * 100)} % gain).`;
  }
  return 'Helps tell the remaining causes apart.';
}

function renderFindResult() {
  const res = findState.result;
  if (!res) return null;
  const out = [];

  if (res.status === 'healthy') {
    out.push(h('div', { class: 'note' }, icon('ok'), h('p', null, 'All readings agree with a healthy board.')));
  } else if (res.status === 'unexplained') {
    out.push(h('div', { class: 'note warning' }, icon('warn'), h('p', null, res.text || 'No single fault explains all readings.')));
  } else if (res.text) {
    out.push(h('p', { class: 'hint' }, res.text));
  }

  const badReadings = (res.readings || []).filter((r) => r.status === 'off' || r.status === 'unsure' || r.status === 'error');
  if (badReadings.length) {
    out.push(h('ul', { class: 'reading-notes' }, badReadings.map((r) => {
      const unit = /\bI\(/.test(r.expr) ? 'A' : 'V';
      const detail = r.status === 'off' && typeof r.tolerance === 'number' ? `${r.text} (± ${fmt(r.tolerance, unit, 2)})` : r.text;
      return h('li', { class: r.status === 'error' ? 'bad' : '' }, `${readingLabel(r.expr)}: ${detail}`);
    })));
  }

  if (res.left > 0) {
    out.push(h('p', { class: 'hint search-left' }, `The time ran out: ${res.left} of ${res.total} faults are not calculated yet. Click Find the fault again to go on.`));
  }

  if (findState.rev !== app.state.rev) {
    out.push(h('p', { class: 'hint find-old' }, 'The bench changed after this search. Run Find the fault again to update it.'));
  }

  if (res.coverage && typeof res.coverage.of === 'number') {
    out.push(h('p', { class: 'hint', style: { 'margin-top': '4px' } }, `These readings can see ${res.coverage.seen} of ${res.coverage.of} faults.`));
  }

  const groups = res.groups || [];
  if (groups.length) {
    const shown = groups.slice(0, 8);
    out.push(h('div', { style: { 'margin-top': '6px' } },
      shown.map((g) => h('div', { class: 'fault-group' },
        h('div', { class: 'fault-title' }, g.text),
        !g.fits && g.missed?.length > 0 && h('p', { class: 'hint fault-missed' }, `Does not explain: ${g.missed.map(readingLabel).join(', ')}`),
        g.causes?.length > 0 && h('ul', { class: 'cause-list' }, g.causes.map((c) => h('li', null, c))),
        (g.refs?.length > 0 || g.pads?.length > 0) && h('div', { class: 'fault-links' },
          (g.refs || []).map((ref) => h('button', { class: 'ref', type: 'button', onclick: () => { select({ kind: 'part', ref }, 'link'); openTab('parts', { ref }); } }, ref)),
          (g.pads || []).slice(0, 6).map((pad) => h('button', { class: 'bringup-pad', type: 'button', onclick: () => selectPad(pad) }, pad))))),
      groups.length > shown.length && h('p', { class: 'hint' }, `and ${groups.length - shown.length} more groups.`)));
  }

  const nextList = (res.next || []).slice(0, 3);
  if (nextList.length) {
    const readings = app.state.bench.readings || {};
    out.push(h('div', { style: { 'margin-top': '10px', 'padding-top': '8px', 'border-top': '1px solid var(--line-weak)' } },
      h('h4', { style: { margin: '0 0 4px', 'font-size': '13px', 'font-weight': '600' } }, 'Measure next'),
      nextList.map((item) => {
        const box = numberBox({
          value: readings[item.expr] ?? null,
          unit: item.expr.startsWith('I(') ? 'A' : 'V',
          empty: '',
          title: `Measured ${item.expr}`,
          onChange: (v) => saveReading(item.expr, v),
        });
        return h('div', { class: 'next-item' },
          item.net ? h('button', { class: 'ref', type: 'button', onclick: () => select({ kind: 'net', net: item.net }, 'link') }, netLabel(item.net)) : h('span', { class: 'code' }, item.expr),
          item.pad && h('button', { class: 'bringup-pad', type: 'button', onclick: () => selectPad(item.pad) }, item.pad),
          h('span', { class: 'grow' }),
          box,
          h('span', { class: 'next-why' }, nextWhyText(item)));
      })));
  }

  return h('div', { class: 'study-result' }, out);
}

async function runFind() {
  if (findStarting || findState.row) return;
  findStarting = true;
  view.later();
  const gen = ++findRunId;
  const local = { row: null, error: '' };
  const sync = () => {
    if (gen === findRunId) {
      findState.row = local.row;
      findState.error = local.error;
    }
    view.later();
  };
  let job = null;
  let startRev = app.state.rev;
  try {
    await editBench(() => false);
    if (gen !== findRunId) return;
    if (!Object.keys(app.state.bench.readings || {}).length) return;
    startRev = app.state.rev;
    findStarting = false;
    job = await runStudy(local, sync, '/api/debug/find', { seconds: 60 });
  } finally {
    if (gen === findRunId) {
      findStarting = false;
      findState.row = local.row;
      findState.error = local.error;
      if (local.error) findState.result = null; // it belongs to an older bench or older readings
    }
    view.later();
  }
  if (!job || gen !== findRunId) return;
  findState.result = job.result;
  findState.rev = startRev;
  view.later();
}

function renderFindFault() {
  const hasReadings = Object.keys(app.state.bench.readings || {}).length > 0;
  const findBtn = h('button', {
    class: 'btn primary small',
    type: 'button',
    disabled: Boolean(findState.row) || findStarting,
    onclick: runFind,
  }, 'Find the fault');

  return h('div', { class: 'group' },
    h('header', null, h('h3', null, 'Find the fault'), findBtn),
    !hasReadings && h('p', { class: 'hint' }, 'Type at least one reading above to look for faults.'),
    findState.row,
    findState.error && h('p', { class: 'error-inline' }, findState.error),
    renderFindResult());
}

export async function init(root) {
  view = panel(root, () => [h('p', { class: 'panel-intro' }, 'Compare the real board with the simulation.'), renderBringup(), renderFindFault()]);
  view.draw();
  if (app.tab === 'debug') fetchBringup();
  on('state', view.later);
  on('op', scheduleBringup);
  on('tab', ({ name }) => {
    if (name === 'debug') scheduleBringup();
  });
}
