// "How far can it go" group in the Heat tab: highest ambient or furthest tunable value.

import { api, app, degrees, fmt, h, numberBox, on, picker, runJob, single, stopJob } from './core.js';

/** Run a heat study job showing job.text beside Stop instead of "0 of 1". */
/** The same as runStudy() of core.js, with the text of the step instead of a count. */
export async function runHeatStudy(state, draw, path, body) {
  let job = null;
  const text = h('span', null, 'Starting...');
  const stop = h('button', { class: 'btn small', type: 'button', disabled: true, onclick: () => stopJob(job.id) }, 'Stop');
  state.error = '';
  state.row = h('div', { class: 'progress-row' }, text, stop);
  draw();
  try {
    return await runJob(path, body, {
      progress: (next) => {
        job = next;
        stop.disabled = false;
        text.textContent = job.text || 'Running...';
      },
    });
  } catch (error) {
    if (!error.stopped) state.error = error.message || String(error);
    return null;
  } finally {
    state.row = null;
    draw();
  }
}

const state = {
  what: 'ambient',
  margin: 0,
  result: null,
  loaded: false,
  row: null,
  error: '',
};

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

const TRIAL_BADGE = {
  settled: ['settled', 'good'],
  'over margin': ['over margin', 'warn'],
  'too hot': ['too hot', 'bad'],
  runaway: ['runaway', 'bad'],
  'not settled': ['not settled', 'warn'],
  error: ['error', 'bad'],
};

function tunableLabel(item) {
  const [id, key] = item.path.split('.');
  return key ? `${id} ${KEY_LABELS[key] || key}` : item.label || item.path;
}

function paramLabel(part, param) {
  return param === part.params[0] && param.label !== param.name.toUpperCase() ? part.ref : `${part.ref} ${param.label || param.name}`;
}

function ambientNow() {
  const heatAmb = app.state?.bench?.heat?.ambient;
  if (typeof heatAmb === 'number' && Number.isFinite(heatAmb)) return heatAmb;
  const benchTemp = app.state?.bench?.temperature;
  return typeof benchTemp === 'number' && Number.isFinite(benchTemp) ? benchTemp : 27;
}

function options() {
  const list = [{ value: 'ambient', label: 'Ambient temperature', hint: fmt(ambientNow(), 'degC', 3) }];
  for (const t of app.state?.tunables || []) {
    if (t.path === 'temperature') continue;
    list.push({ value: t.path, label: tunableLabel(t), hint: fmt(t.value, t.unit, 3) });
  }
  for (const p of app.state?.parts || []) {
    for (const param of p.params || []) {
      const value = param === p.params[0] ? p.ref : param.path;
      list.push({ value, label: paramLabel(p, param), hint: fmt(param.value, param.unit, 3) });
    }
  }
  return list;
}

const valText = (value, unit) => {
  if (typeof value !== 'number' || !Number.isFinite(value)) return '—';
  return unit === 'degC' ? fmt(value, 'degC', 4) : fmt(value, unit || '', 3);
};
const tempText = (value) => (typeof value === 'number' && Number.isFinite(value) ? fmt(value, 'degC', 4) : '—');

let lastRedraw = null;

const loadLast = single(async () => {
  try {
    const found = await api('GET', '/api/heat/reach');
    if (found?.ready) state.result = found;
  } catch { /* ignore initial read error */ }
  lastRedraw?.();
});

async function runReach(redraw) {
  const input = document.querySelector('#tab-heat input[aria-label="Value to push to its limit"]');
  const raw = input ? input.value.trim() : '';
  const list = options();
  let what = state.what || 'ambient';
  if (raw) {
    const exact = list.find((o) => o.label === raw || o.value === raw);
    if (exact) what = exact.value;
    else {
      const names = list.map((o) => o.value).slice(0, 12);
      state.error = `Unknown name '${raw}'. Possible names: ${names.join(', ')}${list.length > 12 ? ', ...' : ''}.`;
      redraw();
      return;
    }
  } else if (!list.some((o) => o.value === what)) {
    const names = list.map((o) => o.value).slice(0, 12);
    state.error = `Unknown name '${what}'. Possible names: ${names.join(', ')}${list.length > 12 ? ', ...' : ''}.`;
    redraw();
    return;
  }
  state.what = what;
  const margin = typeof state.margin === 'number' && Number.isFinite(state.margin) ? state.margin : 0;
  const job = await runHeatStudy(state, redraw, '/api/heat/reach', { what, margin });
  if (job) {
    try {
      const found = await api('GET', '/api/heat/reach');
      state.result = found?.ready ? found : job.result;
    } catch {
      state.result = job.result;
    }
    redraw();
  }
}

function renderResult(r) {
  const trials = Array.isArray(r.trials) ? r.trials : [];
  return [
    h('div', { class: 'heat-summary' },
      h('strong', null, degrees(r.summary || '')),
      r.stale && h('span', { class: 'badge warn' }, 'out of date')),
    trials.length > 0 && h('table', { class: 'heat-table' },
      h('thead', null, h('tr', null,
        h('th', { class: 'num' }, 'Value'),
        h('th', null, 'Worst'),
        h('th', { class: 'num' }, 'Temp'),
        h('th', { class: 'num' }, 'Limit'),
        h('th', { class: 'num' }, 'State'))),
      h('tbody', null, trials.map((t) => {
        const [badgeText, badgeClass] = TRIAL_BADGE[t.state] || [t.state || '—', ''];
        return h('tr', null,
          h('td', { class: 'num' }, valText(t.value, r.unit)),
          h('td', { class: 'heat-ref' }, t.worst || '—'),
          h('td', { class: 'num' }, tempText(t.temperature)),
          h('td', { class: 'num' }, tempText(t.limit)),
          h('td', { class: 'heat-state' }, h('span', { class: ['badge', badgeClass] }, badgeText)));
      }))),
    r.notes?.length > 0 && h('div', { class: 'heat-notes' },
      r.notes.map((n) => h('p', { class: 'note' }, degrees(n)))),
  ];
}

export function renderReachGroup(redraw) {
  lastRedraw = redraw;
  if (!state.loaded) {
    state.loaded = true;
    on('tab', ({ name }) => {
      if (name === 'heat') loadLast();
    });
    for (const event of ['state', 'board']) {  // the result can be out of date now
      on(event, () => {
        if (state.result) loadLast();
      });
    }
    if (app.tab === 'heat') loadLast();
  }
  const btn = h('button', {
    class: 'btn primary',
    type: 'button',
    disabled: Boolean(state.row),
    onclick: () => runReach(redraw),
  }, 'Find the limit');

  return h('div', { class: 'group' },
    h('header', null, h('h3', null, 'How far can it go')),
    h('div', { class: 'panel-form' },
      h('label', null, 'Change'),
      picker({ value: state.what, options, free: true, title: 'Value to push to its limit', placeholder: 'ambient or part/source name', onChange: (v) => { state.what = v; } }),
      h('label', null, 'Margin (K)'),
      numberBox({ value: state.margin, title: 'Margin (K)', empty: '0', min: 0, onChange: (v) => { state.margin = v === null ? 0 : v; } })),
    h('div', { class: 'panel-run' }, btn),
    state.row,
    state.error && h('p', { class: 'error-inline' }, state.error),
    ...(state.result ? renderResult(state.result) : []));
}
