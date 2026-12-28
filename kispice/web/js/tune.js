// Tune tab: sliders, variables, sweep, goal seek, tolerances and write-back.

import { bars, histogram, line } from './charts.js';
import { act, allNets, analysisText, api, app, dialog, editBench, editText, fmt, h, icon, numberBox, on, panel, partOf, picker, readRuns, readState, report, runStudy, select, setValue, setValues, single, slider, toast } from './core.js';

let view = null;
let moreValues = false;
let varError = '';
let starFile = null;
let stars = new Set();

// The forms and the results. They stay when the panel is drawn again. circuit is the state of the circuit that a result belongs to.
const sweep = { path: '', low: null, high: null, count: 10, log: true, series: '', row: null, error: '' };
const goal = { expr: '', analysis: '', unit: '', error: '' }; // the measurement of "Find a value" and of "Tolerances"
const seek = { path: '', target: 2, draft: null, raw: null, rawUnit: null, row: null, error: '', result: null, circuit: 0, used: null, stale: false };
let goalRequest = null;
let finding = false;
const effects = { row: null, error: '', result: null, circuit: 0 };
const monte = { count: 100, row: null, error: '', result: null, values: [], circuit: 0 };
const plan = { changes: [], locks: [], chosen: [] }; // chosen: the parts with a tick

const MAIN_KEYS = new Set(['volts', 'limit', 'amps', 'ohms', 'amplitude', 'frequency', 'offset', 'duty']);
const KEY_LABELS = {
  volts: 'voltage',
  limit: 'current limit',
  rout: 'output resistance',
  ramp: 'ramp time',
  duty: 'duty cycle',
  edge: 'edge time',
  ohms: 'resistance',
  amps: 'current',
  low: 'low current',
  high: 'high current',
  width: 'pulse width',
};

const fileName = (path) => path.split(/[/\\]/).at(-1);

// ---- values that the user can change ------------------------------------------------------------------------------------------------

function tunableLabel(item) {
  const [id, key] = item.path.split('.');
  return key ? `${id} ${KEY_LABELS[key] || key}` : item.label || item.path;
}

const paramLabel = (part, param) => (param === part.params[0] && param.label !== param.name.toUpperCase() ? part.ref : `${part.ref} ${param.label || param.name}`);

/** The values that a study can change, as entries for picker(). item has the unit and the range. */
function choices() {
  const entry = (value, label, item) => ({ value, label, hint: fmt(item.value, item.unit, 3), item });
  return [
    ...app.state.tunables.map((t) => entry(t.path, tunableLabel(t), t)),
    ...app.state.parts.flatMap((p) => p.params.map((param) => entry(param === p.params[0] ? p.ref : param.path, paramLabel(p, param), param))),
  ];
}

const choice = (path) => choices().find((c) => c.value === path || c.item.path === path) || null;

// ---- stars: the part values that have a slider here ---------------------------------------------------------------------------------

function saveStars() {
  try {
    localStorage.setItem(`kispice.stars.${app.state.file}`, JSON.stringify([...stars]));
  } catch { /* the browser can refuse to store */ }
}

/** The stars of a new project: the first potentiometer and the resistors at the outputs of op-amps. */
function firstStars() {
  const { parts } = app.state;
  const outputs = new Set(parts.filter((p) => p.kind === 'opamp').flatMap((p) => p.pins.filter((pin) => pin.type === 'output' && pin.net).map((pin) => pin.net)));
  const pot = parts.find((p) => p.kind === 'pot' && p.params.length);
  const near = parts.filter((p) => p.kind === 'R' && p.params.length && p.pins.some((pin) => outputs.has(pin.net)));
  return [pot, ...near.slice(0, 4)].filter(Boolean).map((p) => p.params[0].path);
}

function loadStars() {
  if (app.state.file === starFile) return;
  starFile = app.state.file;
  let saved = null;
  try {
    saved = JSON.parse(localStorage.getItem(`kispice.stars.${starFile}`));
  } catch { /* no access, or a text of another program */ }
  stars = new Set(Array.isArray(saved) ? saved : firstStars());
}

/** The paths of the part values that have a slider in Tune. */
export function starred() {
  loadStars();
  return [...stars];
}

/** Give a part value a slider in Tune, or take the slider away. */
export function toggleStar(path) {
  loadStars();
  if (!stars.delete(path)) stars.add(path);
  saveStars();
  view?.draw();
}

// ---- sliders ------------------------------------------------------------------------------------------------------------------------

function sliderRow(item, label, more = null) {
  return h('div', { class: 'tune-row' }, slider({ ...item, label }, { onReset: item.set ? () => setValue(item.path, null) : null }), more);
}

function starRow(part, param) {
  const name = paramLabel(part, param);
  const label = param.set && param === part.params[0] ? `${name}, schematic ${part.value}` : name;
  return sliderRow(param, label, h('div', { class: 'tune-tools' }, h('button', {
    class: 'btn quiet small icon-only star-btn', type: 'button', 'aria-pressed': 'true', title: `Remove ${name} from Tune`, onclick: () => toggleStar(param.path),
  }, icon('star-on'))));
}

function slidersGroup() {
  const { tunables, bench, parts } = app.state;
  const names = new Set(bench.vars.map((v) => v.name));
  const rows = (test) => tunables.filter(test).map((t) => sliderRow(t, tunableLabel(t)));
  const isMain = (t) => MAIN_KEYS.has(t.path.split('.')[1]);
  const extra = rows((t) => t.path.includes('.') && !isMain(t));
  const values = parts.flatMap((part) => part.params.map((param) => ({ part, param })));
  const changed = values.filter(({ param }) => param.set).map(({ param }) => param.path);
  return h('div', { class: 'group' },
    h('header', null, h('h3', null, 'Sliders'),
      changed.length > 0 && h('button', { class: 'btn quiet small', type: 'button', onclick: () => setValues(Object.fromEntries(changed.map((path) => [path, null]))) }, 'Reset all')),
    rows((t) => names.has(t.path)),
    rows(isMain),
    extra.length > 0 && h('button', {
      class: 'btn quiet small', type: 'button', data: { key: 'more-values' }, 'aria-expanded': String(moreValues), onclick: () => { moreValues = !moreValues; view.draw(); },
    }, moreValues ? 'Fewer values' : 'More values'),
    moreValues && extra,
    values.filter(({ param }) => stars.has(param.path)).map(({ part, param }) => starRow(part, param)),
    rows((t) => t.path === 'temperature'),
    h('p', { class: 'hint' }, 'A star in Parts adds a slider for a part value.'));
}

// ---- variables ----------------------------------------------------------------------------------------------------------------------

function editVars(change) {
  varError = '';
  editBench(change).catch((error) => {
    varError = error.message;
    view.later();
  });
}

/** Change one variable. It is found by its name: its place in the list can be another one now. */
const editVar = (name, change) => editVars((bench) => {
  const found = bench.vars.find((v) => v.name === name);
  if (!found) return false;
  change(found, bench);
});

/** Change a name in all formulas of the bench, for example in "{2*K1}". */
function renameInFormulas(item, from, to) {
  for (const [key, value] of Object.entries(item)) {
    if (typeof value === 'string' && value.trim().startsWith('{')) item[key] = value.replace(/[A-Za-z_]\w*/g, (word) => (word === from ? to : word));
    else if (value && typeof value === 'object') renameInFormulas(value, from, to);
  }
}

function addVariable() {
  editVars((bench) => {
    let n = 1;
    while (bench.vars.some((v) => v.name === `K${n}`)) n++;
    bench.vars.push({ name: `K${n}`, value: 1, low: 0.1, high: 10, label: '', unit: '' });
  });
}

function variableRow({ name, ...item }) {
  const box = (key, title) => numberBox({ value: item[key], title: `${name} ${title}`, onChange: (x) => editVar(name, (v) => { v[key] = x; }) });
  const rename = (e) => {
    const next = e.target.value.trim();
    if (!next) e.target.value = name;
    else if (next !== name) editVar(name, (v, bench) => { v.name = next; renameInFormulas(bench, name, next); });
  };
  return h('div', { class: 'var-row' },
    h('input', { type: 'text', value: name, 'aria-label': `Name of the variable ${name}`, spellcheck: 'false', onchange: rename }),
    box('value', 'value'), box('low', 'low'), box('high', 'high'),
    h('button', { class: 'btn quiet small icon-only', type: 'button', title: `Remove ${name}`, onclick: () => editVar(name, (v, bench) => { bench.vars.splice(bench.vars.indexOf(v), 1); }) }, icon('trash')));
}

function variablesGroup() {
  const { vars } = app.state.bench;
  const name = vars[0]?.name || 'K1';
  return h('div', { class: 'group' },
    h('header', null, h('h3', null, 'Variables'), h('button', { class: 'btn small', type: 'button', onclick: addVariable }, icon('plus'), 'Add a variable')),
    vars.length > 0 && h('div', { class: 'var-head' }, h('span', null, 'Name'), h('span', { class: 'num' }, 'Value'), h('span', { class: 'num' }, 'Low'), h('span', { class: 'num' }, 'High'), h('span', null, '')),
    vars.map(variableRow),
    varError && h('p', { class: 'error-inline' }, varError),
    h('p', { class: 'hint' }, `Write {${name}} or {2*${name}} in any value, then one slider moves all of them.`));
}

// ---- studies ------------------------------------------------------------------------------------------------------------------------

/** Give the forms a start: a resistor at an op-amp, and the output of the circuit. */
function fillForms() {
  const { parts, tunables } = app.state;
  const resistors = parts.filter((p) => p.kind === 'R' && p.params.length);
  const start = (resistors.find((p) => stars.has(p.params[0].path)) || resistors[0])?.ref || tunables.at(-1).path;
  if (!choice(sweep.path)) changeSweep(start);
  if (!choice(seek.path)) seek.path = start;
  if (!goal.expr) {
    const nets = allNets().filter((n) => n !== app.state.ground);
    const net = nets.find((n) => /(^|\/)v?out$/i.test(n)) || nets.find((n) => /out/i.test(n)) || app.sel?.net || nets[0];
    if (!net) return;
    goal.expr = `max(V(${net}))`;
    readGoal();
  }
}

/** Take new facts into a part of the state. The panel is drawn again only when they differ. */
function take(state, news) {
  const before = JSON.stringify(state);
  Object.assign(state, news);
  if (JSON.stringify(state) !== before) view.later();
}

const currentAnalysis = () => app.state.bench?.analysis?.type || '';

/** Find the unit of the measurement, or what is wrong in it. */
function readGoal() {
  const { expr } = goal;
  const analysis = currentAnalysis();
  if (goal.analysis !== analysis) {
    Object.assign(goal, { analysis, unit: '', error: '' });
  }
  if (goalRequest?.expr === expr && goalRequest?.analysis === analysis) return goalRequest.done;
  const request = { expr, analysis };
  goalRequest = request;
  request.done = (async () => {
    let news;
    try {
      const { unit } = await api('GET', `/api/explain?expr=${encodeURIComponent(expr)}`);
      news = { analysis, unit, error: '' };
    } catch (error) {
      news = { analysis, unit: '', error: error.message };
    }
    if (goalRequest !== request) return;
    goalRequest = null;
    Object.assign(goal, news);
    view.later();
  })();
  return request.done;
}

const goalBox = (title) => h('input', {
  type: 'text', class: ['code', goal.error && 'wrong'], value: goal.expr, 'aria-label': title, title: goal.error || title, spellcheck: 'false', autocomplete: 'off',
  onchange: (e) => {
    goal.expr = e.target.value.trim();
    readGoal();
    view.later(); // two boxes show this text
  },
});

const studyButton = (state, label, onclick, kind = '', data = undefined) => h('button', { class: ['btn small', kind], type: 'button', data, disabled: Boolean(state.row), onclick }, label);
const studyState = (state) => [state.row, state.error && h('p', { class: 'error-inline' }, state.error)];
const oldNote = (state) => state.circuit !== app.state.circuit && h('p', { class: 'hint' }, 'The circuit changed after this study.');

/** Run a study that has a result of its own. */
async function study(state, path, body) {
  const { circuit } = app.state;
  const job = await runStudy(state, view.later, path, body);
  if (job) {
    Object.assign(state, { result: job.result, circuit });
    view.later();
  }
  return job;
}

function changeSweep(path) {
  const { low, high, log } = choice(path).item;
  Object.assign(sweep, { path, low, high, log: Boolean(log) });
}

async function runSweep() {
  const { path, low, high, series, count, log } = sweep;
  const job = await runStudy(sweep, view.later, '/api/sweep', { path, low, high, ...(series ? { series } : { count, log }) });
  if (job?.result.failed) toast('warning', `${job.result.failed} steps of the sweep failed. The list of runs has the reason.`);
}

function sweepGroup() {
  const unit = choice(sweep.path)?.item.unit || '';
  const seriesBox = h('select', { 'aria-label': 'Values of the sweep', onchange: (e) => { sweep.series = e.target.value; view.draw(); } },
    ['', 'E12', 'E24', 'E96'].map((s) => h('option', { value: s, selected: s === sweep.series }, s ? `${s} values` : 'Even steps')));
  return h('div', { class: 'group' },
    h('header', null, h('h3', null, 'Sweep')),
    h('div', { class: 'panel-form' },
      h('label', null, 'Change'), picker({ value: sweep.path, options: choices, title: 'Value to sweep', onChange: (path) => { changeSweep(path); view.draw(); } }),
      h('label', null, 'From'), numberBox({ value: sweep.low, unit, title: 'Sweep from', onChange: (v) => { sweep.low = v; } }),
      h('label', null, 'To'), numberBox({ value: sweep.high, unit, title: 'Sweep to', onChange: (v) => { sweep.high = v; } }),
      h('label', null, 'Steps'), h('div', { class: 'inline' }, seriesBox, !sweep.series && [
        numberBox({ value: sweep.count, title: 'Number of steps', min: 2, max: 400, examples: '5, 10, 50', onChange: (v) => { sweep.count = Math.round(v); } }),
        h('label', { class: 'tick' }, h('input', { type: 'checkbox', checked: sweep.log, onchange: (e) => { sweep.log = e.target.checked; } }), 'Log')])),
    h('div', { class: 'panel-run' }, studyButton(sweep, 'Run the sweep', runSweep, 'primary')),
    studyState(sweep),
    h('p', { class: 'hint' }, `Each step runs: ${analysisText(app.state.bench.analysis)}`));
}

function seekResult() {
  const { result } = seek;
  if (!result) return null;
  const { label, item } = choice(result.path) || { label: result.path, item: {} };
  const [x, y] = [(v) => fmt(v, item.unit, 3), (v) => fmt(v, result.unit, 3)];
  const use = async (value) => {
    await setValue(result.path, value);
    await readState();
    await readPlan();
    seek.used = { path: result.path, label, text: editText(value, item.unit) };
    seek.circuit = app.state.circuit; // the result does not depend on the old value
    view.later();
  };
  const used = seek.used && seek.used.path === result.path ? seek.used : null;
  const usedRef = used?.path.split('.')[0];
  const usedChange = usedRef ? plan.changes.find((c) => c.ref === usedRef) : null;
  return h('div', { class: seek.stale ? 'study-result stale' : 'study-result' },
    result.found ? h('p', null, `${label} = ${x(result.value)} gives ${y(result.result)}.`)
      : result.jump ? h('p', { class: 'warn' }, `The result jumps over the target between ${x(result.jump[0])} and ${x(result.jump[1])}.`)
        : h('p', { class: 'warn' }, `The result stays between ${y(result.range[0])} and ${y(result.range[1])}.`),
    result.found && result.others?.length > 0 && h('p', { class: 'hint' },
      result.others.length === 1 ? `Another crossing is near ${x(result.others[0])}.` : `Other crossings are near ${result.others.map(x).join(', ')}.`),
    oldNote(seek),
    result.standard.length > 0 && h('table', null,
      h('thead', null, h('tr', null, h('th', null, 'Series'), h('th', { class: 'num' }, label), h('th', { class: 'num' }, 'Result'), h('th', null, ''))),
      h('tbody', null, result.standard.map((s) => h('tr', null,
        h('td', null, s.series), h('td', { class: 'num' }, x(s.value)), h('td', { class: 'num' }, y(s.result)),
        h('td', { class: 'num' }, h('button', { class: 'btn small', type: 'button', onclick: (e) => act(e.currentTarget, () => use(s.value)) }, `Use ${editText(s.value, item.unit)}`)))))),
    used && usedChange && h('div', { class: 'wb-inline', role: 'status' },
      h('p', { class: 'hint' }, `${used.label} is ${used.text} on the bench. The schematic still has its old value.`),
      h('button', {
        class: 'btn primary small',
        type: 'button',
        disabled: Boolean(usedChange.problem),
        title: usedChange.problem || undefined,
        onclick: (e) => act(e.currentTarget, () => writeBack([usedChange.ref])),
      }, 'Write to the schematic')),
    h('p', { class: 'chart-name' }, `${result.expr} for each ${label}. Dashed: the target.`),
    h('div', { class: 'chart-box' }, line(result.tried, { xUnit: item.unit, yUnit: result.unit, log: Boolean(item.log), target: result.target, mark: result.found ? { x: result.value, y: result.result } : null })));
}

async function runSeek(target) {
  if (finding || seek.row) return;
  const { expr } = goal;
  finding = true;
  try {
    await readGoal();
    if (goal.expr !== expr || goalRequest) return;
    if (goal.error) {
      Object.assign(seek, { error: goal.error, stale: true });
      view.later();
      return;
    }
    if (!target.isConnected) return;
    if (!target.validate()) {
      seek.stale = true;
      target.closest('.group')?.querySelector('.study-result')?.classList.add('stale');
      target.focus();
      return;
    }
    seek.stale = false;
  } finally {
    finding = false;
  }
  seek.used = null;
  return study(seek, '/api/solve', { path: seek.path, expr, target: seek.target });
}

function seekGroup() {
  const analysis = currentAnalysis();
  const unit = () => goalRequest || goal.error || goal.analysis !== analysis ? null : goal.unit;
  const target = numberBox({
    value: seek.target,
    unit,
    min: -Infinity,
    title: 'Target',
    draft: seek.draft,
    raw: seek.raw,
    rawUnit: seek.rawUnit,
    onDraft: (text) => { seek.draft = text; },
    onAccept: (text, name) => { seek.raw = text; seek.rawUnit = name; },
    deferBlurTo: (next) => Boolean(next?.matches?.('[data-key="find-it"]')),
    onChange: (v) => { seek.target = v; },
  });
  return h('div', { class: 'group' },
    h('header', null, h('h3', null, 'Find a value')),
    h('div', { class: 'panel-form' },
      h('label', null, 'Change'), picker({ value: seek.path, options: choices, title: 'Value to find', onChange: (path) => { seek.path = path; } }),
      h('label', null, 'So that'), goalBox('Measurement to reach'),
      h('label', null, 'Is'), target),
    h('div', { class: 'panel-run' }, studyButton(seek, 'Find it', () => runSeek(target), 'primary', { key: 'find-it' })),
    studyState(seek),
    seekResult());
}

function effectsResult() {
  const { result } = effects;
  if (!result) return null;
  const { unit, worst, fixed } = result;
  const good = result.rows.filter((r) => !r.error);
  const bad = result.rows.filter((r) => r.error);
  const rows = good.slice(0, 12).map(({ path, effect }) => {
    const ref = path.split('.')[0];
    return { label: choice(path)?.label || path, value: effect, title: `${path}: ${fmt(effect, unit, 3)}`, onclick: () => partOf(ref) && select({ kind: 'part', ref }, 'link') };
  });
  return h('div', { class: 'study-result' },
    oldNote(effects),
    worst && h('p', null,
      `Worst case: ${fmt(worst[0], unit, 3)} to ${fmt(worst[1], unit, 3)}. Nominal: ${fmt(result.nominal, unit, 3)}. It assumes that the result only rises or only falls with each value.`,
      result.worst_ok === false && ' Nominal is outside this range: the result has a peak inside the tolerances. Run Monte Carlo.'),
    rows.length ? [h('p', { class: 'chart-name' }, `Change of ${result.expr} when the value is at the top of its tolerance.`), h('div', { class: 'chart-box' }, bars(rows, { unit }))]
      : h('p', { class: 'hint' }, 'No part with a tolerance has an effect on this measurement.'),
    good.length > rows.length && h('p', { class: 'hint' }, `${good.length - rows.length} more values have a smaller effect.`),
    bad.length > 0 && h('p', { class: 'hint' }, `No result for ${bad.map((r) => r.path).join(', ')}: ${bad[0].error}`),
    fixed.length > 0 && h('p', { class: 'hint' }, `No tolerance known, held at the typical value: ${fixed.join(', ')}.`));
}

async function runMonteCarlo() {
  const job = await study(monte, '/api/montecarlo', { exprs: [goal.expr], count: monte.count });
  if (!job) return;
  await readRuns();
  monte.values = (app.runs.find((r) => r.id === job.result.run)?.steps || []).map((s) => s.values?.[0]).filter((v) => typeof v === 'number');
  view.later();
}

function monteResult() {
  if (!monte.result) return null;
  const { stats: [s], fixed } = monte.result;
  const value = (v) => fmt(v, s.unit, 4);
  return h('div', { class: 'study-result' },
    oldNote(monte),
    s.count > 0 && [
      h('p', null, `90 % of the results are between ${value(s.p05)} and ${value(s.p95)}.`),
      h('p', { class: 'chart-name' }, `${s.expr} in ${s.count} runs. Line: the mean. Dotted: one sigma.`),
      monte.values.length > 0 && h('div', { class: 'chart-box' }, histogram(monte.values, { unit: s.unit, stats: s })),
      h('p', { class: 'hint' }, `Mean ${value(s.mean)}, sigma ${value(s.sigma)}, lowest ${value(s.low)}, highest ${value(s.high)}. Each value is random inside its tolerance, all values equally likely.`)],
    s.failed > 0 && h('p', { class: 'warn' }, `${s.failed} runs without a result: ${s.problem}`),
    fixed.length > 0 && h('p', { class: 'hint' }, `No tolerance known, held at the typical value: ${fixed.join(', ')}.`));
}

function tolerancesGroup() {
  return h('div', { class: 'group' },
    h('header', null, h('h3', null, 'Tolerances')),
    h('div', { class: 'panel-form' }, h('label', null, 'Measure'), goalBox('Measurement for the tolerances')),
    h('div', { class: 'panel-run' },
      studyButton(effects, 'Which part matters?', () => study(effects, '/api/sensitivity', { expr: goal.expr })),
      studyButton(monte, 'Monte Carlo', runMonteCarlo),
      h('label', { class: 'tick' }, numberBox({ value: monte.count, title: 'Number of Monte Carlo runs', min: 2, max: 2000, onChange: (v) => { monte.count = Math.round(v); } }), 'runs')),
    studyState(effects), effectsResult(),
    studyState(monte), monteResult());
}

// ---- write-back ---------------------------------------------------------------------------------------------------------------------

const readPlan = single(async () => {
  const { changes, locks } = await api('GET', '/api/writeback');
  const known = plan.changes.map((c) => c.ref);
  const good = changes.filter((c) => !c.problem).map((c) => c.ref);
  take(plan, { changes, locks, chosen: good.filter((ref) => plan.chosen.includes(ref) || !known.includes(ref)) });
});

const wantPlan = () => app.tab === 'tune' && readPlan().catch(report);

const joinNames = (names) => (names.length < 2 ? names.join('') : `${names.slice(0, -1).join(', ')} and ${names.at(-1)}`);

function sharedConflicts(refs) {
  const groups = new Map();
  for (const c of plan.changes) {
    if (!refs.includes(c.ref) || c.problem) continue;
    for (const uuid of c.uuids || []) {
      const key = `${c.file}\0${uuid}`;
      if (!groups.has(key)) groups.set(key, { file: c.file, items: [] });
      groups.get(key).items.push(c);
    }
  }
  const seen = new Set();
  const out = [];
  for (const { file, items } of groups.values()) {
    if (new Set(items.map((c) => c.new)).size <= 1) continue;
    const names = [...new Set(items.map((c) => c.ref))].sort();
    const id = `${file}\0${names.join('\0')}`;
    if (seen.has(id)) continue;
    seen.add(id);
    out.push(`${joinNames(names)} share a symbol in ${fileName(file)}. Select one value to write, or give ${names.length === 2 ? 'both' : 'them'} the same value.`);
  }
  return out;
}

async function writeBack(refs) {
  const selected = plan.changes.filter((c) => refs.includes(c.ref));
  const files = [...new Set(selected.map((c) => fileName(c.file)))];
  const alsoByFile = new Map();
  for (const c of selected) {
    const extra = (c.also || []).filter((ref) => !refs.includes(ref));
    if (!extra.length) continue;
    const name = fileName(c.file);
    if (!alsoByFile.has(name)) alsoByFile.set(name, new Set());
    for (const ref of extra) alsoByFile.get(name).add(ref);
  }
  const alsoNotes = [...alsoByFile.entries()].map(([name, set]) => `This also changes ${joinNames([...set].sort())} (same symbol in ${name}).`);
  const ok = await dialog({
    title: 'Write to the schematic',
    body: [`Write ${refs.join(', ')} into ${files.join(', ')}. KiSpice keeps a backup copy first.`, ...alsoNotes].join(' '),
    buttons: [{ label: 'Cancel', value: null }, { label: 'Write', value: true, kind: 'primary' }],
  });
  if (!ok) return;
  const { backup } = await api('POST', '/api/writeback', { refs });
  toast('ok', `Written. Backup: ${fileName(backup)}`);
  await readState();
  await readPlan();
}

function planGroup() {
  if (!plan.changes.length) return null;
  const { chosen } = plan;
  const conflicts = sharedConflicts(chosen);
  const tick = (c) => h('input', {
    type: 'checkbox', disabled: Boolean(c.problem), checked: chosen.includes(c.ref), 'aria-label': `Write ${c.ref}`,
    onchange: (e) => take(plan, { chosen: plan.changes.map((o) => o.ref).filter((ref) => (ref === c.ref ? e.target.checked : chosen.includes(ref))) }),
  });
  return h('div', { class: 'group' },
    h('header', null, h('h3', null, 'Write to the schematic')),
    plan.locks.length > 0 && h('div', { class: 'note warning wb-note' }, icon('warn'), h('p', null, 'KiCad has the schematic open. Close the schematic editor first, or write and then load the file again.')),
    conflicts.map((text) => h('div', { class: 'note error wb-note', role: 'alert' }, icon('warn'), h('p', null, text))),
    plan.changes.map((c) => h('div', { class: 'wb-row' }, tick(c), h('strong', null, c.ref), h('div', { class: 'wb-detail' },
      h('span', null, `${c.old} → ${c.new}`),
      c.also?.length > 0 && h('div', { class: 'wb-also' }, `Also changes ${joinNames(c.also)} (same symbol in ${fileName(c.file)}).`),
      c.problem && h('div', { class: 'wb-problem' }, c.problem)))),
    h('div', { class: 'panel-run' },
      h('button', { class: 'btn primary small', type: 'button', data: { key: 'write' }, disabled: !chosen.length || conflicts.length > 0, title: conflicts[0] || undefined, onclick: (e) => act(e.currentTarget, () => writeBack(chosen)) }, `Write ${chosen.length} ${chosen.length === 1 ? 'value' : 'values'}`)));
}

export async function init(root) {
  view = panel(root, () => {
    loadStars();
    fillForms();
    return [slidersGroup(), planGroup(), variablesGroup(), sweepGroup(), seekGroup(), tolerancesGroup()];
  }, () => {
    const el = document.activeElement;
    return finding || (root.contains(el) && el.getAttribute('aria-label') === 'Target' && el.hasDraft());
  });
  view.draw();
  wantPlan();
  on('state', () => {
    if (goal.expr && goal.analysis !== currentAnalysis()) {
      readGoal();
    }
    view.later();
    wantPlan();
  });
  on('tab', wantPlan);
}
