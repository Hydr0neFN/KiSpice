// What the page knows, its changes, and the events that tell about them.

import { editText, fmt } from './numbers.js';
import { api, ApiError, INSTANCE, single } from './api.js';
import { report, toast } from './elements.js';

/** What the page knows. Every module reads it, only this file writes it. */
export const app = {
  info: null, // GET /api/info
  state: null, // GET /api/state
  op: null, // GET /api/op
  runs: [], // GET /api/runs
  checks: [], // GET /api/checks
  heat: { ready: false }, // GET /api/heat
  heatMap: false, // show the heat map on the PCB
  emi: { ready: false }, // GET /api/emi
  emiMap: false, // show the magnetic field map on the PCB
  emiLine: null, // index of the selected line in app.emi.lines
  emiView: 'now', // 'now' or 'change'
  emiLoop: null, // index of the selected loop in app.emi.loops
  board: undefined, // GET /api/board, null without a board, undefined before the first use
  link: { status: 'off', text: '' },
  jobs: new Map(), // the running jobs
  online: false,
  mode: 'V', // what a click measures: V, dV, I or P
  minus: '', // the net of the black lead in the mode dV
  view: 'schematic', // schematic, pcb or both
  sheet: 0, // index of the sheet on the page
  tab: 'power',
  sel: null, // {kind: 'net' | 'part' | 'pin', net, ref, num}
  hover: null, // the same form
  traces: [], // {expr, slot, color, moving}
  run: null, // id of the run in the plot
  live: false,
  theme: 'light',
};

export const MAX_TRACES = 10;

// ---- events between the modules ---------------------------------------------------------------------------------------------------

const listeners = new Map();

/** Call fn(data) for each event. Returns a function that ends it. */
export function on(name, fn) {
  if (!listeners.has(name)) listeners.set(name, new Set());
  listeners.get(name).add(fn);
  return () => listeners.get(name).delete(fn);
}

export function emit(name, data) {
  for (const fn of [...(listeners.get(name) || [])]) {
    try {
      fn(data);
    } catch (error) {
      console.error(error);
    }
  }
}

// ---- answers of the server -------------------------------------------------------------------------------------------------------

let parts = new Map();
let nets = new Map();

/** Ask the server if the last heat study still fits: only the server knows which changes count. */
function checkHeat() {
  if (app.heat?.ready) readHeat().catch(report);
  if (app.emi?.ready) readEmi().catch(report);
}

function setState(state) {
  if (app.state && state.rev < app.state.rev) return; // an older answer that came late
  const hadState = Boolean(app.state);
  app.state = state;
  parts = new Map(state.parts.map((p) => [p.ref, p]));
  nets = new Map();
  for (const part of state.parts) {
    for (const pin of part.pins) {
      if (!pin.net) continue;
      if (!nets.has(pin.net)) nets.set(pin.net, []);
      nets.get(pin.net).push({ ref: part.ref, num: pin.num, name: pin.name, type: pin.type });
    }
  }
  if (app.sheet >= state.pages.length) app.sheet = 0;
  if (state.link && state.link.status !== app.link.status) setLink(state.link);
  if (!savingTraces) takeProbes(state.bench.probes);
  emit('state', state);
  if (hadState) checkHeat();
}

export const readState = single(async () => setState(await api('GET', '/api/state')));

export const readOp = single(async () => {
  app.op = await api('GET', '/api/op');
  ramp = null;
  emit('op', app.op);
});

export const readRuns = single(async () => {
  app.runs = await api('GET', '/api/runs');
  if (!app.runs.some((r) => r.id === app.run)) app.run = app.runs.length ? app.runs.at(-1).id : null;
  emit('runs', app.runs);
});

export const readChecks = single(async () => {
  app.checks = await api('GET', '/api/checks');
  emit('checks', app.checks);
});

export const readHeat = single(async () => {
  app.heat = await api('GET', '/api/heat');
  emit('heat', app.heat);
});

export function setHeatMap(on) {
  const next = Boolean(on);
  if (app.heatMap === next) return;
  app.heatMap = next;
  if (next && app.emiMap) {
    app.emiMap = false;
    emit('emi', app.emi);
  }
  emit('heat', app.heat);
}

/** Magnetic field level in dBµA/m (RMS) from a peak field H in A/m. */
export function hToDbua(h) {
  if (typeof h !== 'number' || !Number.isFinite(h) || h <= 0) return -Infinity;
  return 20 * Math.log10(h / Math.SQRT2 / 1e-6);
}

export function fmtField(h) {
  if (typeof h !== 'number' || !Number.isFinite(h) || h <= 0) return 'no data';
  const db = hToDbua(h);
  const a = h >= 1e-2 && h < 1e3 ? `${Number(h.toPrecision(2))}\u00a0A/m` : fmt(h, 'A/m', 2);
  return `${Math.round(db).toString().replace('-', '−')}\u00a0dBµA/m RMS (${a} peak)`;
}

export const fmtDbChange = (d) => {
  if (typeof d !== 'number' || !Number.isFinite(d)) return '—';
  if (Math.abs(d) < 0.05) return '0.0\u00a0dB';
  return `${d > 0 ? '+' : '−'}${Math.abs(d).toFixed(1)}\u00a0dB`;
};

export const hasEmiChange = (emi) => Boolean(emi?.change && !emi.change.refused && Array.isArray(emi.change.lines) && emi.change.lines.some((l) => Array.isArray(l.map)));

function defaultEmiLineIndex(lines) {
  let best = -1;
  let bestPeak = -Infinity;
  let bestFreq = -Infinity;
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (!line || line.refused || !Array.isArray(line.h)) continue;
    const peak = typeof line.peak === 'number' && Number.isFinite(line.peak) ? line.peak : -Infinity;
    const freq = typeof line.freq === 'number' && Number.isFinite(line.freq) ? line.freq : -Infinity;
    if (best < 0 || peak > bestPeak || (peak === bestPeak && freq > bestFreq)) {
      best = i;
      bestPeak = peak;
      bestFreq = freq;
    }
  }
  return best >= 0 ? best : null;
}

export function applyEmiData(data) {
  app.emi = data || { ready: false };
  if (!app.emi.ready) {
    app.emiLine = null;
    app.emiLoop = null;
    app.emiView = 'now';
  } else {
    const lines = app.emi.lines || [];
    const cur = app.emiLine !== null ? lines[app.emiLine] : null;
    if (!cur || cur.refused || !Array.isArray(cur.h)) app.emiLine = defaultEmiLineIndex(lines);
    if (app.emiLoop !== null && !(app.emi.loops || [])[app.emiLoop]) app.emiLoop = null;
    if (app.emiView === 'change' && !hasEmiChange(app.emi)) app.emiView = 'now';
  }
  emit('emi', app.emi);
  return app.emi;
}

export const readEmi = single(async () => {
  try {
    return applyEmiData(await api('GET', '/api/emi'));
  } catch (error) {
    if (error.status === 404) return applyEmiData({ ready: false });
    throw error;
  }
});

export function setEmiMap(on) {
  const next = Boolean(on);
  if (app.emiMap === next) return;
  app.emiMap = next;
  if (next && app.heatMap) {
    app.heatMap = false;
    emit('heat', app.heat);
  }
  emit('emi', app.emi);
}

export function setEmiLine(index) {
  if (app.emiLine === index) return;
  app.emiLine = index;
  emit('emi', app.emi);
}

export function setEmiView(view) {
  const next = view === 'change' ? 'change' : 'now';
  if (app.emiView === next) return;
  app.emiView = next;
  emit('emi', app.emi);
}

export function setEmiLoop(index) {
  if (app.emiLoop === index) return;
  app.emiLoop = index;
  emit('emi', app.emi);
}

export function focusBoard(x, y) {
  emit('board-focus', { x, y });
}

const loadBoard = single(async () => {
  try {
    app.board = await api('GET', '/api/board');
  } catch (error) {
    if (error.status !== 404) throw error;
    app.board = null;
  }
  emit('board', app.board);
  checkHeat();
});

/** Load the PCB at its first use. The event "board" tells about it, also after a change of the file. */
export async function needBoard() {
  if (app.board === undefined) await loadBoard();
  return app.board;
}

const sheets = new Map();

/** Return the click targets of a sheet (GET /api/sheet/N). */
export function sheetData(index) {
  if (!sheets.has(index)) {
    const load = api('GET', `/api/sheet/${index}`);
    load.catch(() => sheets.delete(index));
    sheets.set(index, load);
  }
  return sheets.get(index);
}

/** The address of the picture of a sheet. It changes when the schematic changes. */
export const sheetUrl = (index) => `/api/sheet/${index}/svg?v=${designCount}`;
let designCount = 0;

// ---- changes of the bench -----------------------------------------------------------------------------------------------------------

let queue = Promise.resolve();

/**
 * Change the bench: change(bench) gets a copy and edits it (return false to stop). Edits run one after the other.
 * Resolves to the new state. Rejects with ApiError when the server refuses the bench.
 */
export function editBench(change) {
  const work = async () => {
    for (let tries = 0; ; tries++) {
      const bench = structuredClone(app.state.bench);
      if (change(bench) === false) return app.state;
      try {
        setState(await api('PUT', '/api/bench', { rev: app.state.rev, bench }));
        return app.state;
      } catch (error) {
        if (error.status !== 409 || tries > 2) throw error;
        setState(await api('GET', '/api/state'));
      }
    }
  };
  const result = queue.then(work);
  queue = result.catch(() => {});
  return result;
}

const waiting = new Map();
let sending = null;

/** Set one value, for sliders: one request at a time, and the last value wins. null gives the value of the schematic back. */
export const setValue = (path, value) => setValues({ [path]: value });

/** Set some values in one step: {path: value}. */
export function setValues(changes) {
  for (const [path, value] of Object.entries(changes)) waiting.set(path, value);
  if (!sending) {
    sending = (async () => {
      try {
        while (waiting.size) {
          const next = Object.fromEntries(waiting);
          waiting.clear();
          await api('POST', '/api/set', { changes: next });
        }
      } catch (error) {
        report(error);
        readState();
      } finally {
        sending = null;
      }
    })();
  }
  return sending;
}

/** Change the settings of a part: model, state, params, tolerance (null deletes a setting). */
export async function setPart(ref, changes, everywhere = false) {
  setState(await api('POST', '/api/part', { ref, changes, everywhere }));
  return app.state;
}

let held = 0;
let missed = false;

/** Keep the panels as they are while the user holds a slider: the state is read again after the release. */
export function holdState(hold) {
  held = Math.max(0, held + (hold ? 1 : -1));
  if (!held && missed) {
    missed = false;
    readState();
  }
}

const PREFIXES = { psu: 'PSU', battery: 'BAT', generator: 'SIG', r: 'LOAD', cc: 'LOAD', step: 'LOAD', dmm: 'DMM', scope10: 'SCOPE', scope1: 'SCOPE' };

/** Add a supply, a load or an instrument at a net and show it in the tab Power. Resolves to its id. */
export async function addEntry(group, type, net, more = {}) {
  let id = '';
  await editBench((bench) => {
    const used = new Set(['sources', 'loads', 'instruments'].flatMap((g) => bench[g].map((e) => e.id.toLowerCase())));
    let n = 1;
    while (used.has(`${PREFIXES[type]}${n}`.toLowerCase())) n++;
    id = `${PREFIXES[type]}${n}`;
    const defaults = group === 'instruments' ? {} : structuredClone(app.info[group][type]);
    bench[group].push({ ...defaults, id, type, plus: net, minus: '', on: true, ...more });
  });
  openTab('power', { id });
  return id;
}

/** Guess the voltage from the name of a net: +5V, 3V3, VCC_12V. Returns null when the name holds none. */
export function voltsInName(net) {
  const name = net.split('/').at(-1);
  const found = /(^|[^A-Za-z0-9.])([+-]?)(\d+)(?:V(\d+)|[.,](\d+)\s*V|V)(?![A-Za-z0-9])/i.exec(name);
  if (!found) return null;
  const volts = Number(`${found[3]}.${found[4] || found[5] || 0}`);
  return found[2] === '-' ? -volts : volts;
}

// ---- jobs ---------------------------------------------------------------------------------------------------------------------------

const watchers = new Map();

function onJob(job) {
  if (job.status === 'running') app.jobs.set(job.id, job);
  else app.jobs.delete(job.id);
  emit('job', job);
  const watcher = watchers.get(job.id);
  if (!watcher) return;
  if (job.status === 'running') watcher.progress(job);
  else watcher.finish();
}

/** Start work and wait for its end. Resolves to the finished job, its answer is in job.result. Rejects with ApiError. progress gets the job, also at the start. */
export async function runJob(path, body = {}, { progress = () => {} } = {}) {
  const first = await api('POST', path, body);
  const { id } = first;
  return new Promise((resolve, reject) => {
    let ended = false;
    const finish = async () => {
      if (ended) return;
      try {
        const job = await api('GET', `/api/jobs/${id}`);
        if (job.status === 'running' || ended) return;
        ended = true;
        watchers.delete(id);
        if (job.status === 'done') resolve(job);
        else reject(Object.assign(new ApiError(422, job.status === 'stopped' ? 'Stopped.' : job.text, job.parts, { log: job.log, code: job.code }), { stopped: job.status === 'stopped' }));
      } catch (error) {
        ended = true;
        watchers.delete(id);
        reject(error);
      }
    };
    watchers.set(id, { progress, finish });
    progress(first);
    finish(); // the job can be ready before this line
  });
}

export const stopJob = (id) => api('DELETE', `/api/jobs/${id}`).catch(report);

/** Run the analysis of the bench. A live run replaces the live run before it. */
export async function startRun({ live = false } = {}) {
  await sending;
  await queue;
  return runJob('/api/run', { live });
}

/** The run in the plot, or null. */
export const currentRun = () => app.runs.find((r) => r.id === app.run) || null;

/** True when the circuit changed after the run. */
export const isOld = (run) => run.circuit < app.state.circuit;

export function showRun(id) {
  app.run = id;
  emit('runs', app.runs);
}

export function setLive(live) {
  app.live = live;
  emit('live', live);
  wantLive();
}

let liveWanted = false;
let liveBusy = false;

async function wantLive() {
  if (!app.live || app.state.bench.analysis.type === 'op') return;
  liveWanted = true;
  if (liveBusy) return;
  liveBusy = true;
  try {
    while (liveWanted && app.live) {
      liveWanted = false;
      await startRun({ live: true });
    }
  } catch (error) {
    if (!error.stopped) report(error);
  } finally {
    liveBusy = false;
  }
}

// ---- events of the server --------------------------------------------------------------------------------------------------------------

let circuit = -1;

function setLink(link) {
  app.link = link;
  emit('link', link);
}

function setOnline(online) {
  if (app.online === online) return;
  app.online = online;
  emit('online', online);
}

/** Load everything and follow the events of the server. Resolves after the first load. */
export function start() {
  return new Promise((resolve, reject) => {
    const events = new EventSource('/api/events');
    const hear = (name, fn) => events.addEventListener(name, (e) => fn(JSON.parse(e.data || '{}')));
    const end = () => {
      events.close();
      setOnline(false);
      emit('closed');
    };
    hear('hello', async (hello) => {
      try {
        if (hello.instance !== INSTANCE) {
          end();
          return reject(new ApiError(403, 'This page is no longer connected to its project. Open KiSpice again.'));
        }
        if (app.info && app.info.version !== hello.version) return location.reload();
        app.info = app.info || (await api('GET', '/api/info'));
        await readState();
        circuit = app.state.circuit;
        app.jobs = new Map(app.state.jobs.map((job) => [job.id, job])); // after a new load of the page, or after a lost connection
        for (const watcher of [...watchers.values()]) watcher.finish();
        await Promise.all([readOp(), readRuns(), readChecks(), readHeat()]);
        setOnline(true);
        resolve();
      } catch (error) {
        reject(error);
      }
    });
    hear('state', (data) => {
      if (held) missed = true;
      else readState().catch(report);
      if (data.circuit === circuit) return;
      circuit = data.circuit;
      emit('circuit', circuit);
      checkHeat();
      wantLive();
    });
    hear('design', () => {
      sheets.clear();
      designCount++;
      readState().then(() => emit('sheets')).catch(report);
    });
    hear('board', () => {
      if (app.board !== undefined) loadBoard().catch(report);
      else checkHeat();
    });
    hear('op', () => readOp().catch(report));
    hear('checks', () => readChecks().catch(report));
    hear('job', onJob);
    hear('run', (data) => {
      if (data.id !== null) app.run = data.id;
      readRuns().catch(report);
    });
    hear('note', (data) => toast(data.level, data.text));
    hear('link', setLink);
    hear('select', (data) => {
      const [ref, num] = data.pads.length ? splitPin(data.pads[0]) : [data.refs[0], undefined];
      if (data.nets.length) select({ kind: 'net', net: data.nets[0] }, 'kicad');
      else if (num) select({ kind: 'pin', ref, num, net: netOfPin(ref, num) }, 'kicad');
      else if (ref) select({ kind: 'part', ref }, 'kicad');
      emit('kicad-select', data);
    });
    hear('closed', end);
    events.onerror = () => {
      setOnline(false);
      if (!app.state) reject(new ApiError(0, 'KiSpice does not answer. Start it again from KiCad or from the terminal.'));
    };
  });
}

// ---- parts, nets and values --------------------------------------------------------------------------------------------------------------

export const partOf = (ref) => parts.get(ref) || null;
/** The pins of a net: [{ref, num, name, type}]. */
export const pinsOfNet = (net) => nets.get(net) || [];
export const allNets = () => [...nets.keys()].sort(byName);
export const netOfPin = (ref, num) => partOf(ref)?.pins.find((p) => p.num === String(num))?.net || '';
export const byName = new Intl.Collator('en', { numeric: true }).compare;
/** The name of a net for the reader: "/OUT" is "OUT". A name that KiCad made, such as "Net-(U2A--)", is "U2A (−)": the net at this pin. */
export function netLabel(net) {
  const made = /^(?:Net|unconnected)-\(([^-]+)-(.+)\)$/.exec(net);
  if (!made) return net.replace(/^\//, '');
  const pin = made[2].replace(/(.)-Pad[^-]+$/, '$1').replace(/^Pad(?=.)/, '').replace(/~\{(.+)\}/, '~$1');
  return `${made[1]} (${pin === '-' ? '−' : pin})`;
}

/** The value of a part in the simulation, "75k", when the bench does not use the value of the schematic. Otherwise ''. */
export function ownValue(part) {
  const main = part?.params[0];
  return main?.set && ['R', 'C', 'L'].includes(part.kind) ? editText(main.value) : '';
}

function splitPin(id) {
  const dot = id.lastIndexOf('.');
  return [id.slice(0, dot), id.slice(dot + 1)];
}

/** The voltage of a net at the operating point. null: no defined voltage, see lostWord(). undefined: no data. */
export const voltageOf = (net) => (app.op && app.op.ok ? app.op.voltages[net] : undefined);
/** The current into a pin such as "R1.1", and the power of a part. null: no defined value, because a net floats. undefined: no data. */
export const currentOf = (pin) => (app.op && app.op.ok ? app.op.currents[pin] : undefined);
export const powerOf = (ref) => (app.op && app.op.ok ? app.op.powers[ref] : undefined);
/** Why a net has no voltage: nothing drives it ("floating"), or it depends on such a net ("unknown"). */
export const lostWord = (net) => (app.op?.floating?.includes(net) ? 'floating' : 'unknown');
/** The same as a sentence that tells what to do. */
export function lostText(net) {
  if (lostWord(net) === 'floating') return 'Nothing sets the voltage of this net. Attach a source, or add a pull-up or a pull-down resistor.';
  const causes = (app.op?.depends?.[net] || []).map(netLabel);
  if (!causes.length) return 'A current of 1 pA changes this voltage. A gain is very high, or the circuit has more than one state.';
  const names = causes.length > 2 ? `${causes[0]} and ${causes.length - 1} more nets` : causes.join(' and ');
  return `It depends on ${names}, which ${causes.length > 1 ? 'float' : 'floats'}.`;
}

/** What the meter shows for an item in a mode: {expr, value, unit}, or null when the mode has no value for it. */
export function reading(item, mode = app.mode) {
  if (!item) return null;
  if (mode === 'V' || mode === 'dV') {
    const net = item.net || (item.kind === 'pin' ? netOfPin(item.ref, item.num) : '');
    if (!net) return null;
    const minus = mode === 'dV' ? app.minus : '';
    const [a, b] = [voltageOf(net), minus ? voltageOf(minus) : 0];
    const value = a === undefined || b === undefined ? undefined : a === null || b === null ? null : a - b;
    return { expr: minus ? `V(${net},${minus})` : `V(${net})`, value, unit: 'V', lost: lostWord(a === null ? net : minus) };
  }
  const part = partOf(item.ref);
  if (!part) return null;
  if (mode === 'P') return { expr: `P(${part.ref})`, value: powerOf(part.ref), unit: 'W', lost: 'unknown' };
  if (item.num && !part.two_pin) return { expr: `I(${part.ref}.${item.num})`, value: currentOf(`${part.ref}.${item.num}`), unit: 'A', lost: 'unknown' };
  return part.two_pin ? { expr: `I(${part.ref})`, value: currentOf(`${part.ref}.${part.first}`), unit: 'A', lost: 'unknown' } : null;
}

// ---- selection, mode and traces ------------------------------------------------------------------------------------------------------------

const same = (a, b) => a === b || (a && b && a.kind === b.kind && a.net === b.net && a.ref === b.ref && a.num === b.num);

/** Select a net, a part or a pin (null: nothing). Every module shows it. */
export function select(item, source = '') {
  if (same(item, app.sel) && source !== 'kicad') return;
  app.sel = item;
  emit('select', { item, source });
}

/** Tell which net, part or pin is under the pointer (null: nothing). */
export function hover(item) {
  if (same(item, app.hover)) return;
  app.hover = item;
  emit('hover', item);
}

export function setMode(mode) {
  app.mode = mode;
  app.minus = '';
  emit('mode', mode);
}

/** Take the black lead away, so that the next click places it again. */
export function liftMinus() {
  app.minus = '';
  emit('mode', app.mode);
}

/**
 * A click on a net, a pin or a part: select it and measure it in the present mode.
 * The click moves the free probe. Shift+click adds a probe. Alt+click on a part measures its power.
 */
export function pick(item, event = {}) {
  select(item, 'click');
  const mode = event.altKey && item.ref ? 'P' : app.mode;
  if (mode === 'dV' && !app.minus) {
    const net = item.net || netOfPin(item.ref, item.num);
    if (net) {
      app.minus = net;
      emit('mode', app.mode);
    }
    return;
  }
  const found = reading(item, mode);
  if (found && !(mode === 'dV' && item.net === app.minus)) probe(found.expr, { add: event.shiftKey });
}

const trace = (expr, slot, moving) => ({
  expr,
  slot,
  moving,
  get color() {
    return cssVar(`--trace-${slot + 1}`);
  },
});

function freeSlot(list) {
  let slot = 0;
  while (list.some((t) => t.slot === slot)) slot++;
  return slot;
}

let savingTraces = 0;

/** Take the traces of the bench file. */
function takeProbes(exprs) {
  if (exprs.length === app.traces.length && exprs.every((e, i) => app.traces[i].expr === e)) return;
  const list = [];
  for (const expr of exprs.slice(0, MAX_TRACES)) {
    const old = app.traces.find((t) => t.expr === expr);
    const taken = old && !list.some((t) => t.slot === old.slot);
    list.push(trace(expr, taken ? old.slot : freeSlot([...list, ...app.traces]), taken ? old.moving : false));
  }
  app.traces = list;
  emit('traces', list);
}

async function saveTraces(list) {
  app.traces = list;
  emit('traces', list);
  savingTraces++;
  try {
    await editBench((bench) => {
      bench.probes = app.traces.map((t) => t.expr);
    });
  } catch (error) {
    report(error);
  } finally {
    savingTraces--;
  }
}

const normTraceExpr = (expr) => String(expr).replace(/\s+/g, '').replace(/([,(])\//g, '$1');
export const hasTrace = (expr) => app.traces.some((t) => normTraceExpr(t.expr) === normTraceExpr(expr));

/** Show an expression in the plot. It takes the place of the free probe, or it is one more trace with add. */
export async function probe(expr, { add = false } = {}) {
  if (hasTrace(expr)) return;
  const list = add ? app.traces.map((t) => trace(t.expr, t.slot, false)) : app.traces.filter((t) => !t.moving);
  if (list.length >= MAX_TRACES) {
    toast('info', `The plot holds ${MAX_TRACES} traces. Remove one first.`);
    return;
  }
  await saveTraces([...list, trace(expr, freeSlot(list), true)]);
  if (!app.runs.length && app.state.bench.analysis.type !== 'op' && !app.jobs.size) startRun().catch(report);
}

export const removeTrace = (expr) => saveTraces(app.traces.filter((t) => t.expr !== expr));
/** Keep a trace: the next click does not take its place. */
export const keepTrace = (expr) => saveTraces(app.traces.map((t) => trace(t.expr, t.slot, t.expr === expr ? false : t.moving)));
export const clearTraces = () => saveTraces([]);

export function setView(view) {
  app.view = view;
  emit('view', view);
}

export function setSheet(index) {
  app.sheet = index;
  emit('sheet', index);
}

/** Show a tab: power, tune, parts, debug, heat or checks. detail tells the tab what to show, for example {ref} or {id}. */
export function openTab(name, detail = null) {
  app.tab = name;
  emit('tab', { name, detail });
}

/** Select the item in the PCB editor of KiCad. */
export async function showInKiCad(item) {
  const body = { refs: item.kind === 'part' ? [item.ref] : [], nets: item.kind === 'net' ? [item.net] : [], pads: item.kind === 'pin' ? [`${item.ref}.${item.num}`] : [] };
  try {
    await api('POST', '/api/kicad/select', body);
  } catch (error) {
    report(error);
  }
}

// ---- colours --------------------------------------------------------------------------------------------------------------------------------

const colors = new Map();
let tester = null;

/** The colour of a CSS variable in the present theme, as rgb(). For canvas code. */
export function cssVar(name) {
  if (!colors.has(name)) {
    if (!tester) {
      tester = document.createElement('i');
      tester.hidden = true;
      document.body.append(tester);
    }
    tester.style.color = `var(${name})`;
    colors.set(name, getComputedStyle(tester).color);
  }
  return colors.get(name);
}

const RAMP = [[-1, '--v-neg'], [-0.4, '--v-neg-mid'], [0, '--v-zero'], [0.3, '--v-low'], [0.52, '--v-mid'], [0.72, '--v-high'], [1, '--v-max']];
let ramp = null; // {top, stops, cache}

/** The lowest and the highest voltage of the operating point. */
export function voltRange() {
  const all = Object.values(app.op?.voltages || {}).filter((v) => v !== null);
  return all.length ? [Math.min(...all), Math.max(...all)] : [0, 0];
}

/** Colour of a net. Floating is magenta. A net that depends on a floating net is grey. */
export const netColor = (net, volts) => (volts === null && lostWord(net) === 'unknown' ? cssVar('--v-none') : voltColor(volts));

/** Colour of a voltage: violet below 0, grey at 0, then blue, teal, orange, red. null (floating) is magenta, no data is grey. */
export function voltColor(volts) {
  if (volts === null) return cssVar('--v-float');
  if (volts === undefined) return cssVar('--v-none');
  if (!ramp) {
    const [low, high] = voltRange();
    ramp = { top: Math.max(Math.abs(low), Math.abs(high), 1e-3), stops: RAMP.map(([at, name]) => [at, cssVar(name).match(/[\d.]+/g).slice(0, 3).map(Number)]), cache: new Map() };
  }
  const at = Math.round(Math.sign(volts) * Math.sqrt(Math.min(1, Math.abs(volts) / ramp.top)) * 200) / 200;
  if (!ramp.cache.has(at)) {
    const i = Math.max(1, ramp.stops.findIndex(([s]) => s >= at));
    const [[a, from], [b, to]] = [ramp.stops[i - 1], ramp.stops[i]];
    const mix = from.map((c, k) => Math.round(c + ((to[k] - c) * (at - a)) / (b - a)));
    ramp.cache.set(at, `rgb(${mix.join(', ')})`);
  }
  return ramp.cache.get(at);
}

export function setTheme(theme) {
  app.theme = theme;
  document.documentElement.dataset.theme = theme;
  colors.clear();
  ramp = null;
  emit('theme', theme);
}
