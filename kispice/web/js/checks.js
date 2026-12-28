// Checks tab: measurement checks and circuit warnings.

import { analysisText, app, currentOf, dialog, dropEntry, editBench, fmt, h, icon, netLabel, numberBox, on, openTab, panel, parseNumber, picker, powerOf, readChecks, report, runStudy, select, voltageOf } from './core.js';

const running = { row: null, error: '' };
let view = null;

const STATUS_BADGE = {
  pass: ['pass', 'good'],
  fail: ['fail', 'bad'],
  unverified: ['in range', ''],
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

function formatLimits(low, high, unit) {
  const [min, max] = [low, high].map((v) => (typeof v === 'string' && !Number.isNaN(parseNumber(v)) ? parseNumber(v) : v));
  const hasMin = typeof min === 'number';
  const hasMax = typeof max === 'number';
  if (hasMin && hasMax) return `${fmt(min, unit, 4)} to ${fmt(max, unit, 4)}`;
  if (hasMin) return `≥ ${fmt(min, unit, 4)}`;
  if (hasMax) return `≤ ${fmt(max, unit, 4)}`;
  return 'no limit';
}

function formatHeatLimits(def) {
  const term = (raw, unit) => {
    const value = typeof raw === 'number' ? raw : parseNumber(raw, unit);
    return Number.isFinite(value) ? fmt(value, unit, 4) : raw;
  };
  const max = def?.max;
  const margin = def?.margin;
  const cap = max == null || max === '' ? 'Part limit' : `≤ ${term(max, 'degC')}`;
  return `${cap} · margin ${term(margin == null || margin === '' ? 0 : margin, 'K')}`;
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
  const savedLabel = existing?.analysis ? analysisText(existing.analysis) : analysisText(app.state.bench.analysis);
  const analysisSel = h('select', {
    'aria-label': 'Analysis',
    value: draft.useSaved ? 'saved' : 'bench',
    onchange: (e) => { draft.useSaved = e.target.value === 'saved'; },
  },
  h('option', { value: 'bench', selected: !draft.useSaved }, 'As the bench'),
  h('option', { value: 'saved', selected: draft.useSaved }, savedLabel));

  const exprErr = h('div', { class: 'error-inline number-error', role: 'alert', id: 'check-expr-error', hidden: true });
  const setExprError = (text) => {
    exprIn.classList.toggle('wrong', Boolean(text));
    if (text) {
      exprIn.setAttribute('aria-invalid', 'true');
      exprIn.setAttribute('aria-describedby', exprErr.id);
      exprErr.textContent = text;
      exprErr.hidden = false;
    } else {
      exprIn.removeAttribute('aria-invalid');
      exprIn.removeAttribute('aria-describedby');
      exprErr.hidden = true;
    }
  };
  exprIn.addEventListener('input', () => { if (exprIn.value.trim()) setExprError(''); });

  const body = h('div', { class: 'panel-form' },
    h('label', null, 'Name'), nameIn,
    h('label', null, 'Expression'), exprIn, exprErr,
    h('label', null, 'Minimum'), minBox,
    h('label', null, 'Maximum'), maxBox,
    h('label', null, 'Analysis'), analysisSel);

  const ok = await dialog({
    title: index >= 0 ? 'Edit check' : 'Add a check',
    body,
    buttons: [{ label: 'Cancel', value: null }, { label: index >= 0 ? 'Save' : 'Add', value: true, kind: 'primary' }],
    validate: () => {
      let first = null;
      if (!exprIn.value.trim()) {
        setExprError('Enter an expression, for example V(+5V).');
        first = exprIn;
      } else {
        setExprError('');
      }
      if (!minBox.validate() && !first) first = minBox;
      if (!maxBox.validate() && !first) first = maxBox;
      if (first) {
        first.focus();
        return false;
      }
      return true;
    },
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

const runAll = async () => (await runStudy(running, view.later, '/api/checks', {})) && readChecks().catch(report);

const partLink = (ref) => h('button', {
  class: 'ref',
  type: 'button',
  onclick: () => {
    select({ kind: 'part', ref }, 'link');
    openTab('parts', { ref });
  },
}, ref);

/** What a check depends on: "Depends on typical numbers of D1, U1." The parts are links to their models. */
function trustText(assumes) {
  const byWhy = new Map();
  for (const { ref, why } of assumes) byWhy.set(why, [...(byWhy.get(why) || []), ref]);
  return h('p', { class: 'check-text', title: 'A check is "pass" when no part is a guess. Give the part a model of its maker, or compare the numbers with the data sheet and confirm them in Parts.' },
    [...byWhy].map(([why, refs]) => [`Not proved, ${why}: `, refs.map((ref, i) => [i > 0 && ', ', partLink(ref)]), '. ']));
}

const heatName = (target) => (target === '*' ? 'Temperatures' : target);

function analysisChoice(existing, draft) {
  const savedLabel = existing?.analysis ? analysisText(existing.analysis) : analysisText(app.state.bench.analysis);
  return h('select', {
    'aria-label': 'Analysis',
    value: draft.useSaved ? 'saved' : 'bench',
    onchange: (e) => { draft.useSaved = e.target.value === 'saved'; },
  },
  h('option', { value: 'bench', selected: !draft.useSaved }, 'As the bench'),
  h('option', { value: 'saved', selected: draft.useSaved }, savedLabel));
}

async function openHeatCheckDialog({ index = -1, initialHeat = '*' } = {}) {
  const existing = index >= 0 ? app.state.bench.checks[index] : null;
  const draft = {
    name: existing?.name || heatName(existing?.heat || initialHeat),
    heat: existing?.heat || initialHeat || '*',
    max: existing?.max ?? null,
    margin: existing ? (existing.margin ?? 0) : 20,
    useSaved: Boolean(existing?.analysis),
  };
  let nameAuto = !existing;

  const nameIn = h('input', {
    type: 'text',
    value: draft.name,
    placeholder: 'Temperatures',
    'aria-label': 'Check name',
    oninput: (e) => {
      draft.name = e.target.value;
      nameAuto = false;
    },
  });
  const partPicker = picker({
    value: draft.heat,
    title: 'Part',
    placeholder: 'All parts',
    options: () => [
      { value: '*', label: 'All parts' },
      ...(app.state.parts || []).map((p) => ({ value: p.ref, label: p.ref, hint: p.value || p.part })),
    ],
    onChange: (value) => {
      draft.heat = value || '*';
      if (nameAuto) {
        draft.name = heatName(draft.heat);
        nameIn.value = draft.name;
      }
    },
  });
  const maxBox = numberBox({
    value: draft.max,
    unit: 'degC',
    empty: 'limit of each part',
    title: 'Highest temperature (degC)',
    onChange: (v) => { draft.max = v === null || v === '' ? null : v; },
  });
  const marginBox = numberBox({
    value: draft.margin,
    unit: 'K',
    empty: '0',
    min: 0,
    title: 'Margin (K)',
    onChange: (v) => { draft.margin = v === null || v === '' ? 0 : v; },
  });
  const analysisSel = analysisChoice(existing, draft);

  const body = h('div', { class: 'panel-form' },
    h('label', null, 'Name'), nameIn,
    h('label', null, 'Part'), partPicker,
    h('label', null, 'Highest temperature (degC)'), maxBox,
    h('label', null, 'Margin (K)'), marginBox,
    h('label', null, 'Analysis'), analysisSel);

  const ok = await dialog({
    title: index >= 0 ? 'Edit temperature limit' : 'Add a temperature limit',
    body,
    buttons: [{ label: 'Cancel', value: null }, { label: index >= 0 ? 'Save' : 'Add', value: true, kind: 'primary' }],
    validate: () => {
      let first = null;
      if (!maxBox.validate() && !first) first = maxBox;
      if (!marginBox.validate() && !first) first = marginBox;
      if (first) {
        first.focus();
        return false;
      }
      return true;
    },
  });
  if (!ok) return;

  const target = draft.heat || '*';
  const entry = { name: nameIn.value.trim() || heatName(target), heat: target };
  if (draft.max !== null && draft.max !== '') entry.max = draft.max;
  entry.margin = draft.margin ?? 0;
  if (draft.useSaved) entry.analysis = structuredClone(existing?.analysis || app.state.bench.analysis);

  editBench((bench) => {
    if (index >= 0) bench.checks[index] = entry;
    else bench.checks.push(entry);
  }).then(() => readChecks()).catch(report);
}

function renderChecksGroup() {
  const rows = app.checks || [];
  const addBtn = h('button', { class: 'btn small', type: 'button', onclick: () => openCheckDialog() }, icon('plus'), 'Add a check');
  const heatBtn = h('button', { class: 'btn small', type: 'button', onclick: () => openHeatCheckDialog() }, icon('plus'), 'Add a temperature limit');
  const runBtn = h('button', { class: 'btn primary small', type: 'button', disabled: !rows.length || Boolean(running.row), onclick: runAll }, 'Run all');

  const items = rows.map((c, index) => {
    const [statusLabel, statusClass] = STATUS_BADGE[c.status] || [c.status || 'new', ''];
    const def = app.state.bench.checks[index];
    const heatRef = c.heat || def?.heat || '';
    const isHeat = Boolean(heatRef);
    const unit = c.unit ?? (isHeat ? 'degC' : guessUnit(c.expr));
    const valText = typeof c.value === 'number' ? fmt(c.value, unit, 4) : 'no data';
    const min = isHeat ? null : (c.min ?? def?.min ?? null);
    const max = c.max ?? def?.max ?? null;
    const exprText = c.expr || (heatRef === '*' ? 'T(all parts)' : `T(${heatRef})`);
    const openHeat = () => {
      openTab('heat', heatRef === '*' ? null : { ref: heatRef });
      if (heatRef !== '*') select({ kind: 'part', ref: heatRef }, 'link');
    };
    const editCheck = () => (isHeat ? openHeatCheckDialog({ index }) : openCheckDialog({ index }));
    const note = isHeat
      ? (c.status === 'unverified' && c.assumes?.length
        ? [c.text?.includes('did not settle') && h('p', { class: 'check-text' }, 'The heat study did not settle.'), trustText(c.assumes)]
        : c.text && h('p', { class: 'check-text' }, c.text))
      : (c.status === 'unverified' && c.assumes?.length ? trustText(c.assumes) : c.status !== 'pass' && c.text && h('p', { class: 'check-text' }, c.text));

    return h('div', { class: 'check-row' },
      h('div', { class: 'check-head' },
        h('span', { class: ['badge', statusClass] }, statusLabel),
        c.stale && h('span', { class: 'badge warn' }, 'old'),
        h('span', { class: 'check-name', title: c.name }, c.name),
        h('span', { class: 'check-actions' },
          isHeat && h('button', { class: 'btn quiet small', type: 'button', title: heatRef === '*' ? 'Open Heat' : `Open ${heatRef} in Heat`, onclick: openHeat }, 'Heat'),
          h('button', { class: 'btn quiet small icon-only', type: 'button', title: `Edit ${c.name}`, onclick: editCheck }, icon('edit')),
          h('button', { class: 'btn quiet small icon-only', type: 'button', title: `Remove ${c.name}`, onclick: () => editBench((b) => dropEntry(b.checks, def)).then(() => readChecks()).catch(report) }, icon('trash')))),
      h('div', { class: 'check-meta' },
        h('span', { class: 'code' }, exprText),
        h('span', { class: 'check-val' }, valText),
         h('span', { class: 'hint' }, isHeat && typeof c.max !== 'number' ? formatHeatLimits(def) : formatLimits(min, max, unit))),
      note);
  });

  return h('div', { class: 'group' },
    h('header', null, h('h3', null, 'Checks'), addBtn, heatBtn, runBtn),
    running.row,
    running.error && h('p', { class: 'error-inline' }, running.error),
    rows.length ? items : h('p', { class: 'hint' }, 'A check is a limit for a measurement, for example V(+5V) between 4.8 and 5.2, or a temperature limit for a part. The command kispice check runs them all, also in CI.'));
}

function refLinks(refs, nets) {
  const nodes = (refs || []).map(partLink);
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

export async function init(root) {
  view = panel(root, () => [renderChecksGroup(), renderWarningsGroup()]);
  view.draw();
  on('state', () => {
    if ((app.state.bench.checks || []).length !== (app.checks || []).length) readChecks().catch(() => {});
    else view.later();
  });
  on('op', view.later);
  on('checks', view.later);
  on('tab', ({ name, detail }) => {
    if (name === 'checks' && detail?.expr) openCheckDialog({ initialExpr: detail.expr });
  });
}
