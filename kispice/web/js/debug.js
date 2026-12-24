// Debug tab: first power-on bringup table and fault finder.

import { api, app, dialog, editBench, fmt, h, icon, netLabel, netOfPin, numberBox, on, openTab, report, runJob, select, showInKiCad, stopJob } from './core.js';

let rootEl = null;
let pending = false;
let bringupRows = [];
let bringupError = '';
let lastFetch = 0;
let fetchTimer = null;
let fetching = false;

const findState = { job: null, progress: '', error: '', result: null };

function isEditing() {
  const el = document.activeElement;
  return Boolean(rootEl && el && rootEl.contains(el) && ['INPUT', 'TEXTAREA', 'SELECT'].includes(el.tagName));
}

function scheduleDraw() {
  if (isEditing()) {
    pending = true;
    return;
  }
  draw();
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

async function fetchBringup() {
  if (fetching) return;
  fetching = true;
  lastFetch = Date.now();
  try {
    const nextRows = await api('GET', '/api/debug/bringup');
    const changed = JSON.stringify(nextRows) !== JSON.stringify(bringupRows) || bringupError !== '';
    bringupRows = nextRows;
    bringupError = '';
    if (changed) scheduleDraw();
  } catch (err) {
    bringupError = err.message || String(err);
    scheduleDraw();
  } finally {
    fetching = false;
  }
}

function formatUnsure(list) {
  if (!Array.isArray(list) || !list.length) return '';
  return `depends on ${list.map((u) => (typeof u === 'string' ? u : `${u.ref} (${u.why || 'typical model'})`)).join(', ')}`;
}

function markIcon(expected, reading, tol) {
  if (reading === null || reading === undefined || typeof expected !== 'number') return null;
  const ok = Math.abs(reading - expected) <= tol;
  return h('span', { class: ok ? 'good' : 'bad', title: ok ? 'Within tolerance' : 'Outside tolerance' }, icon(ok ? 'ok' : 'warn'));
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
      const val = readings[row.expr] ?? null;
      const expText = row.floating ? 'undefined' : typeof row.volts === 'number' ? `${fmt(row.volts, 'V', 3)} ± ${fmt(row.tolerance, '', 2)}` : 'no data';
      const box = numberBox({
        value: val,
        unit: 'V',
        empty: '',
        title: `Measured ${row.expr}`,
        onChange: (v) => saveReading(row.expr, v),
      });
      tbody.append(h('tr', null,
        h('td', { title: row.net }, h('button', { class: 'ref', type: 'button', onclick: () => select({ kind: 'net', net: row.net }, 'link') }, netLabel(row.net))),
        h('td', null, row.pad ? h('button', { class: 'bringup-pad', type: 'button', title: `Select pad ${row.pad}`, onclick: () => selectPad(row.pad) }, row.pad) : ''),
        h('td', { class: 'exp' }, expText),
        h('td', null, box),
        h('td', { class: 'mark' }, markIcon(row.floating ? null : row.volts, val, row.tolerance ?? 0.1))));
      if (row.unsure?.length) {
        tbody.append(h('tr', { class: 'unsure-row' }, h('td', { colspan: 5 }, formatUnsure(row.unsure))));
      }
    }
    sections.push(h('div', { class: 'bringup-group' },
      h('h4', null, groupName),
      h('table', { class: 'bringup-table' }, tbody)));
  }

  // Supply current rows.
  const supplies = app.state.bench.sources || [];
  const supplyRows = [];
  for (const s of supplies) {
    const opS = app.op?.ok ? app.op.supplies?.[s.id] : null;
    const expr = `I(${s.id})`;
    const val = readings[expr] ?? null;
    const expAmps = opS ? opS.amps : undefined;
    const tol = typeof expAmps === 'number' ? Math.max(Math.abs(expAmps) * 0.1, 1e-4) : 1e-3;
    const box = numberBox({
      value: val,
      unit: 'A',
      empty: '',
      title: `Measured ${expr}`,
      onChange: (v) => saveReading(expr, v),
    });
    supplyRows.push(h('tr', null,
      h('td', null, h('span', { class: 'code' }, expr)),
      h('td', null, ''),
      h('td', { class: 'exp' }, typeof expAmps === 'number' ? fmt(expAmps, 'A', 3) : 'no data'),
      h('td', null, box),
      h('td', { class: 'mark' }, markIcon(expAmps, val, tol))));
  }
  if (supplyRows.length) {
    sections.push(h('div', { class: 'bringup-group' },
      h('h4', null, 'Supply currents'),
      h('table', { class: 'bringup-table' }, h('tbody', null, supplyRows))));
  }

  const hasReadings = Object.keys(readings).length > 0;
  const clearBtn = hasReadings && h('button', {
    class: 'btn quiet small',
    type: 'button',
    onclick: async () => {
      const ok = await dialog({
        title: 'Clear the readings',
        body: 'Remove all measured readings from this bench?',
        buttons: [{ label: 'Cancel', value: null }, { label: 'Clear', value: true, kind: 'danger' }],
      });
      if (!ok) return;
      editBench((bench) => { bench.readings = {}; }).catch(report);
    },
  }, 'Clear the readings');

  return h('div', { class: 'group' },
    h('header', null, h('h3', null, 'First power-on'), clearBtn),
    bringupError && h('p', { class: 'error-inline' }, bringupError),
    sections.length ? sections : h('p', { class: 'panel-empty' }, 'Waiting for operating point.'),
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

  if (res.coverage && typeof res.coverage.of === 'number') {
    out.push(h('p', { class: 'hint', style: { 'margin-top': '4px' } }, `These readings can see ${res.coverage.seen} of ${res.coverage.of} faults.`));
  }

  const groups = res.groups || [];
  if (groups.length) {
    const shown = groups.slice(0, 8);
    out.push(h('div', { style: { 'margin-top': '6px' } },
      shown.map((g) => h('div', { class: 'fault-group' },
        h('div', { class: 'fault-title' }, g.text),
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
  findState.error = '';
  findState.progress = 'Searching faults...';
  findState.job = 'pending';
  draw();
  try {
    const job = await runJob('/api/debug/find', { seconds: 60 }, {
      progress: (j) => {
        findState.job = j.id;
        findState.progress = j.total ? `${Math.round(j.done)} of ${Math.round(j.total)} faults` : j.text || 'Searching faults...';
        draw();
      },
    });
    findState.result = job.result;
  } catch (err) {
    if (!err.stopped) findState.error = err.message || String(err);
  } finally {
    findState.job = null;
    findState.progress = '';
    draw();
  }
}

function renderFindFault() {
  const hasReadings = Object.keys(app.state.bench.readings || {}).length > 0;
  const findBtn = h('button', {
    class: 'btn primary small',
    type: 'button',
    disabled: !hasReadings || Boolean(findState.job),
    onclick: runFind,
  }, 'Find the fault');

  return h('div', { class: 'group' },
    h('header', null, h('h3', null, 'Find the fault'), findBtn),
    !hasReadings && h('p', { class: 'hint' }, 'Type at least one reading above to look for faults.'),
    findState.job && h('div', { class: 'progress-row' },
      h('span', null, findState.progress || 'Searching faults...'),
      h('button', { class: 'btn small', type: 'button', onclick: () => stopJob(findState.job) }, 'Stop')),
    findState.error && h('p', { class: 'error-inline' }, findState.error),
    renderFindResult());
}

function draw() {
  if (!rootEl || !app.state) return;
  const scrollTop = rootEl.scrollTop;
  pending = false;
  rootEl.replaceChildren(
    h('p', { class: 'panel-intro' }, 'Compare the real board with the simulation.'),
    renderBringup(),
    renderFindFault());
  rootEl.scrollTop = scrollTop;
}

export async function init(root) {
  rootEl = root;
  root.addEventListener('focusout', () => {
    setTimeout(() => {
      if (pending && !isEditing()) draw();
    }, 0);
  });
  draw();
  if (app.tab === 'debug') fetchBringup();
  on('state', scheduleDraw);
  on('op', scheduleBringup);
  on('tab', ({ name }) => {
    if (name === 'debug') scheduleBringup();
  });
}
