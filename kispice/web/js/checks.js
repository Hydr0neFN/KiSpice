// Checks tab: measurement checks and circuit warnings.

import { app, currentOf, dialog, editBench, fmt, h, icon, netLabel, numberBox, on, openTab, powerOf, readChecks, report, runJob, select, stopJob, voltageOf } from './core.js';

let rootEl = null;
let runJobId = null;
let runError = '';

const STATUS_BADGE = {
  pass: ['pass', 'good'],
  fail: ['fail', 'bad'],
  unverified: ['unverified', 'warn'],
  error: ['error', 'bad'],
  new: ['new', ''],
};

function currentValueOf(expr) {
  const mV = /^V\(([^,)]+)\)$/.exec(expr.trim());
  if (mV) {
    const v = voltageOf(mV[1].trim());
    return typeof v === 'number' ? v : null;
  }
  const mI = /^I\(([^)]+)\)$/.exec(expr.trim());
  if (mI) {
    const target = mI[1].trim();
    const v = target.includes('.') ? currentOf(target) : app.op?.supplies?.[target]?.amps;
    return typeof v === 'number' ? v : null;
  }
  const mP = /^P\(([^)]+)\)$/.exec(expr.trim());
  if (mP) {
    const v = powerOf(mP[1].trim());
    return typeof v === 'number' ? v : null;
  }
  return null;
}

function guessUnit(expr) {
  const t = String(expr || '').trim();
  if (/\bV\(/.test(t)) return 'V';
  if (/\bI\(/.test(t)) return 'A';
  if (/\bP\(/.test(t)) return 'W';
  return '';
}

function formatLimits(min, max, unit) {
  const hasMin = typeof min === 'number';
  const hasMax = typeof max === 'number';
  if (hasMin && hasMax) return `${fmt(min, '', 4)} to ${fmt(max, unit, 4)}`;
  if (hasMin) return `≥ ${fmt(min, unit, 4)}`;
  if (hasMax) return `≤ ${fmt(max, unit, 4)}`;
  return 'no limit';
}

function analysisLabel(analysis) {
  if (!analysis || analysis.type === 'op') return 'Operating point';
  if (analysis.type === 'tran') return `Transient, ${typeof analysis.stop === 'string' ? analysis.stop : fmt(analysis.stop, 's', 3)}`;
  if (analysis.type === 'ac') return `AC, ${fmt(analysis.start, 'Hz', 3)} to ${fmt(analysis.stop, 'Hz', 3)}`;
  if (analysis.type === 'dc') return `DC sweep, ${analysis.source || 'source'}`;
  return analysis.type;
}

async function openCheckDialog({ index = -1, initialExpr = '' } = {}) {
  const existing = index >= 0 ? app.state.bench.checks[index] : null;
  const draft = {
    name: existing?.name || '',
    expr: existing?.expr || initialExpr || '',
    min: existing?.min ?? null,
    max: existing?.max ?? null,
    useSaved: Boolean(existing?.analysis),
  };

  if (!existing && initialExpr) {
    const present = currentValueOf(initialExpr);
    if (typeof present === 'number' && Number.isFinite(present)) {
      const a = Number((present * 0.95).toPrecision(4));
      const b = Number((present * 1.05).toPrecision(4));
      draft.min = Math.min(a, b);
      draft.max = Math.max(a, b);
    }
  }

  const stopEnter = (e) => {
    if (e.key === 'Enter' && !exprIn.value.trim()) {
      e.preventDefault();
      exprIn.focus();
    }
  };
  const nameIn = h('input', { type: 'text', value: draft.name, placeholder: '5 V rail', 'aria-label': 'Check name', oninput: (e) => { draft.name = e.target.value; }, onkeydown: stopEnter });
  const exprIn = h('input', { type: 'text', class: 'code', value: draft.expr, placeholder: 'V(+5V)', 'aria-label': 'Expression', oninput: (e) => { draft.expr = e.target.value; }, onkeydown: stopEnter });
  const minBox = numberBox({ value: draft.min, empty: 'none', title: 'Minimum value', onChange: (v) => { draft.min = typeof v === 'number' ? v : null; } });
  const maxBox = numberBox({ value: draft.max, empty: 'none', title: 'Maximum value', onChange: (v) => { draft.max = typeof v === 'number' ? v : null; } });
  const savedLabel = existing?.analysis ? analysisLabel(existing.analysis) : analysisLabel(app.state.bench.analysis);
  const analysisSel = h('select', {
    'aria-label': 'Analysis',
    value: draft.useSaved ? 'saved' : 'bench',
    onchange: (e) => { draft.useSaved = e.target.value === 'saved'; },
  },
  h('option', { value: 'bench', selected: !draft.useSaved }, 'As the bench'),
  h('option', { value: 'saved', selected: draft.useSaved }, savedLabel));

  const body = h('div', { class: 'panel-form' },
    h('label', null, 'Name'), nameIn,
    h('label', null, 'Expression'), exprIn,
    h('label', null, 'Minimum'), minBox,
    h('label', null, 'Maximum'), maxBox,
    h('label', null, 'Analysis'), analysisSel);

  const ok = await dialog({
    title: index >= 0 ? 'Edit check' : 'Add a check',
    body,
    buttons: [{ label: 'Cancel', value: null }, { label: index >= 0 ? 'Save' : 'Add', value: true, kind: 'primary' }],
  });
  if (!ok) return;

  const expr = exprIn.value.trim();
  if (!expr) return;
  const entry = { name: nameIn.value.trim() || expr, expr, min: draft.min, max: draft.max };
  if (draft.useSaved) entry.analysis = structuredClone(existing?.analysis || app.state.bench.analysis);

  editBench((bench) => {
    if (index >= 0) bench.checks[index] = entry;
    else bench.checks.push(entry);
  }).then(() => readChecks()).catch(report);
}

async function runAll() {
  runError = '';
  runJobId = 'pending';
  draw();
  try {
    await runJob('/api/checks', {}, {
      progress: (j) => {
        runJobId = j.id;
        draw();
      },
    });
    await readChecks();
  } catch (err) {
    if (!err.stopped) runError = err.message || String(err);
  } finally {
    runJobId = null;
    draw();
  }
}

function renderChecksGroup() {
  const rows = app.checks || [];
  const addBtn = h('button', { class: 'btn small', type: 'button', onclick: () => openCheckDialog() }, icon('plus'), 'Add a check');
  const runBtn = h('button', { class: 'btn primary small', type: 'button', disabled: !rows.length || Boolean(runJobId), onclick: runAll }, 'Run all');

  const items = rows.map((c, index) => {
    const [statusLabel, statusClass] = STATUS_BADGE[c.status] || [c.status || 'new', ''];
    const unit = guessUnit(c.expr);
    const valText = typeof c.value === 'number' ? fmt(c.value, unit, 4) : 'no data';
    const def = app.state.bench.checks[index];
    const min = c.min ?? def?.min ?? null;
    const max = c.max ?? def?.max ?? null;

    return h('div', { class: 'check-row' },
      h('div', { class: 'check-head' },
        h('span', { class: ['badge', statusClass], title: c.status === 'unverified' ? c.text : '' }, statusLabel),
        c.stale && h('span', { class: 'badge warn' }, 'old'),
        h('span', { class: 'check-name', title: c.name }, c.name),
        h('span', { class: 'check-actions' },
          h('button', { class: 'btn quiet small icon-only', type: 'button', title: `Edit ${c.name}`, onclick: () => openCheckDialog({ index }) }, icon('edit')),
          h('button', { class: 'btn quiet small icon-only', type: 'button', title: `Remove ${c.name}`, onclick: () => editBench((b) => { b.checks.splice(index, 1); }).then(() => readChecks()).catch(report) }, icon('trash')))),
      h('div', { class: 'check-meta' },
        h('span', { class: 'code' }, c.expr),
        h('span', { class: 'check-val' }, valText),
        h('span', { class: 'hint' }, formatLimits(min, max, unit))),
      c.status !== 'pass' && c.text && h('p', { class: 'check-text' }, c.text));
  });

  return h('div', { class: 'group' },
    h('header', null, h('h3', null, 'Checks'), addBtn, runBtn),
    runJobId && h('div', { class: 'progress-row' },
      h('span', null, 'Running checks...'),
      h('button', { class: 'btn small', type: 'button', onclick: () => stopJob(runJobId) }, 'Stop')),
    runError && h('p', { class: 'error-inline' }, runError),
    rows.length ? items : h('p', { class: 'hint' }, 'A check is a limit for a measurement, for example V(+5V) between 4.8 and 5.2. The command kispice check runs them all, also in CI.'));
}

function refLinks(refs, nets) {
  const nodes = [];
  for (const ref of refs || []) {
    nodes.push(h('button', {
      class: 'ref',
      type: 'button',
      onclick: () => {
        select({ kind: 'part', ref }, 'link');
        openTab('parts', { ref });
      },
    }, ref));
  }
  for (const net of nets || []) {
    nodes.push(h('button', {
      class: 'ref',
      type: 'button',
      onclick: () => select({ kind: 'net', net }, 'link'),
    }, netLabel(net)));
  }
  return nodes.length ? h('div', { class: 'warn-links' }, nodes) : null;
}

function renderWarningsGroup() {
  const items = [];
  for (const p of app.op?.preflight || []) {
    items.push({ level: p.level || 'warning', text: p.text, refs: p.refs, nets: p.nets });
  }
  for (const s of app.op?.stress || []) {
    const text = s.text || `${s.ref} ${s.what}: ${fmt(s.value, s.unit, 3)} (limit ${fmt(s.limit, s.unit, 3)})`;
    items.push({ level: s.level || 'warning', text, refs: s.ref ? [s.ref] : [], nets: [] });
  }
  for (const w of app.op?.warnings || []) {
    items.push({ level: 'warning', text: typeof w === 'string' ? w : w.text || String(w), refs: w?.refs || [], nets: w?.nets || [] });
  }

  return h('div', { class: 'group' },
    h('header', null, h('h3', null, 'Warnings of the circuit')),
    items.length ? items.map((item) => h('div', { class: 'warn-row' },
      h('span', { class: item.level === 'error' ? 'bad' : item.level === 'warning' ? 'warn' : 'hint' }, icon(item.level === 'info' ? 'info' : 'warn')),
      h('div', { class: 'grow' }, h('span', null, item.text), refLinks(item.refs, item.nets))))
      : h('p', { class: 'panel-empty' }, 'No warnings.'));
}

function draw() {
  if (!rootEl || !app.state) return;
  const scrollTop = rootEl.scrollTop;
  rootEl.replaceChildren(renderChecksGroup(), renderWarningsGroup());
  rootEl.scrollTop = scrollTop;
}

export async function init(root) {
  rootEl = root;
  draw();
  on('state', () => {
    if ((app.state.bench.checks || []).length !== (app.checks || []).length) readChecks().catch(() => {});
    else draw();
  });
  on('op', draw);
  on('checks', draw);
  on('tab', ({ name, detail }) => {
    if (name === 'checks' && detail?.expr) openCheckDialog({ initialExpr: detail.expr });
  });
}
