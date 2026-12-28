// The frame of the page: top bar, meter, banner, tabs, splitters and keys.

import * as core from './core.js';
import { act, app, currentRun, dialog, editBench, emit, fmt, fmtVolts, h, icon, netLabel, netMenu, numberBox, on, openTab, panel, partOf, picker, pinsOfNet, reading, report, setLive, setMode, setTheme, setView, startRun, stopJob, toast } from './core.js';
import { TABS } from './tabs.js';
import { openReport } from './report.js';

const $ = (id) => document.getElementById(id);
const stored = (key, fallback) => localStorage.getItem(`kispice.${key}`) ?? fallback;
const store = (key, value) => localStorage.setItem(`kispice.${key}`, value);

// ---- top bar ------------------------------------------------------------------------------------------------------------------------

const ANALYSES = [['op', 'Operating point'], ['tran', 'Transient'], ['ac', 'AC sweep'], ['dc', 'DC sweep']];
const lastUsed = {}; // the settings of each analysis, so that a change of the type does not lose them

const setAnalysis = (changes) => editBench((bench) => {
  lastUsed[bench.analysis.type] = bench.analysis;
  const type = changes.type || bench.analysis.type;
  bench.analysis = { type, ...app.info.analyses[type], ...(type === bench.analysis.type ? bench.analysis : lastUsed[type]), ...changes };
  if (type === 'ac' && !bench.analysis.source) bench.analysis.source = (bench.sources.find((s) => s.type === 'generator') || bench.sources[0])?.id || '';
  if (type === 'dc' && !bench.analysis.source) {
    const first = bench.sources[0] || app.state.parts.filter((p) => p.element === 'V').map((p) => ({ id: p.ref, volts: p.params.find((q) => q.name === 'V')?.value }))[0];
    if (first) Object.assign(bench.analysis, { source: first.id, stop: first.volts || 5 });
  }
}).catch(report);

const SWEPT = { R: 'ohm', V: 'V', I: 'A' }; // the units of the parts that a DC sweep can drive
const letterOf = (part) => (part?.kind === 'R' ? 'R' : part?.element);

/** What an AC or a DC sweep can drive. */
function sweepOptions(type) {
  const { sources, loads } = app.state.bench;
  const list = sources.map((s) => ({ value: s.id, label: s.id, hint: `${s.type} at ${netLabel(s.plus)}` }));
  if (type === 'ac') return list;
  return [...list, ...loads.filter((l) => l.type === 'cc').map((l) => ({ value: l.id, label: l.id, hint: `load at ${netLabel(l.plus)}` })), { value: 'temp', label: 'Temperature', hint: '°C' },
    ...app.state.parts.filter((p) => SWEPT[letterOf(p)] && !p.open).map((p) => ({ value: p.ref, label: p.ref, hint: p.value }))];
}

function analysisFields() {
  const a = app.state.bench.analysis;
  const number = (key, unit, title, min) => numberBox({ value: a[key], unit, title, min, onChange: (v) => setAnalysis({ [key]: v }) });
  const source = (title) => picker({ value: a.source, options: () => sweepOptions(a.type), title, placeholder: a.type === 'ac' && app.state.parts.some((p) => /^[VI]$/.test(p.element)) ? 'schematic' : 'choose', onChange: (v) => setAnalysis({ source: v }) });
  if (a.type === 'tran') return [h('label', null, 'for', number('stop', 's', 'Length of the run', 1e-15))];
  if (a.type === 'ac') return [h('label', null, 'of', source('The supply or generator that gives the AC signal')), h('label', null, 'from', number('start', 'Hz', 'Lowest frequency', 1e-6)), h('label', null, 'to', number('stop', 'Hz', 'Highest frequency', 1e-6))];
  if (a.type === 'dc') {
    const unit = a.source === 'temp' ? 'degC' : SWEPT[letterOf(partOf(a.source))] || (app.state.bench.loads.some((l) => l.id === a.source) ? 'A' : 'V');
    return [h('label', null, 'of', source('What the sweep changes')), h('label', null, 'from', number('start', unit, 'Start value')), h('label', null, 'to', number('stop', unit, 'Stop value')), h('label', null, 'step', number('step', unit, 'Step', 0))];
  }
  return [];
}

async function moreSettings() {
  const { analysis: a, options } = app.state.bench;
  const rows = [];
  const row = (label, control) => rows.push(h('label', null, label), control);
  if (a.type === 'tran') {
    row('Save from', numberBox({ value: a.start, unit: 's', title: 'Save from', min: 0, onChange: (v) => setAnalysis({ start: v }) }));
    row('Longest step', numberBox({ value: a.max_step, unit: 's', title: 'Longest step', empty: 'automatic', min: 1e-18, onChange: (v) => setAnalysis({ max_step: v }) }));
    row('Start', h('label', { class: 'tick' }, h('input', { type: 'checkbox', checked: a.uic, onchange: (e) => setAnalysis({ uic: e.target.checked }) }), 'from 0 V, without the operating point'));
    row('DC sources', h('label', { class: 'tick' }, h('input', { type: 'checkbox', checked: a.startup, onchange: (e) => setAnalysis({ startup: e.target.checked }) }), 'rise from 0 in the first 20 µs'));
  }
  if (a.type === 'ac') row('Points per decade', numberBox({ value: a.points, title: 'Points per decade', min: 1, max: 1000, onChange: (v) => setAnalysis({ points: v }) }));
  const fastHint = h('p', { class: 'hint', style: { margin: '4px 0 0' }, hidden: options.preset !== 'fast' }, 'Fast: check ripple and losses with Precise or a smaller longest step.');
  const setOption = (changes) => editBench((b) => Object.assign(b.options, changes) && undefined).catch(report);
  const presetSelect = h('select', {
    onchange: (e) => {
      fastHint.hidden = e.target.value !== 'fast';
      setOption({ preset: e.target.value });
    },
  }, app.info.presets.map((p) => h('option', { value: p, selected: p === options.preset }, { fast: 'Fast', normal: 'Normal', precise: 'Precise' }[p] || p)));
  row('Accuracy', h('div', null, presetSelect, fastHint));
  row('Parts marked DNP', h('label', { class: 'tick' }, h('input', { type: 'checkbox', checked: options.fit_dnp, onchange: (e) => setOption({ fit_dnp: e.target.checked }) }), 'simulate them too'));
  await dialog({ title: 'Settings of the run', body: h('div', { class: 'fields' }, rows), buttons: [{ label: 'Done', value: true, kind: 'primary' }] });
}

const top = panel($('top'), () => {
  const s = app.state;
  const type = s.bench.analysis.type;
  const running = [...app.jobs.values()].find((j) => j.kind !== 'op');
  document.title = `${s.name} - KiSpice`;
  const view = (id, label, title) => h('button', { 'aria-pressed': String(app.view === id), disabled: id !== 'schematic' && !s.board, title: s.board ? title : 'This project has no PCB file.', onclick: () => setView(id) }, label);
  return [
    h('span', { class: 'brand' }, 'KiSpice'),
    h('span', { class: 'project', title: s.file }, s.name),
    s.pages.length > 1 && h('select', { title: 'Sheet', 'aria-label': 'Sheet', onchange: (e) => core.setSheet(Number(e.target.value)) },
      s.pages.map((p) => h('option', { value: p.index, selected: p.index === app.sheet }, p.path === '/' || p.index === 0 ? `${p.name === '/' ? 'Root sheet' : p.name}` : p.name))),
    h('div', { class: 'seg', role: 'group', 'aria-label': 'View' }, view('schematic', 'Schematic', 'Show the schematic'), view('pcb', 'PCB', 'Show the PCB'), view('both', 'Both', 'Schematic and PCB side by side')),
    h('div', { id: 'analysis' },
      h('select', { title: 'Analysis', 'aria-label': 'Analysis', onchange: (e) => setAnalysis({ type: e.target.value }) }, ANALYSES.map(([id, label]) => h('option', { value: id, selected: id === type }, label))),
      ...analysisFields(),
      h('button', { class: 'btn quiet icon-only', title: 'More settings of the run', onclick: moreSettings }, icon('more'))),
    running
      ? h('button', { class: 'btn primary', id: 'run', data: { key: 'run' }, disabled: !app.online, title: app.online ? running.title : 'The connection to KiSpice is lost.', onclick: () => stopJob(running.id) }, icon('stop'), 'Stop')
      : h('button', { class: 'btn primary', id: 'run', data: { key: 'run' }, disabled: !app.online, title: app.online ? 'Run the analysis (Space)' : 'The connection to KiSpice is lost.', onclick: run }, icon('run'), 'Run'),
    h('button', { class: 'btn', data: { key: 'live' }, 'aria-pressed': String(app.live), disabled: type === 'op', title: type === 'op' ? 'The operating point is always live.' : 'Run again after each change, also while a slider moves', onclick: () => setLive(!app.live) }, icon('live'), 'Live'),
    h('span', { class: 'space' }),
    h('button', { class: 'btn quiet icon-only', title: 'Undo (Ctrl+Z)', disabled: !s.undo, onclick: () => step('undo') }, icon('undo')),
    h('button', { class: 'btn quiet icon-only', title: 'Redo (Ctrl+Shift+Z)', disabled: !s.redo, onclick: () => step('redo') }, icon('redo')),
    app.link.status !== 'off' && h('span', { id: 'link', class: app.link.status, title: app.link.text || { on: 'The PCB editor and this page select together.', other: 'KiCad shows another board.', missing: 'KiSpice cannot reach the PCB editor.' }[app.link.status] }, h('span', null, 'KiCad')),
    h('button', { class: 'btn quiet icon-only', title: 'Light or dark', onclick: () => { setTheme(app.theme === 'dark' ? 'light' : 'dark'); store('theme', app.theme); } }, icon('theme')),
    h('button', { class: 'btn quiet icon-only', title: 'Help (?)', onclick: help }, icon('help')),
  ];
});

const step = (name) => core.api('POST', `/api/${name}`, {}).catch(report);

/** Run the analysis. A failure shows the parts and the messages of the simulator. */
export async function run() {
  if (!app.online || [...app.jobs.values()].some((j) => j.kind === 'run')) return;
  const active = document.activeElement;
  if (active?.matches('#analysis input') && typeof active.validate === 'function') active.validate();
  const bad = document.querySelector('#analysis input[aria-invalid="true"]');
  if (bad) return bad.focus();
  const said = document.querySelector('#said'); // for a screen reader: the curves tell it nothing
  said.textContent = '';
  try {
    const job = await startRun();
    if (job.result?.error) toast('warning', `The run stopped early. ${job.result.error}`);
    else said.textContent = 'Run finished.';
  } catch (error) {
    if (!error.stopped) toast('error', error.message, error.log?.length ? { label: 'Details', action: () => showLog(error) } : null);
  }
}

function showLog({ message, parts = [], log = [], code = '' }) {
  const unexpected = Boolean(code) || /\bE-[0-9a-f]{6}\b/.test(message || '');
  const buttons = unexpected
    ? [{ label: 'Report a problem', value: 'report' }, { label: 'Close', value: true, kind: 'primary' }]
    : [{ label: 'Close', value: true, kind: 'primary' }];
  dialog({
    title: 'The simulator did not finish', wide: true,
    body: h('div', null, h('p', null, message), parts.length > 0 && h('p', { style: { 'margin-top': '8px' } }, 'Parts that the simulator names: ', parts.map((ref) => [refButton(ref), ' '])), h('pre', { class: 'log' }, log.join('\n'))),
    buttons,
  }).then((value) => { if (value === 'report') openReport(); });
}

const refButton = (ref) => h('button', { class: 'ref', type: 'button', onclick: (e) => { e.target.closest('dialog')?.close(''); core.select({ kind: 'part', ref }, 'link'); openTab('parts', { ref }); } }, ref);

function drawProgress() {
  const job = app.online ? [...app.jobs.values()].find((j) => j.kind !== 'op') : null;
  $('progress').hidden = !job;
  if (job) $('progress').style.setProperty('--done', job.total ? Math.min(1, job.done / job.total) : 0.05);
}

// ---- meter ---------------------------------------------------------------------------------------------------------------------------------

const MODES = [['V', 'V', 'Voltage of a net (V)'], ['dV', 'ΔV', 'Voltage between two nets (D)'], ['I', 'I', 'Current into a pin or through a part (I)'], ['P', 'P', 'Power of a part (P)']];
const HINTS = { V: 'Point at a net. Click to plot it, right-click to attach a supply.', dV: 'Click the net for the black lead.', I: 'Point at a pin or at a part. Click to plot its current.', P: 'Point at a part. Click to plot its power.' };

function subject(item) {
  if (item.kind === 'net') {
    const pins = pinsOfNet(item.net);
    return `${netLabel(item.net)}: ${pins.slice(0, 6).map((p) => `${p.ref}.${p.num}`).join(', ')}${pins.length > 6 ? ` and ${pins.length - 6} more` : ''}`;
  }
  const part = partOf(item.ref);
  if (!part) return item.ref || '';
  if (item.kind === 'pin') {
    const pin = part.pins.find((p) => p.num === String(item.num));
    return `${item.ref} pin ${item.num}${pin?.name && pin.name !== '~' ? ` (${pin.name})` : ''}, ${pin?.net ? netLabel(pin.net) : 'not connected'}`;
  }
  return `${part.ref}, ${part.title}`;
}

function buildMeter() {
  const lead = h('button', { class: 'btn small', id: 'lead', hidden: true, title: 'Place the black lead again', onclick: core.liftMinus });
  const attach = h('button', { class: 'btn', title: 'Supply, generator, load, check and more for the selected net', onclick: (e) => { const box = e.currentTarget.getBoundingClientRect(); netMenu(selectedNet(), box.left, box.bottom + 4); } }, icon('plus'), 'Attach');
  $('meter').append(
    h('div', { class: 'seg', role: 'group', 'aria-label': 'What a click measures' }, MODES.map(([id, label, title]) => h('button', { data: { mode: id }, title, onclick: () => setMode(id) }, label))),
    h('output', { id: 'reading' }), h('div', { id: 'subject' }), lead, attach,
    h('button', { class: 'btn', id: 'plot-toggle', title: 'Show or hide the plot', onclick: () => showPlot($('plot').hidden) }, 'Plot'));
  const draw = () => {
    for (const b of $('meter').querySelectorAll('[data-mode]')) b.setAttribute('aria-pressed', String(b.dataset.mode === app.mode));
    lead.hidden = app.mode !== 'dV' || !app.minus;
    if (app.minus) lead.replaceChildren(icon('close'), `Black lead: ${netLabel(app.minus)}`);
    attach.disabled = !selectedNet();
    const item = app.hover || app.sel;
    const found = app.mode === 'dV' && !app.minus ? null : reading(item);
    const box = $('reading');
    box.className = !found ? 'empty-reading' : found.value === null ? found.lost : '';
    box.textContent = !found ? HINTS[app.mode] : found.value === null ? found.lost : found.unit === 'V' ? fmtVolts(found.value, 5, true) : fmt(found.value, found.unit, 5, true);
    $('subject').replaceChildren(...(item ? [found ? h('code', null, found.expr) : '', h('span', { class: 'hint' }, subject(item))] : []));
  };
  for (const name of ['mode', 'hover', 'select', 'op', 'state', 'theme']) on(name, draw);
  draw();
}

function selectedNet() {
  const s = app.sel;
  return s ? s.net || (s.num ? core.netOfPin(s.ref, s.num) : '') : '';
}

// ---- banner -----------------------------------------------------------------------------------------------------------------------------------

const dismissed = new Set();

function bannerContent() {
  const { op, state } = app;
  if (!app.online) return { kind: 'error', text: 'The connection to KiSpice is lost. The page tries again.' };
  if (op && !op.ok && op.error) return { kind: 'error', text: `No operating point. ${op.error}`, parts: op.parts, button: op.log?.length ? ['Details', () => showLog({ message: op.error, parts: op.parts, log: op.log })] : null };
  if (state.suggested) {
    const names = state.unpowered.filter((u) => u.volts).map((u) => netLabel(u.net));
    return { text: `${names.length ? `${names.slice(0, 4).join(', ')}${names.length > 4 ? ' and more' : ''}` : 'Some supply nets'} ${names.length === 1 ? 'has' : 'have'} no supply yet.`, button: [`Add ${state.suggested === 1 ? 'the supply' : `${state.suggested} supplies`}`, (b) => act(b, () => core.api('POST', '/api/supplies', {}))] };
  }
  if (!state.schematic_batteries?.length && !state.bench.sources.some((s) => s.on) && !state.parts.some((p) => p.origin === 'kicad')) {
    return { text: 'Nothing powers this circuit. Select a net, then use Attach.' };
  }
  const bad = op?.preflight?.find((p) => p.level === 'error');
  if (bad) return { kind: 'error', text: bad.text, button: ['Show', () => openTab('checks')] };
  return null;
}

const banner = panel($('banner'), () => {
  const b = bannerContent();
  $('banner').hidden = !b || dismissed.has(b.text);
  if ($('banner').hidden) return [];
  $('banner').className = b.kind || '';
  return [icon('warn'), h('p', null, b.text, (b.parts || []).slice(0, 5).map((ref) => [' ', refButton(ref)])), b.button && h('button', { class: 'btn small', onclick: (e) => b.button[1](e.currentTarget) }, b.button[0]),
    h('button', { class: 'btn quiet small icon-only', title: 'Hide', onclick: () => { dismissed.add(b.text); banner.draw(); } }, icon('close'))];
});

// ---- tabs -------------------------------------------------------------------------------------------------------------------------------------------

const tabs = TABS.map(([id, label]) => {
  const count = h('span', { class: 'count', hidden: true });
  return { id, count, button: h('button', { role: 'tab', id: `for-${id}`, 'aria-controls': `tab-${id}`, onclick: () => openTab(id) }, label, count) };
});
$('tabs').append(...tabs.map((t) => t.button));
$('side').append(...TABS.map(([id]) => h('div', { class: 'panel', id: `tab-${id}`, role: 'tabpanel', hidden: id !== app.tab })));

function drawTabs() {
  const { op, state } = app;
  const failed = app.checks.filter((c) => c.status === 'fail' || c.status === 'error').length + (op?.preflight || []).filter((p) => p.level === 'error').length;
  const warnings = (op?.preflight || []).filter((p) => p.level === 'warning').length + (op?.stress || []).length;
  const issues = state.parts.filter((p) => p.issue).length;
  const counts = { checks: failed + warnings, parts: issues };
  for (const { id, count, button } of tabs) {
    button.setAttribute('aria-selected', String(id === app.tab));
    button.tabIndex = id === app.tab ? 0 : -1;
    count.hidden = !counts[id];
    count.textContent = counts[id] || '';
    count.classList.toggle('bad', id === 'checks' && failed > 0);
    $(`tab-${id}`).hidden = id !== app.tab;
  }
}

function tabKeys(e) {
  const at = TABS.findIndex(([id]) => id === app.tab);
  const next = { ArrowRight: at + 1, ArrowLeft: at - 1, Home: 0, End: TABS.length - 1 }[e.key];
  if (next === undefined) return;
  e.preventDefault();
  openTab(TABS.at(next % TABS.length)[0]);
  $(`for-${app.tab}`).focus();
}

// ---- views, plot and splitters -----------------------------------------------------------------------------------------------------------------------------

function drawViews() {
  const both = app.view === 'both';
  $('sheet').hidden = app.view === 'pcb';
  $('board').hidden = app.view === 'schematic';
  $('split-views').hidden = !both;
  $('views').classList.toggle('both', both);
}

function showPlot(open) {
  $('plot').hidden = !open;
  $('plot-toggle').setAttribute('aria-pressed', String(open));
}

/** Drag a splitter. set(pointer event) changes the size, key keeps it for the next time. */
function splitter(el, set) {
  el.addEventListener('pointerdown', (e) => {
    e.preventDefault();
    el.setPointerCapture(e.pointerId);
    el.classList.add('moving');
    const end = () => {
      el.classList.remove('moving');
      el.removeEventListener('pointermove', set);
    };
    el.addEventListener('pointermove', set);
    el.addEventListener('pointerup', end, { once: true });
    el.addEventListener('pointercancel', end, { once: true });
  });
}

function size(name, value, low, high) {
  const px = `${Math.round(Math.max(low, Math.min(high, value)))}px`;
  document.documentElement.style.setProperty(name, px);
  store(name, px);
}

function buildSplitters() {
  for (const name of ['--side', '--plot']) if (stored(name)) document.documentElement.style.setProperty(name, stored(name));
  $('plot').prepend(h('div', { class: 'splitter y', id: 'split-plot' }));
  splitter($('split-side'), (e) => size('--side', innerWidth - e.clientX, 300, 620));
  splitter($('split-plot'), (e) => size('--plot', $('main').getBoundingClientRect().bottom - e.clientY, 140, innerHeight * 0.65));
  splitter($('split-views'), (e) => {
    const box = $('views').getBoundingClientRect();
    const part = Math.max(0.2, Math.min(0.8, (e.clientX - box.left) / box.width));
    $('views').style.setProperty('--split', `${(part / (1 - part)).toFixed(3)}fr`);
  });
}

// ---- keys and help ------------------------------------------------------------------------------------------------------------------------------------------------

const HELP = [
  ['Point', 'Show the reading under the pointer.'], ['Click', 'Select it and plot it (replaces the last unpinned trace).'], ['Shift + click', 'Keep the present traces and add one more.'], ['Alt + click', 'Measure the power of a part.'],
  ['Right click', 'Attach a supply, a generator or a load to a net.'], ['Double click', 'Show the part in the tab Parts.'], ['Wheel, drag', 'Zoom and move.'], ['V  D  I  P', 'Voltage, difference, current, power.'],
  ['/', 'Open the plot and add a trace.'], ['F', 'Show all.'], ['Space', 'Run the analysis.'], ['Esc', 'Clear the selection.'], ['Ctrl + Z', 'Undo. Ctrl + Shift + Z is redo.'], [`1 to ${TABS.length}`, 'The tabs on the right.'],
];

const GROUP_LABELS = {
  bench: 'Delete bench files (NAME.kispice.json)',
  backups: 'Delete backup folders (kispice-backups/)',
  models: 'Delete model files (kispice-models/, kispice.kicad_sym, sym-lib-table entry)',
};

async function openRemove() {
  let plan;
  try {
    plan = await core.api('GET', '/api/remove');
  } catch (error) {
    report(error);
    return;
  }
  const boxes = new Map();
  const projects = Array.isArray(plan.projects) ? plan.projects : [];
  const optionRows = [];
  for (const key of ['bench', 'backups', 'models']) {
    const withGroup = projects.filter((p) => p.groups && p.groups[key]);
    if (!withGroup.length) continue;
    const refused = withGroup.filter((p) => p.groups[key].refused);
    const allRefused = refused.length === withGroup.length;
    const input = h('input', { type: 'checkbox', checked: false, disabled: allRefused, data: { group: key } });
    boxes.set(key, input);
    const note = refused.length ? h('div', { class: 'hint' }, refused.map((p) => `${p.name}: ${p.groups[key].reason}`).join(' ')) : null;
    const takes = allRefused ? withGroup : withGroup.filter((p) => !p.groups[key].refused);
    const where = takes.length === 1 ? takes[0].name : `${takes.length} projects`;
    optionRows.push(h('div', null, h('label', { class: 'tick' }, input, `${GROUP_LABELS[key]} in ${where}`), note));
  }

  const listItems = (items, render) => (items.length ? h('ul', { class: 'remove-list' }, items.map(render)) : h('p', { class: 'hint' }, 'Nothing.'));
  const goes = [
    ...(plan.remove || []).map((it) => ({ path: it.path, note: it.is_link ? 'symbolic link' : '' })),
    ...(plan.change || []).map((ch) => ({ path: ch.path, note: ch.skip_reason || ch.detail || '' })),
  ];
  const stays = plan.stays || [];
  const body = h('div', { class: 'remove-dialog' },
    h('h3', null, 'What goes'),
    listItems(goes, (it) => h('li', null, h('code', null, it.path), it.note ? h('span', { class: 'hint' }, ` (${it.note})`) : null)),
    h('h3', null, 'What stays'),
    listItems(stays, (it) => h('li', null, h('code', null, it.path), it.reason ? h('span', { class: 'hint' }, ` (${it.reason})`) : null)),
    optionRows.length > 0 && [h('h3', null, 'Optional project files'), h('div', { class: 'remove-options' }, optionRows)],
    (plan.notes || []).map((note) => h('p', { class: 'hint', style: { 'margin-top': '8px' } }, note)));

  const ok = await dialog({
    title: 'Remove KiSpice',
    wide: true,
    body,
    buttons: [{ label: 'Cancel', value: false }, { label: 'Remove', value: true, kind: 'danger' }],
  });
  if (!ok) return;
  const chosen = [...boxes.entries()].filter(([, input]) => input.checked && !input.disabled).map(([key]) => key);
  try {
    const answer = await core.api('POST', '/api/remove', { delete: chosen });
    for (const key of Object.keys(localStorage)) {
      if (key.startsWith('kispice.')) localStorage.removeItem(key);
    }
    location.href = answer.url;
  } catch (error) {
    report(error);
  }
}

const help = async () => {
  const answer = await dialog({
    title: 'How to use the bench',
    body: h('div', null, h('div', { class: 'help' }, HELP.map(([key, text]) => [h('kbd', null, key), h('span', null, text)])),
      h('p', { class: 'hint', style: { 'margin-top': '14px' } }, `KiSpice ${app.info.version}. KiCad ${app.state.kicad}. Numbers: 4.7k, 100n, 1M is mega, 1m is milli.`)),
    buttons: [{ label: 'Report a problem', value: 'report' }, { label: 'Remove KiSpice...', value: 'remove' }, { label: 'Close', value: true, kind: 'primary' }],
  });
  if (answer === 'report') openReport();
  else if (answer === 'remove') openRemove();
};

function keys(e) {
  // A focused row of a table or a chart uses Space and Enter itself.
  if (e.defaultPrevented) return;
  if (document.querySelector('dialog[open], .menu') || e.target.closest?.('input:not([type=range]):not([type=checkbox]), textarea, select')) return;
  const key = e.key.toLowerCase();
  const command = e.ctrlKey || e.metaKey;
  if (command && key === 'z') step(e.shiftKey ? 'redo' : 'undo');
  else if (command && key === 'y') step('redo');
  else if (command && key === 'enter') run();
  else if (command || e.altKey) return;
  else if (key === ' ' && !e.target.closest?.('button, [role=tab], input[type=checkbox], summary')) run();
  else if (key === 'v') setMode('V');
  else if (key === 'd') setMode('dV');
  else if (key === 'i') setMode('I');
  else if (key === 'p') setMode('P');
  else if (key === 'f') emit('fit');
  else if (key === '/') {
    showPlot(true);
    const input = $('plot').querySelector('.plot-add');
    if (input) {
      input.focus();
      input.select();
    }
  } else if (key === '?') help();
  else if (key === 'escape') {
    if (app.minus) core.liftMinus();
    core.select(null);
  } else if (key >= '1' && key <= String(TABS.length)) openTab(TABS[key - 1][0]);
  else return;
  e.preventDefault();
}

// ---- start --------------------------------------------------------------------------------------------------------------------------------------------------------------

async function load(name, root) {
  try {
    const module = await import(`./${name}.js`);
    await module.init(root);
  } catch (error) {
    console.error(error);
    root.append(h('p', { class: 'empty' }, `This part of the page did not start: ${error.message}`));
  }
}

async function boot() {
  core.onReportProblem(openReport);
  const system = matchMedia('(prefers-color-scheme: dark)');
  setTheme(stored('theme', system.matches ? 'dark' : 'light'));
  system.addEventListener('change', () => stored('theme') || setTheme(system.matches ? 'dark' : 'light'));
  const wait = h('p', { class: 'empty' }, 'KiSpice reads the project.');
  $('sheet').append(wait);
  on('closed', () => document.body.append(h('div', { id: 'ended' }, h('h2', null, 'KiSpice has ended'), h('p', { class: 'hint' }, 'Open it again from KiCad or from the terminal. You can close this page.'))));
  try {
    await core.start();
  } catch (error) {
    wait.replaceWith(h('div', { class: 'empty' }, h('p', null, error.message), h('button', { class: 'btn', onclick: () => location.reload() }, 'Try again')));
    return;
  }
  wait.remove();
  top.draw();
  buildMeter();
  buildSplitters();
  drawTabs();
  drawViews();
  banner.draw();
  showPlot(app.runs.length > 0);
  $('tabs').addEventListener('keydown', tabKeys);
  addEventListener('keydown', keys);
  for (const name of ['state', 'sheet', 'view', 'live', 'link', 'online']) on(name, top.later);
  for (const name of ['state', 'op', 'online']) on(name, banner.later);
  on('online', drawProgress);
  for (const name of ['state', 'op', 'checks', 'tab']) on(name, drawTabs);
  on('view', drawViews);
  on('job', (job) => {
    drawProgress();
    const button = $('run');
    if (job.kind !== 'op' && (job.status !== 'running' || button.textContent !== 'Stop')) top.later();
  });
  on('runs', () => {
    if (currentRun() && $('plot').hidden && currentRun().created * 1000 > Date.now() - 4000) showPlot(true);
  });
  await Promise.all([load('sheet', $('sheet')), load('board', $('board')), load('plot', $('plot')), ...TABS.map(([id]) => load(id, $(`tab-${id}`)))]);
  document.body.dataset.ready = 'true';
}

boot();
