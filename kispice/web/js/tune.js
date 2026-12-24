// Tune tab: sliders, variables, sweep, solve, tolerances (sensitivity and Monte Carlo) and writeback.

import { act, allNets, api, app, dialog, editBench, editText, fmt, h, icon, numberBox, on, partOf, picker, readRuns, readState, report, runJob, select, setValue, slider, stopJob, toast } from './core.js';

let charts = {};
let rootEl = null;
let pending = false;
let showMoreTunables = false;
let varError = '';
let lastStarFile = '';
let starSet = new Set();

// Persistent form and result state so redraws on "state" keep everything intact.
const sweepState = { path: '', low: null, high: null, count: 10, log: true, series: '', job: null, progress: '', error: '' };
const exprState = { expr: '', initialized: false };
const solveState = { path: '', target: 2, job: null, progress: '', error: '', result: null };
const tolState = { count: 100, sensJob: null, sensProgress: '', sensError: '', sensResult: null, mcJob: null, mcProgress: '', mcError: '', mcResult: null, mcValues: [] };
const wbState = { data: null, checked: new Set(), lastFetch: 0, timer: null, fetching: false };

const PRIMARY_TUNABLE_KEYS = new Set(['volts', 'limit', 'amps', 'ohms', 'amplitude', 'frequency', 'offset', 'duty']);
const KEY_LABELS = {
  volts: 'voltage',
  limit: 'current limit',
  rout: 'output resistance',
  ramp: 'ramp time',
  offset: 'offset',
  amplitude: 'amplitude',
  frequency: 'frequency',
  phase: 'phase',
  duty: 'duty cycle',
  edge: 'edge time',
  delay: 'delay',
  ohms: 'resistance',
  amps: 'current',
  low: 'low current',
  high: 'high current',
  width: 'pulse width',
  period: 'period',
};

function starKey() {
  return `kispice.stars.${app.state?.file || ''}`;
}

function defaultStars() {
  const picks = [];
  const parts = app.state?.parts || [];
  const pot = parts.find((p) => /pot|trim/i.test(`${p.part} ${p.description} ${p.title}`) || /^RV\d+/i.test(p.ref));
  if (pot && pot.params.length) picks.push(pot.params[0].path);

  const opAmpNets = new Set();
  for (const p of parts) {
    const isOp = /op.?amp|comparator|tl0|lm358|lm324|lt1001|mcp60|opa|ne553|lm741/i.test(`${p.part} ${p.description} ${p.value} ${p.title}`);
    if (!isOp) continue;
    for (const pin of p.pins) {
      if (pin.type === 'output' && pin.net) opAmpNets.add(pin.net);
    }
  }
  const resistors = parts.filter((p) => p.kind === 'R' && p.params.length && p.pins.some((pin) => opAmpNets.has(pin.net)));
  for (const r of resistors.slice(0, 4)) picks.push(r.params[0].path);
  return picks;
}

function loadStars() {
  const key = starKey();
  if (key === lastStarFile) return;
  lastStarFile = key;
  try {
    const raw = localStorage.getItem(key);
    if (raw === null) {
      const defaults = defaultStars();
      starSet = new Set(defaults);
      localStorage.setItem(key, JSON.stringify([...starSet]));
    } else {
      const list = JSON.parse(raw);
      starSet = new Set(Array.isArray(list) ? list : []);
    }
  } catch {
    starSet = new Set(defaultStars());
  }
}

function saveStars() {
  try {
    localStorage.setItem(starKey(), JSON.stringify([...starSet]));
  } catch { /* storage may be unavailable */ }
}

/** Return the list of starred parameter paths for the current project. */
export function starred() {
  loadStars();
  return [...starSet];
}

/** Add or remove a parameter path from the starred list and redraw Tune. */
export function toggleStar(path) {
  loadStars();
  if (starSet.has(path)) starSet.delete(path);
  else starSet.add(path);
  saveStars();
  if (rootEl) scheduleDraw();
}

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

function humanTunableLabel(item) {
  if (item.path === 'temperature') return 'Temperature';
  const dot = item.path.indexOf('.');
  if (dot > 0) {
    const id = item.path.slice(0, dot);
    const key = item.path.slice(dot + 1);
    return `${id} ${KEY_LABELS[key] || key}`;
  }
  return item.label || item.path;
}

function partParamLabel(part, param) {
  const isMain = part.params[0]?.path === param.path;
  if (isMain) return `${part.ref} ${part.value || param.label || param.name}`;
  return `${part.ref} ${param.label || param.name}`;
}

function allParamOptions() {
  const out = [];
  for (const t of app.state?.tunables || []) {
    out.push({ value: t.path, label: humanTunableLabel(t), hint: fmt(t.value, t.unit, 3), item: t, unit: t.unit });
  }
  for (const p of app.state?.parts || []) {
    for (const param of p.params) {
      const val = param.value;
      out.push({
        value: p.params[0]?.path === param.path ? p.ref : param.path,
        path: param.path,
        label: partParamLabel(p, param),
        hint: fmt(val, param.unit, 3),
        item: param,
        unit: param.unit,
      });
    }
  }
  return out;
}

function findParamMeta(path) {
  for (const t of app.state?.tunables || []) {
    if (t.path === path) return { path: t.path, label: humanTunableLabel(t), unit: t.unit, low: t.low, high: t.high, log: t.log, value: t.value };
  }
  for (const p of app.state?.parts || []) {
    for (const param of p.params) {
      if (param.path === path || (p.params[0]?.path === param.path && p.ref === path)) {
        return { path: param.path, ref: p.ref, label: partParamLabel(p, param), unit: param.unit, low: param.low, high: param.high, log: param.log, value: param.value };
      }
    }
  }
  return null;
}

function analysisText(analysis) {
  if (!analysis || analysis.type === 'op') return 'Operating point';
  if (analysis.type === 'tran') return `Transient, ${typeof analysis.stop === 'string' ? analysis.stop : fmt(analysis.stop, 's', 3)}`;
  if (analysis.type === 'ac') return `AC, ${fmt(analysis.start, 'Hz', 3)} to ${fmt(analysis.stop, 'Hz', 3)}`;
  if (analysis.type === 'dc') return `DC sweep, ${analysis.source || 'source'}`;
  return app.info?.analysis_title || analysis.type;
}

function makeStarredSlider(part, param) {
  const display = { ...param, label: partParamLabel(part, param) };
  const el = slider(display, {
    onReset: param.set ? () => setValue(param.path, null) : null,
  });
  const starBtn = h('button', {
    class: 'btn quiet small icon-only star-btn',
    type: 'button',
    'aria-pressed': 'true',
    title: `Remove ${param.path} from Tune`,
    onclick: () => toggleStar(param.path),
  }, icon('star-on'));
  return h('div', { class: 'tune-row' }, el, h('div', { class: 'tune-tools' }, starBtn));
}

function makeTunableSlider(item) {
  const display = { ...item, label: humanTunableLabel(item) };
  return h('div', { class: 'tune-row' }, slider(display));
}

function renderSliders() {
  loadStars();
  const varNames = new Set((app.state.bench.vars || []).map((v) => v.name));
  const tunables = app.state.tunables || [];
  const vars = [];
  const primary = [];
  const extra = [];
  let temp = null;

  for (const t of tunables) {
    if (t.path === 'temperature') temp = t;
    else if (varNames.has(t.path)) vars.push(t);
    else {
      const key = t.path.includes('.') ? t.path.split('.').slice(1).join('.') : t.path;
      if (PRIMARY_TUNABLE_KEYS.has(key)) primary.push(t);
      else extra.push(t);
    }
  }

  const starredEntries = [];
  for (const p of app.state.parts || []) {
    for (const param of p.params) {
      if (starSet.has(param.path)) starredEntries.push({ part: p, param });
    }
  }

  const changedParams = [];
  for (const p of app.state.parts || []) {
    for (const param of p.params) {
      if (param.set) changedParams.push(param.path);
    }
  }
  const resetAllBtn = changedParams.length > 0 && h('button', {
    class: 'btn quiet small',
    type: 'button',
    onclick: () => {
      for (const path of changedParams) setValue(path, null);
    },
  }, 'Reset all');

  const rows = [];
  for (const t of vars) rows.push(makeTunableSlider(t));
  for (const t of primary) rows.push(makeTunableSlider(t));
  if (extra.length) {
    rows.push(h('div', { style: { padding: '4px 0' } },
      h('button', {
        class: 'btn quiet small',
        type: 'button',
        'aria-expanded': String(showMoreTunables),
        onclick: () => { showMoreTunables = !showMoreTunables; draw(); },
      }, showMoreTunables ? 'Fewer values' : 'More values')));
    if (showMoreTunables) {
      for (const t of extra) rows.push(makeTunableSlider(t));
    }
  }
  for (const { part, param } of starredEntries) rows.push(makeStarredSlider(part, param));
  if (temp) rows.push(makeTunableSlider(temp));

  return h('div', { class: 'group' },
    h('header', null, h('h3', null, 'Sliders'), resetAllBtn),
    rows.length ? rows : h('p', { class: 'panel-empty' }, 'No sliders yet. Star a value in Parts to pin it here.'));
}

function updateVar(index, patch) {
  varError = '';
  editBench((bench) => {
    if (!bench.vars[index]) return false;
    Object.assign(bench.vars[index], patch);
  }).catch((err) => {
    varError = err.message || String(err);
    draw();
  });
}

function addVariable() {
  varError = '';
  const used = new Set((app.state.bench.vars || []).map((v) => v.name));
  let n = 1;
  while (used.has(`K${n}`)) n++;
  editBench((bench) => {
    bench.vars.push({ name: `K${n}`, value: 1, low: 0.1, high: 10, label: '', unit: '' });
  }).catch((err) => {
    varError = err.message || String(err);
    draw();
  });
}

function renderVariables() {
  const vars = app.state.bench.vars || [];
  const addBtn = h('button', { class: 'btn small', type: 'button', onclick: addVariable }, icon('plus'), 'Add a variable');

  const rows = vars.map((v, i) => {
    const nameIn = h('input', {
      type: 'text',
      value: v.name,
      'aria-label': 'Variable name',
      onchange: (e) => updateVar(i, { name: e.target.value.trim() }),
    });
    const valIn = numberBox({ value: v.value, title: `${v.name} value`, onChange: (x) => updateVar(i, { value: x }) });
    const lowIn = numberBox({ value: v.low, title: `${v.name} low`, onChange: (x) => updateVar(i, { low: x }) });
    const highIn = numberBox({ value: v.high, title: `${v.name} high`, onChange: (x) => updateVar(i, { high: x }) });
    const delBtn = h('button', {
      class: 'btn quiet small icon-only',
      type: 'button',
      title: `Remove ${v.name}`,
      onclick: () => {
        varError = '';
        editBench((b) => { b.vars.splice(i, 1); }).catch((err) => { varError = err.message; draw(); });
      },
    }, icon('trash'));
    return h('div', { class: 'var-row' }, nameIn, valIn, lowIn, highIn, delBtn);
  });

  return h('div', { class: 'group' },
    h('header', null, h('h3', null, 'Variables'), addBtn),
    vars.length > 0 && h('div', { class: 'var-head' }, h('span', null, 'Name'), h('span', { class: 'num' }, 'Value'), h('span', { class: 'num' }, 'Low'), h('span', { class: 'num' }, 'High'), h('span', null, '')),
    rows,
    varError && h('p', { class: 'error-inline' }, varError),
    h('p', { class: 'hint', style: { 'margin-top': '6px' } }, 'Write {K1} or {2*K1} in any value.'));
}

function ensureDefaults() {
  if (!sweepState.path) {
    const first = app.state.parts.find((p) => p.kind === 'R' && p.params.length);
    const fallback = app.state.tunables?.[1] || app.state.tunables?.[0];
    const meta = first ? findParamMeta(first.ref) : fallback;
    if (meta) {
      sweepState.path = first ? first.ref : meta.path;
      sweepState.low = meta.low;
      sweepState.high = meta.high;
      sweepState.log = Boolean(meta.log);
    }
  }
  if (!solveState.path) {
    const first = app.state.parts.find((p) => p.kind === 'R' && p.params.length);
    if (first) solveState.path = first.ref;
    else if (app.state.tunables?.[1]) solveState.path = app.state.tunables[1].path;
  }
  if (!exprState.initialized) {
    const nets = allNets();
    const defNet = nets.includes('/OUT') ? '/OUT' : app.sel?.net || nets[0] || '';
    exprState.expr = defNet ? `max(V(${defNet}))` : 'max(V(/OUT))';
    exprState.initialized = true;
  }
}

function renderSweep() {
  ensureDefaults();
  const options = allParamOptions;
  const meta = findParamMeta(sweepState.path);
  const unit = meta?.unit || '';

  const lowBox = numberBox({ value: sweepState.low, unit, title: 'Sweep from', onChange: (v) => { sweepState.low = v; } });
  const highBox = numberBox({ value: sweepState.high, unit, title: 'Sweep to', onChange: (v) => { sweepState.high = v; } });
  const countBox = numberBox({ value: sweepState.count, title: 'Step count', min: 2, max: 500, digits: 4, onChange: (v) => { if (typeof v === 'number') sweepState.count = Math.round(v); } });
  const logTick = h('input', { type: 'checkbox', checked: sweepState.log, onchange: (e) => { sweepState.log = e.target.checked; } });
  const seriesSel = h('select', {
    'aria-label': 'Standard series',
    value: sweepState.series,
    onchange: (e) => { sweepState.series = e.target.value; draw(); },
  }, ['', 'E12', 'E24', 'E96'].map((s) => h('option', { value: s, selected: s === sweepState.series }, s || 'Count')));

  const whatPicker = picker({
    value: sweepState.path,
    options,
    title: 'Parameter to sweep',
    onChange: (val) => {
      sweepState.path = val;
      const m = findParamMeta(val);
      if (m) {
        sweepState.low = m.low;
        sweepState.high = m.high;
        sweepState.log = Boolean(m.log);
      }
      draw();
    },
  });

  const runBtn = h('button', {
    class: 'btn primary small',
    type: 'button',
    disabled: Boolean(sweepState.job),
    onclick: () => runSweep(),
  }, 'Run the sweep');

  return h('div', { class: 'group' },
    h('header', null, h('h3', null, 'Sweep')),
    h('div', { class: 'panel-form' },
      h('label', null, 'Change'), whatPicker,
      h('label', null, 'From'), lowBox,
      h('label', null, 'To'), highBox,
      h('label', null, 'Steps'), h('div', { class: 'inline' }, seriesSel, !sweepState.series && countBox, !sweepState.series && h('label', { class: 'tick' }, logTick, 'Log'))),
    h('div', { class: 'panel-run' }, runBtn),
    sweepState.job && h('div', { class: 'progress-row' },
      h('span', null, sweepState.progress || 'Running sweep...'),
      h('button', { class: 'btn small', type: 'button', onclick: () => stopJob(sweepState.job) }, 'Stop')),
    sweepState.error && h('p', { class: 'error-inline' }, sweepState.error),
    h('p', { class: 'hint', style: { 'margin-top': '6px' } }, `Each step runs: ${analysisText(app.state.bench.analysis)}`));
}

async function runSweep() {
  sweepState.error = '';
  sweepState.progress = 'Starting sweep...';
  const body = { path: sweepState.path, low: sweepState.low, high: sweepState.high };
  if (sweepState.series) body.series = sweepState.series;
  else {
    body.count = sweepState.count;
    body.log = sweepState.log;
  }
  const jobIdBox = { id: null };
  try {
    sweepState.job = 'pending';
    draw();
    const job = await runJob('/api/sweep', body, {
      progress: (j) => {
        jobIdBox.id = j.id;
        sweepState.job = j.id;
        sweepState.progress = j.total ? `${Math.round(j.done)} of ${Math.round(j.total)}` : j.text || 'Running...';
        draw();
      },
    });
    sweepState.job = null;
    sweepState.progress = '';
    if (job.result?.failed) toast('warning', `Sweep finished with ${job.result.failed} failed steps.`);
    else toast('ok', 'Sweep finished.');
    await readRuns();
  } catch (error) {
    sweepState.job = null;
    sweepState.progress = '';
    if (!error.stopped) sweepState.error = error.message || String(error);
  }
  draw();
}

function setSharedExpr(next) {
  exprState.expr = next;
  if (!rootEl) return;
  for (const input of rootEl.querySelectorAll('input[data-shared-expr]')) {
    if (document.activeElement !== input) input.value = next;
  }
}

function sharedExprInput(label) {
  return h('input', {
    type: 'text',
    'data-shared-expr': '1',
    'aria-label': label,
    class: 'code',
    value: exprState.expr,
    oninput: (e) => setSharedExpr(e.target.value),
  });
}

function renderSolveResult() {
  const res = solveState.result;
  if (!res) return null;
  const meta = findParamMeta(res.path);
  const xUnit = meta?.unit || '';
  const yUnit = res.unit || '';
  const lines = [];

  if (res.found) {
    lines.push(h('p', null, `${res.path} = ${fmt(res.value, xUnit, 3)} gives ${fmt(res.result, yUnit, 3)}.`));
  } else if (Array.isArray(res.range) && res.range.length === 2) {
    lines.push(h('p', { class: 'warn' }, `The result stays between ${fmt(res.range[0], yUnit, 3)} and ${fmt(res.range[1], yUnit, 3)}.`));
  } else {
    lines.push(h('p', { class: 'warn' }, 'No value reaches the target.'));
  }

  if (Array.isArray(res.standard) && res.standard.length) {
    lines.push(h('table', null,
      h('thead', null, h('tr', null, h('th', null, 'Series'), h('th', { class: 'num' }, 'Value'), h('th', { class: 'num' }, 'Result'), h('th', null, ''))),
      h('tbody', null, res.standard.map((s) => h('tr', null,
        h('td', null, s.series),
        h('td', { class: 'num' }, fmt(s.value, xUnit, 3)),
        h('td', { class: 'num' }, fmt(s.result, yUnit, 3)),
        h('td', { class: 'num' }, h('button', {
          class: 'btn small',
          type: 'button',
          onclick: async () => {
            await setValue(res.path, s.value);
            readState();
          },
        }, `Use ${editText(s.value, xUnit)}`)))))));
  }

  if (charts.line && Array.isArray(res.tried) && res.tried.length) {
    lines.push(h('div', { class: 'chart-box' },
      charts.line(res.tried, {
        xUnit,
        yUnit,
        log: Boolean(meta?.log),
        target: res.target,
        mark: res.found ? { x: res.value, y: res.result } : null,
      })));
  }

  return h('div', { class: 'study-result' }, lines);
}

function renderSolve() {
  ensureDefaults();
  const meta = findParamMeta(solveState.path);
  const pathPicker = picker({
    value: solveState.path,
    options: allParamOptions,
    title: 'Value to find',
    onChange: (val) => { solveState.path = val; },
  });
  const targetBox = numberBox({
    value: solveState.target,
    title: 'Target value',
    onChange: (v) => { if (typeof v === 'number') solveState.target = v; },
  });
  const btn = h('button', {
    class: 'btn primary small',
    type: 'button',
    disabled: Boolean(solveState.job),
    onclick: () => runSolve(),
  }, 'Find it');

  return h('div', { class: 'group' },
    h('header', null, h('h3', null, 'Find a value')),
    h('div', { class: 'panel-form' },
      h('label', null, 'Change'), pathPicker,
      h('label', null, 'So that'), sharedExprInput('Measurement expression'),
      h('label', null, 'Is'), targetBox),
    h('div', { class: 'panel-run' }, btn),
    solveState.job && h('div', { class: 'progress-row' },
      h('span', null, solveState.progress || 'Searching...'),
      h('button', { class: 'btn small', type: 'button', onclick: () => stopJob(solveState.job) }, 'Stop')),
    solveState.error && h('p', { class: 'error-inline' }, solveState.error),
    renderSolveResult());
}

async function runSolve() {
  solveState.error = '';
  solveState.progress = 'Searching...';
  solveState.job = 'pending';
  draw();
  try {
    const job = await runJob('/api/solve', { path: solveState.path, expr: exprState.expr, target: solveState.target }, {
      progress: (j) => {
        solveState.job = j.id;
        solveState.progress = j.text || 'Searching...';
        draw();
      },
    });
    solveState.result = job.result;
  } catch (error) {
    if (!error.stopped) solveState.error = error.message || String(error);
  } finally {
    solveState.job = null;
    solveState.progress = '';
    draw();
  }
}

function renderTolerances() {
  ensureDefaults();
  const countBox = numberBox({
    value: tolState.count,
    title: 'Monte Carlo runs',
    min: 2,
    max: 5000,
    digits: 4,
    onChange: (v) => { if (typeof v === 'number') tolState.count = Math.round(v); },
  });
  const sensBtn = h('button', {
    class: 'btn small',
    type: 'button',
    disabled: Boolean(tolState.sensJob),
    onclick: () => runSensitivity(),
  }, 'Which part matters?');
  const mcBtn = h('button', {
    class: 'btn small',
    type: 'button',
    disabled: Boolean(tolState.mcJob),
    onclick: () => runMonteCarlo(),
  }, 'Monte Carlo');

  const parts = [
    h('header', null, h('h3', null, 'Tolerances')),
    h('div', { class: 'panel-form' }, h('label', null, 'Measure'), sharedExprInput('Tolerance expression')),
    h('div', { class: 'panel-run' }, sensBtn, mcBtn, countBox),
  ];

  if (tolState.sensJob) {
    parts.push(h('div', { class: 'progress-row' },
      h('span', null, tolState.sensProgress || 'Running sensitivity...'),
      h('button', { class: 'btn small', type: 'button', onclick: () => stopJob(tolState.sensJob) }, 'Stop')));
  }
  if (tolState.sensError) parts.push(h('p', { class: 'error-inline' }, tolState.sensError));
  if (tolState.sensResult) {
    const sr = tolState.sensResult;
    const rows = (sr.rows || []).filter((r) => !r.error).slice(0, 12).map((r) => ({
      label: r.path,
      value: r.effect,
      title: `${r.path}: ${fmt(r.effect, sr.unit, 3)}`,
      onclick: () => {
        const ref = r.path.split('.')[0];
        if (partOf(ref)) select({ kind: 'part', ref }, 'link');
      },
    }));
    const block = [
      Array.isArray(sr.worst) && sr.worst.length === 2 && h('p', null, `Worst case ${fmt(sr.worst[0], sr.unit, 3)} to ${fmt(sr.worst[1], sr.unit, 3)}.`),
      charts.bars && rows.length > 0 && h('div', { class: 'chart-box' }, charts.bars(rows, { unit: sr.unit || '' })),
      sr.fixed?.length > 0 && h('p', { class: 'hint' }, `Held fixed: ${sr.fixed.join(', ')}.`),
    ];
    parts.push(h('div', { class: 'study-result' }, block));
  }

  if (tolState.mcJob) {
    parts.push(h('div', { class: 'progress-row' },
      h('span', null, tolState.mcProgress || 'Running Monte Carlo...'),
      h('button', { class: 'btn small', type: 'button', onclick: () => stopJob(tolState.mcJob) }, 'Stop')));
  }
  if (tolState.mcError) parts.push(h('p', { class: 'error-inline' }, tolState.mcError));
  if (tolState.mcResult) {
    const mr = tolState.mcResult;
    const st = mr.stats?.[0];
    const block = [];
    if (st) {
      if (charts.histogram && tolState.mcValues.length) {
        block.push(h('div', { class: 'chart-box' }, charts.histogram(tolState.mcValues, { stats: st })));
      }
      block.push(h('p', null, `Mean ${fmt(st.mean, '', 4)}, sigma ${fmt(st.sigma, '', 4)}.`));
      block.push(h('p', { class: 'hint' }, `Lowest ${fmt(st.low, '', 4)}, highest ${fmt(st.high, '', 4)}${mr.failed ? `, ${mr.failed} failed` : ''}.`));
    }
    if (mr.fixed?.length) block.push(h('p', { class: 'hint' }, `Held fixed: ${mr.fixed.join(', ')}.`));
    parts.push(h('div', { class: 'study-result' }, block));
  }

  return h('div', { class: 'group' }, parts);
}

async function runSensitivity() {
  tolState.sensError = '';
  tolState.sensProgress = 'Running sensitivity...';
  tolState.sensJob = 'pending';
  draw();
  try {
    const job = await runJob('/api/sensitivity', { expr: exprState.expr }, {
      progress: (j) => {
        tolState.sensJob = j.id;
        tolState.sensProgress = j.total ? `${Math.round(j.done)} of ${Math.round(j.total)}` : j.text || 'Running...';
        draw();
      },
    });
    tolState.sensResult = job.result;
  } catch (error) {
    if (!error.stopped) tolState.sensError = error.message || String(error);
  } finally {
    tolState.sensJob = null;
    tolState.sensProgress = '';
    draw();
  }
}

async function runMonteCarlo() {
  tolState.mcError = '';
  tolState.mcProgress = 'Running Monte Carlo...';
  tolState.mcJob = 'pending';
  draw();
  try {
    const job = await runJob('/api/montecarlo', { exprs: [exprState.expr], count: tolState.count }, {
      progress: (j) => {
        tolState.mcJob = j.id;
        tolState.mcProgress = j.total ? `${Math.round(j.done)} of ${Math.round(j.total)}` : j.text || 'Running...';
        draw();
      },
    });
    tolState.mcResult = job.result;
    await readRuns();
    const run = app.runs.find((r) => r.id === job.result?.run);
    tolState.mcValues = (run?.steps || []).filter((s) => s.ok && Array.isArray(s.values) && typeof s.values[0] === 'number').map((s) => s.values[0]);
  } catch (error) {
    if (!error.stopped) tolState.mcError = error.message || String(error);
  } finally {
    tolState.mcJob = null;
    tolState.mcProgress = '';
    draw();
  }
}

function scheduleWriteback() {
  if (app.tab !== 'tune') return;
  const wait = Math.max(0, 1000 - (Date.now() - wbState.lastFetch));
  if (wbState.timer) return;
  wbState.timer = setTimeout(() => {
    wbState.timer = null;
    if (app.tab === 'tune') fetchWriteback();
  }, wait);
}

async function fetchWriteback() {
  if (wbState.fetching) return;
  wbState.fetching = true;
  wbState.lastFetch = Date.now();
  try {
    const data = await api('GET', '/api/writeback');
    const changed = JSON.stringify(data) !== JSON.stringify(wbState.data);
    const prevRefs = new Set((wbState.data?.changes || []).map((c) => c.ref));
    wbState.data = data;
    const valid = new Set((data.changes || []).filter((c) => !c.problem).map((c) => c.ref));
    for (const ref of [...wbState.checked]) if (!valid.has(ref)) wbState.checked.delete(ref);
    for (const c of data.changes || []) {
      if (!c.problem && !prevRefs.has(c.ref)) wbState.checked.add(c.ref);
    }
    if (changed) scheduleDraw();
  } catch { /* ignore transient fetch errors */ } finally {
    wbState.fetching = false;
  }
}

function renderWriteback() {
  const changes = wbState.data?.changes || [];
  if (!changes.length) return null;
  const locks = wbState.data?.locks || [];
  const selectedRefs = changes.filter((c) => !c.problem && wbState.checked.has(c.ref)).map((c) => c.ref);

  const writeBtn = h('button', {
    class: 'btn primary small',
    type: 'button',
    disabled: !selectedRefs.length,
    onclick: (e) => act(e.currentTarget, async () => {
      const files = [...new Set(changes.filter((c) => selectedRefs.includes(c.ref)).map((c) => c.file.split(/[/\\]/).at(-1)))];
      const ok = await dialog({
        title: 'Write to the schematic',
        body: `Write ${selectedRefs.join(', ')} into ${files.join(', ')}. KiSpice keeps a backup copy first.`,
        buttons: [{ label: 'Cancel', value: null }, { label: 'Write', value: true, kind: 'primary' }],
      });
      if (!ok) return;
      const done = await api('POST', '/api/writeback', { refs: selectedRefs });
      toast('ok', `Written. Backup: ${done.backup.split(/[/\\]/).at(-1)}`);
      wbState.checked.clear();
      await readState();
      fetchWriteback();
    }),
  }, `Write ${selectedRefs.length} ${selectedRefs.length === 1 ? 'value' : 'values'}`);

  return h('div', { class: 'group' },
    h('header', null, h('h3', null, 'Write to the schematic')),
    locks.length > 0 && h('div', { class: 'note warning wb-note' }, icon('warn'), h('p', null, 'KiCad has the schematic open. Close the schematic editor first, or write and then load the file again.')),
    changes.map((c) => h('div', { class: 'wb-row' },
      h('input', {
        type: 'checkbox',
        disabled: Boolean(c.problem),
        checked: !c.problem && wbState.checked.has(c.ref),
        'aria-label': `Write ${c.ref}`,
        onchange: (e) => {
          if (e.target.checked) wbState.checked.add(c.ref);
          else wbState.checked.delete(c.ref);
          draw();
        },
      }),
      h('strong', null, c.ref),
      h('div', { class: 'wb-detail' },
        h('span', null, `${c.old} → ${c.new}`),
        c.problem && h('div', { class: 'wb-problem' }, c.problem)))),
    h('div', { class: 'panel-run' }, writeBtn));
}

function draw() {
  if (!rootEl || !app.state) return;
  const scrollTop = rootEl.scrollTop;
  pending = false;

  const sections = [renderSliders(), renderVariables(), renderSweep(), renderSolve(), renderTolerances()];
  const wb = renderWriteback();
  if (wb) sections.push(wb);

  rootEl.replaceChildren(...sections);
  rootEl.scrollTop = scrollTop;
}

export async function init(root) {
  rootEl = root;
  try {
    charts = await import('./charts.js');
  } catch { /* charts.js is optional */ }
  root.addEventListener('focusout', () => {
    setTimeout(() => {
      if (pending && !isEditing()) draw();
    }, 0);
  });
  draw();
  if (app.tab === 'tune') fetchWriteback();
  on('state', () => {
    scheduleDraw();
    scheduleWriteback();
  });
  on('tab', ({ name }) => {
    if (name === 'tune') scheduleWriteback();
  });
}
