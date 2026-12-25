// Shared state, access to the server and small helpers.
// The modules of the page talk to each other only through this file.

/** What the page knows. Every module reads it, only this file writes it. */
export const app = {
  info: null, // GET /api/info
  state: null, // GET /api/state
  op: null, // GET /api/op
  runs: [], // GET /api/runs
  checks: [], // GET /api/checks
  heat: { ready: false }, // GET /api/heat
  heatMap: false, // show the heat map on the PCB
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

// ---- server -----------------------------------------------------------------------------------------------------------------------

/** An answer of the server with an error. message is a text for the user, parts holds the references that the simulator names. */
export class ApiError extends Error {
  constructor(status, message, parts = [], more = {}) {
    super(message);
    this.status = status;
    this.parts = parts;
    this.rerun = Boolean(more.rerun); // the run does not hold this current: run again
    this.log = more.log || [];
  }
}

/** Ask the server. Returns the JSON data, or the text when the answer is not JSON. Throws ApiError. */
export async function api(method, path, body) {
  let answer;
  try {
    answer = await fetch(path, {
      method,
      headers: body === undefined ? {} : { 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new ApiError(0, 'KiSpice does not answer. Start it again from KiCad or from the terminal.');
  }
  const json = (answer.headers.get('Content-Type') || '').includes('json');
  const data = json ? await answer.json() : await answer.text();
  if (!answer.ok) throw new ApiError(answer.status, (json && data.error) || answer.statusText, (json && data.parts) || [], json ? data : {});
  return data;
}

/** Make a function that does one call at a time. A call that comes during the work gives one more round, not a queue. */
export function single(work) {
  let busy = null;
  let again = false;
  return () => {
    if (busy) {
      again = true;
      return busy;
    }
    busy = (async () => {
      try {
        do {
          again = false;
          await work();
        } while (again);
      } finally {
        busy = null;
      }
    })();
    return busy;
  };
}

let parts = new Map();
let nets = new Map();

/** Ask the server if the last heat study still fits: only the server knows which changes count. */
function checkHeat() {
  if (app.heat?.ready) readHeat().catch(report);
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
  emit('heat', app.heat);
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
        else reject(Object.assign(new ApiError(422, job.status === 'stopped' ? 'Stopped.' : job.text, job.parts, { log: job.log }), { stopped: job.status === 'stopped' }));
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
    hear('hello', async (hello) => {
      try {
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
    hear('closed', () => {
      events.close();
      setOnline(false);
      emit('closed');
    });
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

export const hasTrace = (expr) => app.traces.some((t) => t.expr === expr);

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

// ---- numbers ------------------------------------------------------------------------------------------------------------------------------

const PREFIX = [[1e12, 'T'], [1e9, 'G'], [1e6, 'M'], [1e3, 'k'], [1, ''], [1e-3, 'm'], [1e-6, 'µ'], [1e-9, 'n'], [1e-12, 'p'], [1e-15, 'f']];
const UNITS = { ohm: 'Ω', ohms: 'Ω', degC: '°C', deg: '°', 'V/us': 'V/µs' };
const PLAIN = new Set(['°C', '°', '%', 'dB', 'V/µs']); // no prefix with these units
const NOISE = { V: 1e-10, A: 1e-13, W: 1e-13 }; // smaller values are 0 for the reader

export const unitText = (unit) => UNITS[unit] ?? unit ?? '';

/** Text for a value: 4700, "ohm" gives "4.7 kΩ". fixed keeps the zeros at the end, so that a changing number does not jump. */
export function fmt(value, unit = '', digits = 4, fixed = false) {
  if (value === null || value === undefined || Number.isNaN(value)) return 'no data';
  const name = unitText(unit);
  if (!Number.isFinite(value)) return value > 0 ? '∞' : '−∞';
  const size = Number(Math.abs(value).toPrecision(digits));
  const simple = PLAIN.has(name) || size <= (NOISE[unit] || 0) || size === 0 || (name === '' && size >= 1e-3 && size < 1e4);
  const [scale, prefix] = simple ? [1, ''] : PREFIX.find(([s]) => size >= s) || PREFIX.at(-1);
  const part = size <= (NOISE[unit] || 0) ? 0 : value / scale;
  let text = Math.abs(part) >= 1e5 || (part !== 0 && Math.abs(part) < 1e-3) ? part.toExponential(digits - 1) : Number(part.toPrecision(digits)) === 0 ? (0).toFixed(digits - 1) : part.toPrecision(digits);
  if (/e/.test(text) && Math.abs(part) < 1e5 && Math.abs(part) >= 1e-3) text = String(Number(text));
  if (!fixed && text.includes('.') && !text.includes('e')) text = text.replace(/\.?0+$/, '');
  return `${text.replace('-', '−')}${name === '' || name === '°' ? '' : '\u00a0'}${prefix}${name}`;
}

/** Text of a voltage of the operating point. null is a net without a defined voltage: never show 0 V for it. Less than 1 µV is the error of the simulator. */
export const fmtVolts = (volts, digits = 4, fixed = false, lost = 'unknown') => (volts === null ? lost : fmt(Math.abs(volts) < 1e-6 ? 0 : volts, 'V', digits, fixed));
/** Text of a current or a power of the operating point. */
export const fmtFlow = (value, unit, digits = 4, fixed = false) => (value === null ? 'unknown' : fmt(value, unit, digits, fixed));

/** Short text to edit a value: 4.7k, 100n. A text such as {2*K} stays as it is. */
export function editText(value, unit = '') {
  if (typeof value === 'string') return value;
  if (value === null || value === undefined || !Number.isFinite(value)) return '';
  const size = Math.abs(value);
  const [scale, prefix] = size === 0 || PLAIN.has(unitText(unit)) ? [1, ''] : PREFIX.find(([s]) => size >= s * 0.9999999) || PREFIX.at(-1);
  return `${Number((value / scale).toPrecision(7))}${prefix === 'µ' ? 'u' : prefix}`;
}

const SCALE = { T: 1e12, G: 1e9, M: 1e6, MEG: 1e6, K: 1e3, k: 1e3, '': 1, m: 1e-3, u: 1e-6, µ: 1e-6, μ: 1e-6, n: 1e-9, p: 1e-12, f: 1e-15 };

/** Read a number: 4k7, 100n, 4.7 kΩ, 1M = mega, 1m = milli. Returns NaN when the text is no number. */
export function parseNumber(text) {
  let t = String(text).replace(/[\s\u00a0\u202f]/g, '').replace(/[−–]/g, '-');
  if (/^[^.,]*,[^.,]*$/.test(t)) t = t.replace(',', '.');
  let m = /^([+-]?\d+)([TGMKkmuµμnp]|R|V|Ω)(\d+)(?:[a-zA-ZΩ]*)$/.exec(t);
  if (m) return Number(`${m[1]}.${m[3]}`) * (SCALE[m[2]] ?? 1);
  m = /^([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)(meg|MEG|Meg|[TGMKkmuµμnpf]?)(?:ohms?|Ohms?|Ω|R|Hz|hz|V\/[uµμ]s|V|A|W|F|H|s|°C|degC|deg|°|C|%|dB)?$/.exec(t);
  return m ? Number(m[1]) * SCALE[m[2].length > 1 ? 'MEG' : m[2]] : NaN;
}

/** Name of an analysis for the reader: "Transient, 50 ms". The numbers of a bench can be texts such as "50m". */
export function analysisText(analysis) {
  const show = (value, unit) => (Number.isNaN(parseNumber(value)) ? String(value) : fmt(parseNumber(value), unit, 3));
  if (analysis?.type === 'tran') return `Transient, ${show(analysis.stop, 's')}`;
  if (analysis?.type === 'ac') return `AC, ${show(analysis.start, 'Hz')} to ${show(analysis.stop, 'Hz')}`;
  if (analysis?.type === 'dc') return `DC sweep, ${analysis.source || 'source'}`;
  return 'Operating point';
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

// ---- elements --------------------------------------------------------------------------------------------------------------------------------

const PROPERTIES = new Set(['value', 'checked', 'selected', 'disabled', 'indeterminate', 'hidden', 'open']);

/** Make an element: h('button', {class: 'btn', onclick: fn}, 'Run'). A tag such as 'svg:path' makes an SVG element. */
export function h(tag, props, ...children) {
  const el = tag.startsWith('svg:') ? document.createElementNS('http://www.w3.org/2000/svg', tag.slice(4)) : document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value === undefined || value === null) continue;
    if (key === 'class') el.setAttribute('class', Array.isArray(value) ? value.filter(Boolean).join(' ') : value);
    else if (key === 'style' && typeof value === 'object') for (const [k, v] of Object.entries(value)) el.style.setProperty(k, v);
    else if (key === 'data') Object.assign(el.dataset, value);
    else if (key.startsWith('on')) el.addEventListener(key.slice(2), value);
    else if (PROPERTIES.has(key) && key in el) el[key] = value;
    else if (value !== false) el.setAttribute(key, value === true ? '' : value);
  }
  el.append(...children.flat(Infinity).filter((c) => c !== undefined && c !== null && c !== false).map((c) => (c instanceof Node ? c : String(c))));
  return el;
}

// 16 x 16, stroke 1.5. A path that starts with "!" is filled.
const ICONS = {
  run: '!M4.5 2.8v10.4L13 8z', stop: '!M4 4h8v8H4z', live: 'M1.5 8h3l2-5 3 10 2-5h3', undo: 'M3 6h6.5a3.5 3.5 0 0 1 0 7H6M3 6l3-3M3 6l3 3', redo: 'M13 6H6.5a3.5 3.5 0 0 0 0 7H10M13 6l-3-3M13 6l-3 3',
  theme: 'M8 2.2a5.8 5.8 0 1 0 0 11.6zM8 2.2a5.8 5.8 0 0 1 0 11.6', help: 'M5.8 6a2.2 2.2 0 1 1 3.2 2c-.7.4-1 .8-1 1.6M8 12v.4', close: 'M4 4l8 8M12 4l-8 8', plus: 'M8 3v10M3 8h10', minus: 'M3 8h10',
  trash: 'M3 4.5h10M6.5 4.5V3h3v1.5M4.5 4.5l.5 8.5h6l.5-8.5', search: 'M7 12A5 5 0 1 0 7 2a5 5 0 0 0 0 10zM10.6 10.6 14 14', star: 'M8 2.2l1.8 3.7 4 .6-2.9 2.8.7 4L8 11.4l-3.6 1.9.7-4L2.2 6.500l4-.6z',
  'star-on': '!M8 2.200l1.8 3.7 4 .6-2.900 2.8.7 4L8 11.400l-3.6 1.900.7-4L2.200 6.500l4-.6z', down: 'M4 6l4 4 4-4', right: 'M6 4l4 4-4 4', left: 'M10 4L6 8l4 4', warn: 'M8 2.500 14.300 13.500H1.700zM8 6.500v3.200M8 11.600v.3',
  ok: 'M3 8.500l3.300 3.300L13 4.700', info: 'M8 14A6 6 0 1 0 8 2a6 6 0 0 0 0 12zM8 7.300V11M8 5v.3', fit: 'M2.500 6V2.500H6M10 2.500h3.500V6M13.500 10v3.500H10M6 13.500H2.500V10', flip: 'M8 2v12M5.500 4.500 2 8l3.500 3.500zM10.500 4.500 14 8l-3.500 3.500z',
  supply: 'M8 2v3M8 11v3M8 11A3 3 0 1 0 8 5a3 3 0 0 0 0 6zM7 8h2M8 7v2', battery: 'M8 1.500V6M3 6h10M5.500 9h5M8 9v5.500', generator: 'M8 13.500A5.500 5.500 0 1 0 8 2.500a5.500 5.500 0 0 0 0 11zM5 8c1-3 2-3 3 0s2 3 3 0',
  load: 'M8 1.500V4M5.500 4h5v8h-5zM8 12v2.500', meter: 'M2.500 11a5.500 5.500 0 0 1 11 0zM8 11l2.500-4', ground: 'M8 2v6M3 8h10M5 10.500h6M7 13h2', probe: 'M2 14l3.500-3.500M5 8.500 7.500 11M6 9.500l5.500-6a1.500 1.500 0 0 1 2 2l-6 5.500',
  link: 'M6.500 9.500l3-3M5 7.500 3.300 9.200a2.500 2.500 0 0 0 3.500 3.500L8.500 11M7.500 5l1.700-1.700a2.500 2.500 0 0 1 3.500 3.500L11 8.500', pin: 'M8 9.500V14M5 9.500h6M6 9.500l.5-7h3l.5 7M5.500 2.500h5', download: 'M8 2v8M4.500 7 8 10.500 11.500 7M3 13.500h10',
  upload: 'M8 10.500V2.500M4.500 6 8 2.500 11.500 6M3 13.500h10', more: '!M3 6.800a1.200 1.200 0 1 0 0 2.400 1.200 1.200 0 0 0 0-2.400zM8 6.800a1.200 1.200 0 1 0 0 2.400 1.200 1.200 0 0 0 0-2.400zM13 6.800a1.200 1.200 0 1 0 0 2.400 1.200 1.200 0 0 0 0-2.400z',
  copy: 'M5.500 5.500h8v8h-8zM10.500 5.500v-3h-8v8h3', check: 'M2.500 2.500h11v11h-11zM5 8l2.200 2.200L11 6', edit: 'M3 13l.6-2.900 7-7 2.300 2.300-7 7zM9.300 4.400l2.300 2.300', reset: 'M3.500 8a4.500 4.500 0 1 0 1.500-3.400M3.500 2.500v3h3',
};

/** A small picture. Give the button around it a title or a text. */
export function icon(name) {
  const path = ICONS[name] || ICONS.info;
  const filled = path.startsWith('!');
  return h('svg:svg', { class: ['icon', filled && 'filled'], viewBox: '0 0 16 16', 'aria-hidden': 'true' }, h('svg:path', { d: filled ? path.slice(1) : path }));
}

/** Show an error of any kind as a message. */
export function report(error) {
  if (error?.stopped) return;
  if (!(error instanceof ApiError)) console.error(error);
  toast('error', error?.message || String(error));
}

/** Show a short message. level: info, ok, warning or error. action: {label, action}. */
export function toast(level, text, action = null) {
  let box = document.getElementById('toasts');
  if (!box) {
    box = h('div', { id: 'toasts', role: 'status', 'aria-live': 'polite' });
    document.body.append(box);
  }
  for (const old of box.children) if (old.dataset.text === text) old.remove();
  const close = () => el.remove();
  const el = h('div', { class: ['toast', level], data: { text } }, icon({ ok: 'ok', warning: 'warn', error: 'warn' }[level] || 'info'), h('p', null, text),
    action && h('button', { class: 'btn small', onclick: () => { close(); action.action(); } }, action.label),
    h('button', { class: 'btn quiet icon-only', title: 'Close', onclick: close }, icon('close')));
  box.append(el);
  while (box.children.length > 4) box.firstChild.remove();
  setTimeout(close, level === 'error' || level === 'warning' ? 12000 : 5000);
}

/**
 * Ask something. body is a text or an element. buttons: [{label, value, kind: 'primary' | 'danger'}].
 * Resolves to the value of the button, or null when the user closes the dialog.
 */
export function dialog({ title, body, buttons = [{ label: 'Close', value: true }], wide = false }) {
  return new Promise((resolve) => {
    const el = h('dialog', { class: wide && 'wide', 'aria-label': title },
      h('form', { method: 'dialog' },
        h('header', null, h('h2', null, title), h('button', { class: 'btn quiet icon-only', value: '', title: 'Close', formnovalidate: true }, icon('close'))),
        h('div', { class: 'body' }, typeof body === 'string' ? h('p', null, body) : body),
        h('footer', null, buttons.map((b, i) => h('button', { class: ['btn', b.kind], value: String(i) }, b.label)))));
    el.addEventListener('close', () => {
      resolve(el.returnValue === '' ? null : buttons[Number(el.returnValue)].value);
      el.remove();
    });
    document.body.append(el);
    el.showModal();
    (el.querySelector('footer .primary') || el.querySelector('footer button'))?.focus();
  });
}

let openMenu = null;

/** Show a menu at a place of the window. items: {label, action, icon, hint, disabled} or '-' for a line. */
export function menu(x, y, items) {
  openMenu?.();
  const before = document.activeElement;
  const buttons = [];
  const el = h('div', { class: 'menu', role: 'menu' }, items.map((item) => {
    if (item === '-') return h('hr');
    if (item.title) return h('div', { class: 'menu-title' }, item.title);
    const button = h('button', { role: 'menuitem', disabled: item.disabled, onclick: () => { close(); item.action(); } }, item.icon ? icon(item.icon) : h('span', { class: 'icon' }), h('span', null, item.label), item.hint && h('kbd', null, item.hint));
    if (!item.disabled) buttons.push(button);
    return button;
  }));
  const outside = (e) => el.contains(e.target) || close();
  const keys = (e) => {
    const step = { ArrowDown: 1, ArrowUp: -1 }[e.key];
    if (step) buttons.at((buttons.indexOf(document.activeElement) + step + buttons.length) % buttons.length)?.focus();
    else if (e.key === 'Escape' || e.key === 'Tab') close();
    else return;
    e.preventDefault();
    e.stopPropagation();
  };
  function close() {
    openMenu = null;
    el.remove();
    removeEventListener('pointerdown', outside, true);
    removeEventListener('keydown', keys, true);
    before?.focus?.({ preventScroll: true });
  }
  openMenu = close;
  document.body.append(el);
  el.style.left = `${Math.max(4, Math.min(x, innerWidth - el.offsetWidth - 6))}px`;
  el.style.top = `${Math.max(4, Math.min(y, innerHeight - el.offsetHeight - 6))}px`;
  addEventListener('pointerdown', outside, true);
  addEventListener('keydown', keys, true);
  buttons[0]?.focus({ preventScroll: true });
}

/** The menu of a net: attach things, ground, check, copy, KiCad. A signal net has the generator first. */
export function netMenu(net, x, y) {
  const volts = voltsInName(net) ?? 5;
  const add = (group, type, more) => () => addEntry(group, type, net, more).catch(report);
  const power = voltsInName(net) !== null || /^(V(CC|DD|SS|EE|IN|BUS|BAT|SYS|MOT)|[+-])/i.test(netLabel(net)) || pinsOfNet(net).some((p) => p.type.startsWith('power'));
  const supplies = [
    { label: `Attach a ${fmt(Math.abs(volts), 'V')} supply`, icon: 'supply', action: add('sources', 'psu', volts < 0 ? { volts: -volts, plus: app.state.ground, minus: net } : { volts }) },
    { label: 'Attach a battery', icon: 'battery', action: add('sources', 'battery') },
  ];
  const generator = { label: 'Attach a signal generator', icon: 'generator', action: add('sources', 'generator') };
  menu(x, y, [
    { title: netLabel(net) },
    ...(power ? [...supplies, generator] : [generator, ...supplies]),
    { label: 'Attach a load', icon: 'load', action: add('loads', 'r') },
    { label: 'Attach a scope probe', icon: 'meter', action: add('instruments', 'scope10') },
    '-',
    { label: 'Use as ground', icon: 'ground', disabled: net === app.state.ground, action: () => editBench((b) => { b.ground = net; }).catch(report) },
    { label: 'Add a check', icon: 'check', action: () => openTab('checks', { expr: `V(${net})` }) },
    { label: 'Copy the name', icon: 'copy', action: () => navigator.clipboard.writeText(net).then(() => toast('ok', 'Copied.'), () => toast('warning', 'The browser does not permit it.')) },
    { label: 'Select in KiCad', icon: 'link', disabled: app.link.status !== 'on', action: () => showInKiCad({ kind: 'net', net }) },
  ]);
}

/** Do async work for a button: the button waits, and an error is shown as a message. */
export async function act(button, work) {
  button.disabled = true;
  button.classList.add('busy');
  try {
    return await work();
  } catch (error) {
    report(error);
    return undefined;
  } finally {
    button.disabled = false;
    button.classList.remove('busy');
  }
}

// ---- panels ----------------------------------------------------------------------------------------------------------------------------

const TEXT_FIELD = 'textarea, input:not([type=checkbox], [type=radio], [type=range], [type=file], [type=button])';
let edited = null; // the text field with a text that is not in use yet, or the select that the user opened
let restoring = false;

addEventListener('input', (e) => { if (e.target.matches?.(TEXT_FIELD)) edited = e.target; }, true);
addEventListener('pointerdown', (e) => { edited = e.target.closest?.('select') || edited; }, true);
for (const end of ['change', 'focusout']) addEventListener(end, (e) => { if (e.target === edited) edited = null; }, true);
addEventListener('keydown', (e) => {
  const el = e.target;
  if (el.tagName === 'SELECT' && e.key !== 'Tab') edited = el;
  else if (el.tagName === 'INPUT' && e.key === 'Enter') setTimeout(() => { if (edited === el && !el.classList.contains('wrong')) edited = null; });
}, true);

/** True while the user types in root or has a list open there: a redraw would take the text away. */
export function isEditing(root) {
  const el = document.activeElement;
  return Boolean(el && root.contains(el) && (el === edited || el.getAttribute('aria-expanded') === 'true'));
}

const nameOf = (el) => el.dataset.key || el.getAttribute('aria-label') || el.title || el.textContent;

/** Do work that makes the content of root new. The place stays, and the control with the focus is found again by its name. */
export function keepPlace(root, work) {
  const el = root.contains(document.activeElement) ? document.activeElement : null;
  const twins = () => [...root.querySelectorAll(el.tagName)].filter((o) => nameOf(o) === name);
  const name = el && nameOf(el);
  const at = el ? twins().indexOf(el) : -1;
  const marks = el?.matches(TEXT_FIELD) ? [el.selectionStart, el.selectionEnd] : null;
  const top = root.scrollTop;
  work();
  root.scrollTop = top;
  const next = at < 0 || root.contains(document.activeElement) ? null : twins()[at];
  if (!next) return;
  restoring = true;
  next.focus({ preventScroll: true });
  restoring = false;
  if (marks) next.setSelectionRange(...marks);
}

/**
 * The drawing of a panel. render() returns its content.
 * draw() draws now. later() waits while the user types in the panel or holds a mouse button on it: a click needs the same button at both ends.
 * A button that changes its name needs data-key.
 */
export function panel(root, render) {
  let wanted = false;
  let presses = 0;
  let held = 0; // the number of the press that holds the panel, or 0
  const draw = () => {
    wanted = false;
    keepPlace(root, () => root.replaceChildren(...[render()].flat(Infinity).filter(Boolean)));
  };
  const later = () => {
    if (held || isEditing(root)) wanted = true;
    else draw();
  };
  const check = () => setTimeout(() => wanted && later());
  const release = () => {
    const ended = held;
    setTimeout(() => {
      if (held === ended) held = 0; // on a busy page the next press comes before this timer
      check();
    });
  };
  root.addEventListener('pointerdown', () => {
    held = ++presses;
    for (const name of ['pointerup', 'pointercancel', 'dragend']) addEventListener(name, release, { once: true });
  });
  root.addEventListener('focusout', check);
  root.addEventListener('change', check);
  root.addEventListener('keydown', (e) => e.key === 'Enter' && check());
  return { draw, later };
}

/** The line of a study that runs: its progress and the button Stop. show(job) changes it. */
function jobRow() {
  let job = null;
  const text = h('span', null, 'Starting...');
  const stop = h('button', { class: 'btn small', type: 'button', disabled: true, onclick: () => stopJob(job.id) }, 'Stop');
  const row = h('div', { class: 'progress-row' }, text, stop);
  row.show = (next) => {
    job = next;
    stop.disabled = false;
    text.textContent = job.total ? `${Math.round(job.done)} of ${Math.round(job.total)}` : job.text || 'Running...';
  };
  return row;
}

/** Run a study of a panel. state.row is its line while it runs, state.error the text of a failure. Resolves to the job, or to null. */
export async function runStudy(state, draw, path, body) {
  state.error = '';
  state.row = jobRow();
  draw();
  try {
    return await runJob(path, body, { progress: state.row.show });
  } catch (error) {
    if (!error.stopped) state.error = error.message || String(error);
    return null;
  } finally {
    state.row = null;
    draw();
  }
}

/** Take an entry out of a list of the bench. It is found by its content: its place can be another one now. */
export function dropEntry(list, entry) {
  const at = list.findIndex((e) => JSON.stringify(e) === JSON.stringify(entry));
  if (at >= 0) list.splice(at, 1);
  return at >= 0;
}

/**
 * A box for a number with a unit. onChange gets a number, or a text such as "{2*K}".
 * value: a number or such a text. empty: the text for no value (then onChange can get null).
 */
export function numberBox({ value = null, unit = '', title = '', onChange, empty = null, digits = 5, min = -Infinity, max = Infinity }) {
  const plain = typeof value === 'string' ? parseNumber(value) : NaN; // a bench file can hold "50m"
  let present = Number.isNaN(plain) ? value : plain;
  const show = () => (typeof present === 'string' ? present : present === null || present === undefined ? '' : fmt(present, unit, digits));
  const input = h('input', { class: 'number', type: 'text', inputmode: 'text', spellcheck: 'false', autocomplete: 'off', title, 'aria-label': title, value: show(), placeholder: empty ?? '' });
  const wrong = (text) => {
    input.classList.toggle('wrong', Boolean(text));
    input.title = text || title;
  };
  const commit = () => {
    const text = input.value.trim();
    if (text === '' && empty !== null) {
      wrong('');
      if (present !== null) onChange((present = null));
      return true;
    }
    if (text.startsWith('{')) {
      wrong('');
      if (text !== present) onChange((present = text));
      return true;
    }
    const number = parseNumber(text);
    if (Number.isNaN(number)) wrong('This is not a number. Examples: 4.7k, 100n, 1M.');
    else if (number < min || number > max) wrong(`The value must be ${Number.isFinite(max) ? `between ${editText(min)} and ${editText(max)}` : `${editText(min)} or more`}.`);
    else {
      wrong('');
      if (number !== present) onChange((present = number));
      return true;
    }
    return false;
  };
  let before = '';
  input.addEventListener('focus', () => {
    input.value = before = editText(present, unit);
    input.select();
  });
  input.addEventListener('blur', () => {
    if (input.value === before || commit()) {
      wrong('');
      input.value = show();
    }
  });
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      if (input.value === before || commit()) {
        input.value = before = editText(present, unit);
        input.select();
      }
    } else if (e.key === 'Escape') {
      input.value = before;
      wrong('');
      input.blur();
    } else if ((e.key === 'ArrowUp' || e.key === 'ArrowDown') && typeof present !== 'string') {
      const number = parseNumber(input.value);
      if (Number.isNaN(number)) return;
      const step = 10 ** (Math.floor(Math.log10(Math.abs(number) || 1)) - 1);
      const next = Number((number + (e.key === 'ArrowUp' ? step : -step)).toPrecision(6));
      if (next >= min && next <= max) {
        input.value = editText(next, unit);
        commit();
        before = input.value;
      }
    } else return;
    e.stopPropagation();
    e.preventDefault();
  });
  input.setValue = (next) => {
    present = next;
    if (document.activeElement !== input) input.value = show();
  };
  return input;
}

/**
 * A slider with a number box for a value that setValue can change.
 * item: an entry of state.tunables or of part.params: {path, label, value, raw, unit, low, high, log, set}.
 * onReset: show a button that gives the value of the schematic back.
 */
export function slider(item, { onReset = null } = {}) {
  const steps = 1000;
  const low = item.log ? Math.max(item.low, item.high * 1e-9) : item.low;
  const toPlace = (v) => Math.round(steps * Math.min(1, Math.max(0, item.log ? Math.log(Math.max(v, low) / low) / Math.log(item.high / low) : (v - low) / (item.high - low || 1))));
  const fromPlace = (p) => Number((item.log ? low * (item.high / low) ** (p / steps) : low + ((item.high - low) * p) / steps).toPrecision(3));
  const formula = typeof item.raw === 'string' && item.raw.trim().startsWith('{');
  const label = item.label || item.name;
  const range = h('input', { type: 'range', min: 0, max: steps, value: toPlace(item.value), 'aria-label': label, disabled: formula, title: formula ? 'A formula sets this value.' : `${fmt(low, item.unit)} to ${fmt(item.high, item.unit)}` });
  const paint = () => range.style.setProperty('--at', `${(100 * range.value) / steps}%`);
  const box = numberBox({
    value: formula ? item.raw : item.value, unit: item.unit, title: label,
    onChange: (v) => {
      if (typeof v === 'number') range.value = toPlace(v);
      paint();
      setValue(item.path, v);
    },
  });
  let holding = false;
  const hold = (h_) => {
    if (h_ === holding) return;
    holding = h_;
    holdState(h_);
  };
  range.addEventListener('pointerdown', () => hold(true));
  for (const name of ['pointerup', 'pointercancel', 'change', 'blur']) range.addEventListener(name, () => hold(false));
  range.addEventListener('input', () => {
    const value = fromPlace(Number(range.value));
    paint();
    box.setValue(value);
    setValue(item.path, value);
  });
  paint();
  return h('div', { class: 'tune', data: { path: item.path } }, h('label', { title: item.path }, label), box,
    onReset && h('button', { class: 'btn quiet icon-only', title: 'Back to the value of the schematic', onclick: onReset }, icon('reset')), range);
}

let pickers = 0;

/**
 * A field with a list to choose from and a filter. options(): [{value, label, hint}]. free: other texts are good too.
 * onChange gets the value.
 */
export function picker({ value = '', options, onChange, title = '', placeholder = '', free = false }) {
  const id = `list-${++pickers}`;
  let present = value;
  let list = null;
  let shown = [];
  let at = -1;
  const labelOf = (v) => options().find((o) => o.value === v)?.label ?? v;
  const input = h('input', { class: 'picker', type: 'text', role: 'combobox', 'aria-expanded': 'false', 'aria-label': title, title, placeholder, spellcheck: 'false', autocomplete: 'off', value: labelOf(value) });
  const close = () => {
    list?.remove();
    list = null;
    input.setAttribute('aria-expanded', 'false');
    input.removeAttribute('aria-activedescendant');
  };
  const choose = (option) => {
    close();
    input.value = option.label;
    input.classList.remove('wrong');
    if (option.value !== present) onChange((present = option.value));
  };
  const mark = (index) => {
    at = index;
    [...list.children].forEach((c, i) => c.classList.toggle('at', i === index));
    list.children[index]?.scrollIntoView({ block: 'nearest' });
    if (shown[index]) input.setAttribute('aria-activedescendant', `${id}-${index}`);
  };
  const draw = (filter) => {
    const words = filter.toLowerCase().split(/\s+/).filter(Boolean);
    shown = options().filter((o) => words.every((w) => `${o.label} ${o.value} ${o.hint || ''}`.toLowerCase().includes(w))).slice(0, 200);
    if (!list) {
      list = h('div', { class: 'picker-list', role: 'listbox', id });
      (input.closest('dialog') || document.body).append(list);
      input.setAttribute('aria-expanded', 'true');
      input.setAttribute('aria-controls', id);
    }
    list.replaceChildren(...shown.map((o, i) => h('div', { role: 'option', id: `${id}-${i}`, 'aria-selected': String(o.value === present), class: o.value === present && 'on', onpointerdown: (e) => { e.preventDefault(); choose(o); } }, h('span', null, o.label), o.hint && h('small', null, o.hint))));
    if (!shown.length) list.append(h('p', { class: 'hint' }, free ? 'No entry. Press Enter to use the text.' : 'No entry with this text.'));
    const box = input.getBoundingClientRect();
    const below = innerHeight - box.bottom;
    list.style.left = `${box.left}px`;
    list.style.minWidth = `${box.width}px`;
    list.style.maxHeight = `${Math.min(320, Math.max(below, box.top) - 12)}px`;
    list.style.top = below > 180 || below > box.top ? `${box.bottom + 2}px` : '';
    list.style.bottom = below > 180 || below > box.top ? '' : `${innerHeight - box.top + 2}px`;
    mark(Math.max(0, shown.findIndex((o) => o.value === present)));
  };
  input.addEventListener('focus', () => {
    input.select();
    if (!restoring) draw('');
  });
  input.addEventListener('input', () => draw(input.value));
  input.addEventListener('click', () => list || draw(''));
  input.addEventListener('blur', () => {
    close();
    const text = input.value.trim();
    if (text === labelOf(present)) return;
    const exact = options().find((o) => o.label === text || o.value === text);
    if (exact) choose(exact);
    else if (free && text) onChange((present = text));
    else input.value = labelOf(present);
  });
  input.addEventListener('keydown', (e) => {
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      if (!list) draw('');
      else if (shown.length) mark((at + (e.key === 'ArrowDown' ? 1 : -1) + shown.length) % shown.length);
    } else if (e.key === 'Enter') {
      const text = input.value.trim();
      if (list && shown[at]) choose(shown[at]);
      else if (free && text) {
        close();
        if (text !== present) onChange((present = text));
      }
    } else if (e.key === 'Escape' && list) {
      input.value = labelOf(present);
      close();
    } else return;
    e.preventDefault();
    e.stopPropagation();
  });
  input.setValue = (next) => {
    present = next;
    if (document.activeElement !== input) input.value = labelOf(next);
  };
  return input;
}

/** The nets as entries for picker(). ground: add an entry for the ground net with the value "". */
export function netOptions({ ground = false } = {}) {
  const list = allNets().map((net) => ({ value: net, label: netLabel(net), hint: `${pinsOfNet(net).length} pins` }));
  return ground ? [{ value: '', label: 'ground', hint: app.state.ground || 'no ground net' }, ...list] : list;
}
