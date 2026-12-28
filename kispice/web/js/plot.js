// Interactive waveform plot: panes by unit, zoom/pan, pointer readout, cursors, measurements, runs popover, CSV export.

import {
  allNets,
  api,
  app,
  cssVar,
  currentRun,
  dialog,
  editBench,
  fmt,
  h,
  hasTrace,
  hover,
  icon,
  isOld,
  keepTrace,
  netLabel,
  on,
  openTab,
  panel,
  partOf,
  probe,
  readRuns,
  removeTrace,
  report,
  showRun,
  single,
  startRun,
} from './core.js';

const MAX_CONCURRENT = 4;
const MAX_PIXELS = 2400;
const MIN_PANE_HEIGHT = 70;
const ZOOM_DEBOUNCE_MS = 120;
const MIN_ZOOM_FRACTION = 1e-6;
const WHEEL_FACTOR = 1.25;
const DRAG_THRESHOLD = 5;
const CURSOR_HIT_PX = 6;
const COL_KEY = 'kispice.plot.col';

const MARGIN_LEFT = 66;
const MARGIN_RIGHT = 14;
const MARGIN_TOP = 6;
const PANE_GAP = 8;
const AXIS_BOTTOM = 32;

const PREFIXES = [
  [1e12, 'T'], [1e9, 'G'], [1e6, 'M'], [1e3, 'k'], [1, ''],
  [1e-3, 'm'], [1e-6, 'µ'], [1e-9, 'n'], [1e-12, 'p'], [1e-15, 'f'],
];
const DEGREE_STEPS = [1, 2, 5, 10, 15, 30, 45, 90, 180, 360];
const PLAIN_UNITS = new Set(['dB', '°', 'deg', '%', '°C', 'degC']);
const UNIT_ORDER = new Map([['V', 0], ['A', 1], ['W', 2], ['dB', 3], ['deg', 4]]);

const MEAS_NAMES = {
  max: 'Maximum',
  min: 'Minimum',
  pp: 'Peak to peak',
  avg: 'Average',
  rms: 'RMS',
  freq: 'Frequency',
  duty: 'Duty cycle',
  rise: 'Rise time',
  fall: 'Fall time',
  overshoot: 'Overshoot',
  settle: 'Settling time',
  xmax: 'Frequency of the maximum',
  bw: 'Bandwidth (-3 dB)',
  unity: 'Unity gain frequency',
  pm: 'Phase margin',
};
const MEAS_HINTS = {
  bw: 'Width of the frequency range that is less than 3 dB below the maximum',
  unity: 'Frequency at which the gain falls below 1',
  pm: '180° plus the phase at the unity gain frequency',
  settle: 'Time until the trace stays near its last value: within 2 % of the whole change',
};
const PERCENT_MEAS = new Set(['duty', 'overshoot']);
const IN_DB = new Set(['max', 'min']); // of an AC trace, as in the plot

// ---- module state -------------------------------------------------------------------------------------------------------------

let rootEl = null;
let chipsEl = null;
let addWrapEl = null;
let addInputEl = null;
let addErrorEl = null;
let addListEl = null;
let statusEl = null;
let actionsEl = null;
let stageEl = null;
let canvasEl = null;
let emptyEl = null;
let emptyKind = '';
let colEl = null;
let runsPopEl = null;
let runsBtnEl = null;

let chips = null; // the panels: see panel() in core.js
let status = null;
let actions = null;
let column = null;
let runRows = null;

let colOpen = true;
let selectedExpr = null;
let hoveredExpr = null;
let hoverChipNet = null;
let pointerInside = false;
let pointerPos = null; // { x, y } in canvas CSS pixels
let hoveredX = null;
let nearestStep = null; // { index, label } of the curve that is nearest to the pointer, in a run with many steps
let pickedStep = null; // the step that the user picked

let range = null; // [from, to] or null for full
let fullRange = null; // [min, max]
let axisLog = false;
let axisName = '';
let axisUnit = '';
let lastPrimary = null; // { id, analysis }

let cursorA = null;
let cursorB = null;
let dragState = null; // { mode: 'zoom' | 'pan' | 'cursorA' | 'cursorB', startX, startRange, curX, moved }

/** A map that forgets its oldest entries. Each zoom and each place of a cursor makes a new one. */
class Recent extends Map {
  constructor(limit) {
    super();
    this.limit = limit;
  }

  set(key, value) {
    this.delete(key);
    super.set(key, value);
    if (this.size > this.limit) this.delete(this.keys().next().value);
    return this;
  }
}

const overlayIds = new Set();
const traceCache = new Recent(100); // key -> { data, n }
const displayed = new Map(); // expr -> { runId, data }
const displayedOverlays = new Map(); // `${runId}\0${expr}` -> { runId, data }
const traceErrors = new Map(); // `${runId}\0${expr}` -> { rerun, message }
const measureCache = new Recent(50); // key -> result
const rerunTried = new Set();

let currentMeasure = null; // { key, expr, data, error }
let exact = { key: '', run: null, places: [], steps: new Map() }; // the values at the cursors: expr -> steps
let reqToken = 0;
let zoomTimer = null;
let rafDraw = 0;

let queue = [];
let inFlight = 0;

let lastPanes = []; // [{ unit, low, high, y0, h }]
let lastCurveCount = 0;
let lastKey = [];
let addOptions = [];
let addHighlight = -1;

// ---- helpers ------------------------------------------------------------------------------------------------------------------

function keyOfRange(from, to) {
  if (from === null || from === undefined || to === null || to === undefined) return '';
  return `${Number(from).toPrecision(12)}\0${Number(to).toPrecision(12)}`;
}

function traceCacheKey(runId, expr, from, to) {
  return `${runId}\0${expr}\0${keyOfRange(from, to)}`;
}

function traceUrl(runId, expr, from, to, n) {
  const params = [`run=${encodeURIComponent(runId)}`, `expr=${encodeURIComponent(expr)}`, `n=${Math.round(n)}`];
  if (from !== null && from !== undefined && to !== null && to !== undefined) {
    params.push(`from=${encodeURIComponent(from)}`, `to=${encodeURIComponent(to)}`);
  }
  return `/api/trace?${params.join('&')}`;
}

function measureUrl(runId, expr, from, to) {
  const params = [`run=${encodeURIComponent(runId)}`, `expr=${encodeURIComponent(expr)}`];
  if (from !== null && from !== undefined && to !== null && to !== undefined) {
    const lo = Math.min(from, to);
    const hi = Math.max(from, to);
    params.push(`from=${encodeURIComponent(lo)}`, `to=${encodeURIComponent(hi)}`);
  }
  return `/api/measure?${params.join('&')}`;
}

function formatClock(createdSec) {
  if (!createdSec) return '';
  const d = new Date(createdSec * 1000);
  return d.toLocaleTimeString('en-GB', { hour12: false });
}

function runButtonTitle(run) {
  if (!run) return 'Runs';
  const time = formatClock(run.created);
  return time ? `${run.title}, ${time}` : run.title;
}

function shortExpr(expr) {
  return expr.replace(/V\(([^,)]+)(?:,([^)]+))?\)/g, (_, a, b) => {
    const la = netLabel(a.trim());
    return b === undefined ? `V(${la})` : `V(${la},${netLabel(b.trim())})`;
  });
}

function singleNetOfExpr(expr) {
  const m = /^V\(\s*([^,)]+?)\s*\)$/.exec(expr.trim());
  return m ? m[1] : null;
}

function sameAnalysis(a, b) {
  if (!a || !b) return false;
  const aa = a.analysis || {};
  const ab = b.analysis || {};
  return aa.type === ab.type && (aa.source || '') === (ab.source || '') && (a.path || '') === (b.path || '');
}

function inferAxisUnit(name, run) {
  if (name === 'time') return 's';
  if (name === 'frequency') return 'Hz';
  const path = run?.path || name || '';
  const item = app.state.tunables.find((t) => t.path === path);
  const params = partOf(path.split('.')[0])?.params || [];
  return (item || params.find((p) => p.path === path) || params[0])?.unit || '';
}

function axisTitle(name, run) {
  if (name === 'time') return 'Time';
  if (name === 'frequency') return 'Frequency';
  return run?.path || name || 'x';
}

function unitDisplay(unit) {
  if (unit === 'deg') return '°';
  if (unit === 'ohm') return 'Ω';
  if (unit === 'degC') return '°C';
  return unit || '';
}

function unitOrder(unit) {
  return UNIT_ORDER.has(unit) ? UNIT_ORDER.get(unit) : 100;
}

function isVisible() {
  if (!rootEl || rootEl.hidden) return false;
  const box = rootEl.getBoundingClientRect();
  return box.width > 0 && box.height > 0;
}

function targetPixels() {
  const w = Math.max(100, Math.round(stageEl.clientWidth || 600));
  const dpr = window.devicePixelRatio || 1;
  return Math.min(MAX_PIXELS, Math.max(100, Math.round(w * dpr)));
}

function niceStep(span, targetTicks) {
  if (!Number.isFinite(span) || span <= 0) return 1;
  const rough = span / Math.max(2, targetTicks);
  const mag = 10 ** Math.floor(Math.log10(rough));
  const norm = rough / mag;
  if (norm <= 1.2) return 1 * mag;
  if (norm <= 2.5) return 2 * mag;
  if (norm <= 6) return 5 * mag;
  return 10 * mag;
}

function niceTicks(low, high, target = 5, unit = '') {
  const span = high - low;
  if (!Number.isFinite(span) || span <= 0) return [low];
  const step = (unit === 'deg' && DEGREE_STEPS.find((s) => span / s <= target + 1)) || niceStep(span, target);
  const first = Math.ceil((low - step * 1e-9) / step) * step;
  const ticks = [];
  for (let v = first; v <= high + step * 1e-9 && ticks.length < 12; v += step) {
    ticks.push(Math.abs(v) < step * 1e-9 ? 0 : Number(v.toPrecision(10)));
  }
  if (ticks.length < 4 && target < 8) return niceTicks(low, high, target + 2, unit);
  return ticks;
}

function chooseAxisPrefix(ticks, unit) {
  const uName = unitDisplay(unit);
  if (!uName || PLAIN_UNITS.has(unit) || PLAIN_UNITS.has(uName)) {
    return { scale: 1, prefix: '', label: uName };
  }
  const maxAbs = Math.max(0, ...ticks.map((t) => Math.abs(t)));
  if (maxAbs === 0) return { scale: 1, prefix: '', label: uName };
  const found = PREFIXES.find(([s]) => maxAbs >= s) || PREFIXES.at(-1);
  return { scale: found[0], prefix: found[1], label: `${found[1]}${uName}` };
}

function formatScaledTick(value, scale, step = 0) {
  const v = value / scale;
  if (Math.abs(v) < 1e-12) return '0';
  if (step > 0) {
    const stepScaled = step / scale;
    const dec = Math.max(0, Math.min(8, Math.ceil(-Math.log10(stepScaled) - 1e-9)));
    if (Math.abs(v) < 1e6) {
      let text = v.toFixed(dec);
      if (/^-0(?:\.0+)?$/.test(text)) text = text.slice(1);
      return text.replace('-', '−');
    }
  }
  const abs = Math.abs(v);
  let text;
  if (abs >= 1e5 || abs < 1e-3) text = v.toExponential(2);
  else text = Number(v.toPrecision(4)).toString();
  return text.replace('-', '−');
}

function logTicks(low, high) {
  const loExp = Math.floor(Math.log10(Math.max(low, 1e-30)));
  const hiExp = Math.ceil(Math.log10(Math.max(high, low * 10)));
  const majors = [];
  const minors = [];
  for (let e = loExp; e <= hiExp; e++) {
    const base = 10 ** e;
    if (base >= low * 0.9999 && base <= high * 1.0001) majors.push(base);
    if (hiExp - loExp <= 7) {
      for (let m = 2; m <= 9; m++) {
        const mv = m * base;
        if (mv > low && mv < high) minors.push(mv);
      }
    }
  }
  return { majors, minors };
}

function findXSpan(datasets) {
  let min = Infinity;
  let max = -Infinity;
  for (const data of datasets) {
    if (!data?.steps) continue;
    for (const step of data.steps) {
      if (step.error) continue;
      for (const xs of [step.x, step.px]) {
        if (!xs || !xs.length) continue;
        for (let i = 0; i < xs.length; i++) {
          const v = xs[i];
          if (typeof v === 'number' && Number.isFinite(v) && (!data.log || v > 0)) {
            if (v < min) min = v;
            if (v > max) max = v;
          }
        }
      }
    }
  }
  return Number.isFinite(min) && Number.isFinite(max) && max > min ? [min, max] : Number.isFinite(min) ? [min, min + 1] : null;
}

function tx(v, log) {
  return log ? Math.log10(Math.max(v, 1e-30)) : v;
}

function invTx(v, log) {
  return log ? 10 ** v : v;
}

function interpolateAt(xs, ys, targetX, log) {
  if (!xs || !ys || !xs.length) return null;
  const n = Math.min(xs.length, ys.length);
  if (n === 1) return typeof ys[0] === 'number' && Number.isFinite(ys[0]) ? ys[0] : null;
  const loX = xs[0];
  const hiX = xs[n - 1];
  if (targetX < loX || targetX > hiX) return null;

  let lo = 0;
  let hi = n - 1;
  while (hi - lo > 1) {
    const mid = (lo + hi) >> 1;
    if (xs[mid] <= targetX) lo = mid;
    else hi = mid;
  }
  const y0 = ys[lo];
  const y1 = ys[hi];
  const v0 = typeof y0 === 'number' && Number.isFinite(y0);
  const v1 = typeof y1 === 'number' && Number.isFinite(y1);
  if (!v0 && !v1) return null;
  if (!v0) return y1;
  if (!v1) return y0;
  const x0 = tx(xs[lo], log);
  const x1 = tx(xs[hi], log);
  if (x1 === x0) return (y0 + y1) / 2;
  const f = (tx(targetX, log) - x0) / (x1 - x0);
  return y0 + (y1 - y0) * Math.max(0, Math.min(1, f));
}

function stepOpacity(index, count, kind) {
  if (count <= 1) return 1;
  if (kind === 'montecarlo') return index === 0 ? 1 : 0.18;
  return 0.35 + 0.65 * (index / (count - 1));
}

/** The index of the step whose numbers the chips and the tables show. pointed: the step under the pointer comes first. */
function shownStep(steps, pointed = false) {
  const at = pointed && nearestStep ? nearestStep.index : pickedStep;
  return at !== null && steps[at] && !steps[at].error ? at : steps.findIndex((s) => !s.error);
}

/** Text of a value. A hundredth of a dB or of a degree is enough. */
const short = (value, unit, digits) => fmt(unit === 'dB' || unit === 'deg' ? Math.round(value * 100) / 100 : value, unit, digits);

/** The steps of the curves on the plot. A sweep of operating points is one curve. */
const stepsOnPlot = () => [...displayed.values()].find((d) => d.runId === app.run)?.data.steps || [];

function pickStep(index) {
  pickedStep = index;
  column.draw();
  updateChipValues();
  scheduleDraw();
}

// ---- concurrency-limited fetching ---------------------------------------------------------------------------------------------

function enqueue(job) {
  queue.push(job);
  pumpQueue();
}

function pumpQueue() {
  while (inFlight < MAX_CONCURRENT && queue.length) {
    const job = queue.shift();
    if (job.cancelled()) continue;
    inFlight++;
    Promise.resolve()
      .then(() => job.run())
      .finally(() => {
        inFlight--;
        pumpQueue();
      });
  }
}

function fetchTrace(runId, expr, from, to, n, { isPrimary, onDone }) {
  const key = traceCacheKey(runId, expr, from, to);
  const cached = traceCache.get(key);
  if (cached && cached.n >= n * 0.85) {
    onDone(cached.data, null);
    return;
  }
  const token = reqToken;
  const isStale = () => token !== reqToken || !app.runs.some((r) => r.id === runId) || !hasTrace(expr);
  enqueue({
    cancelled: isStale,
    run: async () => {
      if (isStale()) return;
      try {
        const data = await api('GET', traceUrl(runId, expr, from, to, n));
        traceCache.set(key, { data, n });
        traceErrors.delete(`${runId}\0${expr}`);
        if (isStale()) return;
        onDone(data, null);
      } catch (error) {
        if (isStale()) return;
        if (error?.rerun) {
          traceErrors.set(`${runId}\0${expr}`, { rerun: true, message: error.message });
          const tryKey = `${runId}:${expr}`;
          if (isPrimary && !rerunTried.has(tryKey) && !app.jobs.size) {
            rerunTried.add(tryKey);
            startRun().catch(report);
          }
        } else {
          traceErrors.set(`${runId}\0${expr}`, { rerun: false, message: error?.message || String(error) });
        }
        onDone(null, error);
      }
    },
  });
}

function pruneRuns() {
  const alive = new Set(app.runs.map((r) => r.id));
  for (const id of [...overlayIds]) if (!alive.has(id) || id === app.run) overlayIds.delete(id);
  for (const key of [...traceCache.keys()]) {
    const id = Number(key.split('\0', 1)[0]);
    if (!alive.has(id)) traceCache.delete(key);
  }
  for (const key of [...measureCache.keys()]) {
    const id = Number(key.split('\0', 1)[0]);
    if (!alive.has(id)) measureCache.delete(key);
  }
  for (const key of [...displayedOverlays.keys()]) {
    const id = Number(key.split('\0', 1)[0]);
    if (!alive.has(id) || !overlayIds.has(id)) displayedOverlays.delete(key);
  }
  for (const key of [...traceErrors.keys()]) {
    const id = Number(key.split('\0', 1)[0]);
    if (!alive.has(id)) traceErrors.delete(key);
  }
}

function syncDisplayedTraces() {
  const active = new Set(app.traces.map((t) => t.expr));
  for (const expr of [...displayed.keys()]) if (!active.has(expr)) displayed.delete(expr);
  for (const key of [...displayedOverlays.keys()]) {
    const expr = key.split('\0').slice(1).join('\0');
    if (!active.has(expr)) displayedOverlays.delete(key);
  }
  if (!selectedExpr || !active.has(selectedExpr)) {
    selectedExpr = app.traces.length ? app.traces.at(-1).expr : null;
  }
}

function requestAllTraces({ fullOnly = false } = {}) {
  if (!isVisible()) return;
  const run = currentRun();
  if (!run || !app.traces.length) {
    render();
    return;
  }
  const n = targetPixels();
  const [from, to] = fullOnly || !range ? [null, null] : range;
  reqToken++;
  queue = [];

  for (const t of app.traces) {
    fetchTrace(run.id, t.expr, from, to, n, {
      isPrimary: true,
      onDone: (data, error) => {
        if (!data && !error?.rerun && displayed.get(t.expr)?.runId !== run.id) displayed.delete(t.expr); // not the curve of an earlier run
        if (data) {
          displayed.set(t.expr, { runId: run.id, data });
          if (from === null && to === null) {
            const span = findXSpan([...displayed.values()].filter((d) => d.runId === run.id).map((d) => d.data));
            if (span) {
              fullRange = span;
              if (range) {
                if (range[1] < span[0] || range[0] > span[1]) range = null;
                else range = [Math.max(span[0], range[0]), Math.min(span[1], range[1])];
              }
            }
          }
          axisLog = Boolean(data.log);
          axisName = data.axis || axisName;
          axisUnit = inferAxisUnit(data.axis, run);
        }
        drawChips();
        drawColumn();
        readExact();
        scheduleDraw();
      },
    });
  }

  for (const ovId of overlayIds) {
    if (ovId === run.id) continue;
    for (const t of app.traces) {
      fetchTrace(ovId, t.expr, from, to, n, {
        isPrimary: false,
        onDone: (data) => {
          if (data) displayedOverlays.set(`${ovId}\0${t.expr}`, { runId: ovId, data });
          scheduleDraw();
        },
      });
    }
  }
}

function scheduleFetchZoom() {
  clearTimeout(zoomTimer);
  zoomTimer = setTimeout(() => requestAllTraces(), ZOOM_DEBOUNCE_MS);
}

/** The part of the axis that the measurements use: between the cursors, or [null, null] for all of it. */
const measuredPart = () => (cursorA !== null && cursorB !== null && cursorA !== cursorB ? [Math.min(cursorA, cursorB), Math.max(cursorA, cursorB)] : [null, null]);

const readMeasure = single(async () => {
  const run = currentRun();
  const expr = selectedExpr;
  if (!isVisible() || !colOpen || !run || !expr) return;
  const [from, to] = measuredPart();
  const key = traceCacheKey(run.id, expr, from, to);
  if (key === currentMeasure?.key) return;
  let data = measureCache.get(key);
  let error = '';
  if (!data) {
    try {
      data = await api('GET', measureUrl(run.id, expr, from, to));
      measureCache.set(key, data);
    } catch (e) {
      error = e.rerun ? '' : e.message;
    }
  }
  currentMeasure = { key, expr, data, error };
  drawColumn();
});

/** Read the values at the cursors. A curve on the screen has only the points that its pixels need, and only for the part in view. */
const readExact = single(async () => {
  const run = currentRun();
  const places = [cursorA, cursorB].filter((x) => x !== null);
  const exprs = app.traces.map((t) => t.expr).filter((expr) => displayed.get(expr)?.runId === run?.id);
  if (!isVisible() || !colOpen || !places.length || !exprs.length) return;
  const key = new URLSearchParams([['run', run.id], ...places.map((x) => ['x', x]), ...exprs.map((expr) => ['expr', expr])]).toString();
  if (key === exact.key) return;
  try {
    const rows = await api('GET', `/api/at?${key}`);
    exact = { key, run: run.id, places, steps: new Map(rows.map((r) => [r.expr, r.steps])) };
  } catch {
    exact = { key, run: null, places: [], steps: new Map() };
  }
  drawColumn();
});

function requestMeasure() {
  readMeasure();
  readExact();
}

// ---- zoom & pan ---------------------------------------------------------------------------------------------------------------

function effectiveFull() {
  if (fullRange) return fullRange;
  const span = findXSpan([...displayed.values()].map((d) => d.data));
  if (span) fullRange = span;
  return span;
}

function currentRange() {
  return range || effectiveFull();
}

function clampRange(lo, hi, full) {
  const f0 = tx(full[0], axisLog);
  const f1 = tx(full[1], axisLog);
  const fullSpan = Math.max(1e-30, f1 - f0);
  const minSpan = fullSpan * MIN_ZOOM_FRACTION;
  let a = tx(lo, axisLog);
  let b = tx(hi, axisLog);
  if (a > b) [a, b] = [b, a];
  let span = Math.max(minSpan, Math.min(fullSpan, b - a));
  if (a < f0) a = f0;
  if (a + span > f1) a = f1 - span;
  return [invTx(a, axisLog), invTx(a + span, axisLog)];
}

function resetZoom() {
  range = null;
  clearTimeout(zoomTimer);
  requestAllTraces({ fullOnly: true });
  scheduleDraw();
}

function zoomAt(clientX, factor) {
  const full = effectiveFull();
  if (!full) return;
  const cur = currentRange();
  const rect = canvasEl.getBoundingClientRect();
  const plotW = Math.max(1, rect.width - MARGIN_LEFT - MARGIN_RIGHT);
  const frac = Math.max(0, Math.min(1, (clientX - rect.left - MARGIN_LEFT) / plotW));

  const a = tx(cur[0], axisLog);
  const b = tx(cur[1], axisLog);
  const f0 = tx(full[0], axisLog);
  const f1 = tx(full[1], axisLog);
  const fullSpan = Math.max(1e-30, f1 - f0);
  const minSpan = fullSpan * MIN_ZOOM_FRACTION;
  const pivot = a + (b - a) * frac;
  const nextSpan = Math.max(minSpan, Math.min(fullSpan, (b - a) * factor));

  if (nextSpan >= fullSpan * 0.999999) {
    range = null;
  } else {
    let nextA = pivot - nextSpan * frac;
    let nextB = nextA + nextSpan;
    if (nextA < f0) { nextA = f0; nextB = f0 + nextSpan; }
    if (nextB > f1) { nextB = f1; nextA = f1 - nextSpan; }
    range = [invTx(nextA, axisLog), invTx(nextB, axisLog)];
  }
  scheduleDraw();
  scheduleFetchZoom();
}

function panByFrac(deltaFrac) {
  const full = effectiveFull();
  if (!full || !range) return;
  const a = tx(range[0], axisLog);
  const b = tx(range[1], axisLog);
  const f0 = tx(full[0], axisLog);
  const f1 = tx(full[1], axisLog);
  const span = b - a;
  let nextA = a + span * deltaFrac;
  if (nextA < f0) nextA = f0;
  if (nextA + span > f1) nextA = f1 - span;
  range = [invTx(nextA, axisLog), invTx(nextA + span, axisLog)];
  scheduleDraw();
  scheduleFetchZoom();
}

// ---- pane layout & canvas drawing ---------------------------------------------------------------------------------------------

function buildPanes() {
  const run = currentRun();
  const byUnit = new Map();
  const addSeries = (unit, series) => {
    if (!byUnit.has(unit)) byUnit.set(unit, []);
    byUnit.get(unit).push(series);
  };

  for (const trace of app.traces) {
    const entry = displayed.get(trace.expr);
    if (entry?.data?.steps) {
      const data = entry.data;
      if (data.complex) {
        addSeries('dB', { trace, data, run, isPhase: false, overlay: false });
        addSeries('deg', { trace, data, run, isPhase: true, overlay: false });
      } else {
        addSeries(data.unit || '', { trace, data, run, isPhase: false, overlay: false });
      }
    }
    for (const ovId of overlayIds) {
      if (run && ovId === run.id) continue;
      const ovRun = app.runs.find((r) => r.id === ovId);
      const ovEntry = displayedOverlays.get(`${ovId}\0${trace.expr}`);
      if (!ovRun || !ovEntry?.data?.steps) continue;
      const data = ovEntry.data;
      if (data.complex) {
        addSeries('dB', { trace, data, run: ovRun, isPhase: false, overlay: true });
        addSeries('deg', { trace, data, run: ovRun, isPhase: true, overlay: true });
      } else {
        addSeries(data.unit || '', { trace, data, run: ovRun, isPhase: false, overlay: true });
      }
    }
  }

  const units = [...byUnit.keys()].sort((a, b) => unitOrder(a) - unitOrder(b) || a.localeCompare(b));
  const cur = currentRange();
  const xLo = cur ? cur[0] : 0;
  const xHi = cur ? cur[1] : 1;

  return units.map((unit) => {
    const list = byUnit.get(unit);
    let min = Infinity;
    let max = -Infinity;
    for (const item of list) {
      for (const step of item.data.steps) {
        if (step.error) continue;
        const xs = item.isPhase ? step.px : step.x;
        const ys = item.isPhase ? step.phase : step.y;
        if (!xs || !ys) continue;
        for (let i = 0; i < ys.length; i++) {
          const x = xs[i];
          const y = ys[i];
          if (typeof x === 'number' && x >= xLo && x <= xHi && typeof y === 'number' && Number.isFinite(y)) {
            if (y < min) min = y;
            if (y > max) max = y;
          }
        }
      }
    }
    if (!Number.isFinite(min) || !Number.isFinite(max)) {
      // Fall back to all points if zoomed range has no samples yet.
      for (const item of list) {
        for (const step of item.data.steps) {
          if (step.error) continue;
          const ys = item.isPhase ? step.phase : step.y;
          if (!ys) continue;
          for (let i = 0; i < ys.length; i++) {
            const y = ys[i];
            if (typeof y === 'number' && Number.isFinite(y)) {
              if (y < min) min = y;
              if (y > max) max = y;
            }
          }
        }
      }
    }
    let low = -1;
    let high = 1;
    if (Number.isFinite(min) && Number.isFinite(max)) {
      const size = Math.max(Math.abs(min), Math.abs(max));
      const middle = (min + max) / 2;
      // Without a smallest height, the rounding errors of the solver would look like a signal.
      const least = PLAIN_UNITS.has(unit) ? 1 : Math.max(size * 1e-3, unit === 'V' ? 1e-9 : 1e-12);
      const half = max === min ? Math.max(size * 0.1, 1e-6) : Math.max(max - min, least) * 0.56;
      low = middle - half;
      high = middle + half;
    }
    return { unit, list, low, high };
  });
}

function scheduleDraw() {
  if (rafDraw) return;
  rafDraw = requestAnimationFrame(() => {
    rafDraw = 0;
    render();
  });
}

function render() {
  if (!canvasEl || !stageEl) return;
  const run = currentRun();
  const hasAnyData = displayed.size > 0 || displayedOverlays.size > 0;
  drawEmpty(run, hasAnyData);

  if (!isVisible()) return;
  const panes = buildPanes();
  const widthCss = Math.max(120, stageEl.clientWidth);
  const availH = Math.max(MIN_PANE_HEIGHT + AXIS_BOTTOM, stageEl.clientHeight);
  const count = Math.max(1, panes.length);
  const gaps = Math.max(0, count - 1) * PANE_GAP;
  const paneH = Math.max(MIN_PANE_HEIGHT, Math.floor((availH - MARGIN_TOP - gaps - AXIS_BOTTOM) / count));
  const totalH = panes.length ? MARGIN_TOP + panes.length * paneH + gaps + AXIS_BOTTOM : availH;

  const dpr = window.devicePixelRatio || 1;
  canvasEl.style.width = `${widthCss}px`;
  canvasEl.style.height = `${totalH}px`;
  if (canvasEl.width !== Math.round(widthCss * dpr) || canvasEl.height !== Math.round(totalH * dpr)) {
    canvasEl.width = Math.round(widthCss * dpr);
    canvasEl.height = Math.round(totalH * dpr);
  }

  const ctx = canvasEl.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, widthCss, totalH);

  const cur = currentRange();
  const plotW = Math.max(10, widthCss - MARGIN_LEFT - MARGIN_RIGHT);
  const plotX = MARGIN_LEFT;

  const desc = panes.length && cur
    ? `Plot of ${app.traces.map((t) => shortExpr(t.expr)).join(', ')} from ${fmt(cur[0], axisUnit, 3)} to ${fmt(cur[1], axisUnit, 3)}`
    : 'Empty plot';
  canvasEl.setAttribute('aria-label', desc);

  lastPanes = [];
  lastCurveCount = 0;
  lastKey = [];
  nearestStep = null;

  if (!panes.length || !cur) return;

  const cLine = cssVar('--line');
  const cLineWeak = cssVar('--line-weak');
  const cInk = cssVar('--ink');
  const cInk2 = cssVar('--ink-2');
  const cRaised = cssVar('--raised');
  const cPanel = cssVar('--panel');
  const cMarkerWeak = cssVar('--marker-weak');
  const font = `400 11px ${getComputedStyle(rootEl).fontFamily}`;
  const fontBold = `600 11px ${getComputedStyle(rootEl).fontFamily}`;

  const xLoT = tx(cur[0], axisLog);
  const xHiT = tx(cur[1], axisLog);
  const xSpanT = Math.max(1e-30, xHiT - xLoT);
  const sx = (x) => plotX + ((tx(x, axisLog) - xLoT) / xSpanT) * plotW;

  const xTicksLin = axisLog ? null : niceTicks(cur[0], cur[1], Math.min(8, Math.max(4, Math.floor(plotW / 110))));
  const xTicksLog = axisLog ? logTicks(cur[0], cur[1]) : null;
  const xPrefix = xTicksLin ? chooseAxisPrefix(xTicksLin, axisUnit) : null;

  const curveOf = (item, step) => (item.isPhase ? [step.px, step.phase] : [step.x, step.y]);
  panes.forEach((pane, i) => {
    pane.y0 = MARGIN_TOP + i * (paneH + PANE_GAP);
    pane.sy = (y) => pane.y0 + paneH - ((y - pane.low) / (pane.high - pane.low || 1)) * paneH;
  });
  const pointed = pointerPos && hoveredX !== null && panes.find((p) => pointerPos.y >= p.y0 && pointerPos.y <= p.y0 + paneH);
  let nearest = Infinity;
  for (const item of pointed ? pointed.list : []) {
    if (item.overlay || item.data.steps.length < 2) continue;
    item.data.steps.forEach((step, index) => {
      const y = step.error ? null : interpolateAt(...curveOf(item, step), hoveredX, axisLog);
      if (y === null || Math.abs(pointed.sy(y) - pointerPos.y) >= nearest) return;
      nearest = Math.abs(pointed.sy(y) - pointerPos.y);
      nearestStep = { index, label: step.label };
    });
  }
  const strong = nearestStep ? nearestStep.index : pickedStep;

  panes.forEach((pane) => {
    const { y0, sy } = pane;
    const ticks = niceTicks(pane.low, pane.high, Math.min(6, Math.max(4, Math.floor(paneH / 28))), pane.unit);
    const tickStep = ticks.length > 1 ? Math.abs(ticks[1] - ticks[0]) : 0;
    const yPref = chooseAxisPrefix(ticks, pane.unit);

    lastPanes.push({ unit: pane.unit, low: pane.low, high: pane.high, y0, h: paneH });

    // Background & border
    ctx.fillStyle = cPanel;
    ctx.fillRect(plotX, y0, plotW, paneH);

    // Horizontal grid lines and y labels
    ctx.font = font;
    ctx.textAlign = 'right';
    ctx.textBaseline = 'middle';
    ctx.lineWidth = 1;
    let labels = 0;
    for (const t of ticks) {
      const py = Math.round(sy(t)) + 0.5;
      if (py < y0 || py > y0 + paneH) continue;
      ctx.strokeStyle = t === 0 ? cLine : cLineWeak;
      ctx.beginPath();
      ctx.moveTo(plotX, py);
      ctx.lineTo(plotX + plotW, py);
      ctx.stroke();
      ctx.fillStyle = cInk2;
      const text = formatScaledTick(t, yPref.scale, tickStep);
      labels = Math.max(labels, ctx.measureText(text).width);
      ctx.fillText(text, plotX - 6, py);
    }

    // The unit stands beside the labels, on end when there is no room.
    const unitText = pane.unit === 'deg' ? 'deg' : yPref.label; // the sign ° alone is easy to miss
    ctx.save();
    ctx.font = fontBold;
    ctx.fillStyle = cInk;
    ctx.translate(plotX - 12 - labels, y0 + paneH / 2);
    if (ctx.measureText(unitText).width > plotX - 14 - labels) {
      ctx.rotate(-Math.PI / 2);
      ctx.textAlign = 'center';
    }
    ctx.fillText(unitText, 0, 0);
    ctx.restore();

    // Vertical grid lines
    if (axisLog) {
      ctx.strokeStyle = cLineWeak;
      for (const mv of xTicksLog.minors) {
        const px = Math.round(sx(mv)) + 0.5;
        ctx.beginPath();
        ctx.moveTo(px, y0);
        ctx.lineTo(px, y0 + paneH);
        ctx.stroke();
      }
      ctx.strokeStyle = cLine;
      for (const mv of xTicksLog.majors) {
        const px = Math.round(sx(mv)) + 0.5;
        ctx.beginPath();
        ctx.moveTo(px, y0);
        ctx.lineTo(px, y0 + paneH);
        ctx.stroke();
      }
    } else {
      ctx.strokeStyle = cLineWeak;
      for (const tv of xTicksLin) {
        const px = Math.round(sx(tv)) + 0.5;
        if (px < plotX || px > plotX + plotW) continue;
        ctx.beginPath();
        ctx.moveTo(px, y0);
        ctx.lineTo(px, y0 + paneH);
        ctx.stroke();
      }
    }

    // Pane box
    ctx.strokeStyle = cLine;
    ctx.strokeRect(plotX + 0.5, y0 + 0.5, plotW - 1, paneH - 1);

    // Curves clipped to pane
    ctx.save();
    ctx.beginPath();
    ctx.rect(plotX, y0, plotW, paneH);
    ctx.clip();
    ctx.lineJoin = 'round';
    ctx.lineCap = 'round';

    const drawStepLine = (xs, ys, color, lineWidth, alpha, dashed) => {
      if (!xs || !ys || !xs.length) return;
      ctx.strokeStyle = color;
      ctx.lineWidth = lineWidth;
      ctx.globalAlpha = alpha;
      ctx.setLineDash(dashed ? [6, 4] : []);
      ctx.beginPath();
      let pen = false;
      const n = Math.min(xs.length, ys.length);
      for (let i = 0; i < n; i++) {
        const xv = xs[i];
        const yv = ys[i];
        if (typeof yv !== 'number' || !Number.isFinite(yv) || (axisLog && xv <= 0)) {
          pen = false;
          continue;
        }
        const px = sx(xv);
        const py = sy(yv);
        if (!pen) {
          ctx.moveTo(px, py);
          pen = true;
        } else {
          ctx.lineTo(px, py);
        }
      }
      ctx.stroke();
    };

    for (const item of pane.list) {
      const steps = item.data.steps;
      const countSteps = steps.length;
      const isHovered = hoveredExpr === item.trace.expr;
      const baseWidth = countSteps > 60 ? 1 : 1.5;
      const width = isHovered ? 2.5 : baseWidth;
      const color = item.trace.color;
      for (let i = 0; i < countSteps; i++) {
        const step = steps[i];
        if (step.error) continue;
        lastCurveCount++;
        const alpha = item.overlay ? 0.72 : stepOpacity(i, countSteps, item.run?.kind);
        drawStepLine(...curveOf(item, step), color, width, alpha, item.overlay);
      }
    }

    // The step under the pointer, or the picked one, on top of the others
    for (const item of strong === null ? [] : pane.list) {
      const step = item.overlay || item.data.steps.length < 2 ? null : item.data.steps[strong];
      if (step && !step.error) drawStepLine(...curveOf(item, step), item.trace.color, 2.5, 1, false);
    }

    ctx.setLineDash([]);
    ctx.globalAlpha = 1;
    ctx.restore();
  });

  // X axis labels at bottom
  const lastY = MARGIN_TOP + panes.length * paneH + gaps;
  const xTickStep = xTicksLin && xTicksLin.length > 1 ? Math.abs(xTicksLin[1] - xTicksLin[0]) : 0;
  ctx.font = font;
  ctx.textAlign = 'center';
  ctx.textBaseline = 'top';
  ctx.fillStyle = cInk2;
  if (axisLog) {
    for (const mv of xTicksLog.majors) {
      const px = sx(mv);
      if (px < plotX - 4 || px > plotX + plotW + 4) continue;
      const text = fmt(mv, axisUnit, 3);
      const half = ctx.measureText(text).width / 2;
      ctx.fillText(text, Math.max(plotX + half, Math.min(plotX + plotW - half, px)), lastY + 4);
    }
  } else {
    for (const tv of xTicksLin) {
      const px = sx(tv);
      if (px < plotX - 4 || px > plotX + plotW + 4) continue;
      const text = formatScaledTick(tv, xPrefix.scale, xTickStep);
      const half = ctx.measureText(text).width / 2;
      ctx.fillText(text, Math.max(plotX + half, Math.min(plotX + plotW - half, px)), lastY + 4);
    }
  }

  const labelStr = axisLog
    ? axisTitle(axisName, run)
    : `${axisTitle(axisName, run)}${xPrefix?.label ? ` (${xPrefix.label})` : ''}`;
  ctx.textAlign = 'right';
  ctx.fillStyle = cInk2;
  ctx.fillText(labelStr, plotX + plotW, lastY + 17);
  drawKey(ctx, run, { x: plotX, y: lastY + 17, end: plotX + plotW - ctx.measureText(labelStr).width - 16 }, cInk, cInk2);

  // Zoom drag selection rectangle
  if (dragState && dragState.mode === 'zoom' && dragState.moved) {
    const x1 = Math.max(plotX, Math.min(plotX + plotW, Math.min(dragState.startX, dragState.curX)));
    const x2 = Math.max(plotX, Math.min(plotX + plotW, Math.max(dragState.startX, dragState.curX)));
    ctx.save();
    ctx.fillStyle = cMarkerWeak;
    ctx.globalAlpha = 0.45;
    ctx.fillRect(x1, MARGIN_TOP, x2 - x1, lastY - MARGIN_TOP);
    ctx.globalAlpha = 1;
    ctx.strokeStyle = cInk;
    ctx.lineWidth = 1;
    ctx.strokeRect(x1 + 0.5, MARGIN_TOP + 0.5, Math.max(0, x2 - x1 - 1), lastY - MARGIN_TOP - 1);
    ctx.restore();
  }

  // Cursors A and B
  const drawCursor = (val, label, dash) => {
    if (val === null || val < cur[0] || val > cur[1]) return;
    const px = Math.round(sx(val)) + 0.5;
    ctx.save();
    ctx.strokeStyle = cInk;
    ctx.lineWidth = 1.25;
    ctx.setLineDash(dash);
    ctx.beginPath();
    ctx.moveTo(px, MARGIN_TOP);
    ctx.lineTo(px, lastY);
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.font = fontBold;
    ctx.fillStyle = cInk;
    ctx.fillRect(px - 8, MARGIN_TOP, 16, 14);
    ctx.fillStyle = cRaised;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(label, px, MARGIN_TOP + 7);
    ctx.restore();
  };
  drawCursor(cursorA, 'A', [4, 2]);
  drawCursor(cursorB, 'B', [2, 2]);

  // Pointer vertical hairline and x badge
  if (pointerInside && pointerPos && hoveredX !== null && hoveredX >= cur[0] && hoveredX <= cur[1]) {
    const px = Math.round(sx(hoveredX)) + 0.5;
    ctx.save();
    ctx.strokeStyle = cInk2;
    ctx.lineWidth = 1;
    ctx.setLineDash([2, 2]);
    ctx.beginPath();
    ctx.moveTo(px, MARGIN_TOP);
    ctx.lineTo(px, lastY);
    ctx.stroke();
    ctx.setLineDash([]);

    const xText = fmt(hoveredX, axisUnit, 4);
    ctx.font = fontBold;
    const tw = ctx.measureText(xText).width + 10;
    const bx = Math.max(plotX, Math.min(plotX + plotW - tw, px - tw / 2));
    ctx.fillStyle = cInk;
    ctx.fillRect(bx, lastY + 2, tw, 15);
    ctx.fillStyle = cRaised;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(xText, bx + tw / 2, lastY + 9.5);

    if (nearestStep) {
      const sText = nearestStep.label;
      ctx.font = font;
      const stw = ctx.measureText(sText).width + 10;
      const sxBox = Math.min(plotX + plotW - stw - 2, Math.max(plotX + 2, px + 8));
      const syBox = Math.max(MARGIN_TOP + 2, Math.min(lastY - 20, pointerPos.y - 10));
      ctx.fillStyle = cRaised;
      ctx.strokeStyle = cLine;
      ctx.lineWidth = 1;
      ctx.fillRect(sxBox, syBox, stw, 18);
      ctx.strokeRect(sxBox + 0.5, syBox + 0.5, stw - 1, 17);
      ctx.fillStyle = cInk;
      ctx.textAlign = 'left';
      ctx.fillText(sText, sxBox + 5, syBox + 9);
    }
    ctx.restore();
  }
}

/** Write below the plot what the shades and the dashed lines are, as far as the room goes. */
function drawKey(ctx, run, { x, y, end }, ink, soft) {
  const steps = stepsOnPlot();
  const items = [];
  if (steps.length > 1 && run?.kind === 'montecarlo') {
    items.push([[1], 'nominal', false], [[0.35], `${steps.length - 1} random runs`, false]);
  } else if (steps.length > 1) {
    const count = Math.min(steps.length, 6);
    items.push([[], steps[0].label, false], [Array.from({ length: count }, (_, i) => stepOpacity(i, count)), steps.at(-1).label, false]);
  }
  for (const other of app.runs) if (overlayIds.has(other.id)) items.push([[0.72], runButtonTitle(other), true]);
  ctx.save();
  ctx.textAlign = 'left';
  ctx.strokeStyle = ink;
  ctx.fillStyle = soft;
  ctx.lineWidth = 2;
  for (const [shades, text, dashed] of items) {
    const line = dashed ? 24 : 12;
    if (x + shades.length * (line + 2) + 4 + ctx.measureText(text).width > end) break;
    ctx.setLineDash(dashed ? [6, 4] : []);
    for (const alpha of shades) {
      ctx.globalAlpha = alpha;
      ctx.beginPath();
      ctx.moveTo(x, y + 6);
      ctx.lineTo(x + line, y + 6);
      ctx.stroke();
      x += line + 2;
    }
    ctx.globalAlpha = 1;
    ctx.fillText(text, x + (shades.length ? 4 : 0), y);
    x += ctx.measureText(text).width + (shades.length > 1 || dashed || run?.kind === 'montecarlo' ? 20 : 8);
    lastKey.push(text);
  }
  ctx.restore();
}

// ---- UI pieces ----------------------------------------------------------------------------------------------------------------

function drawEmpty(run, hasData) {
  const first = app.state.bench.analysis.type === 'op' ? 'op' : 'run';
  const kind = !run && !hasData ? first : app.traces.length ? '' : 'trace';
  if (kind === emptyKind) return;
  emptyKind = kind;
  emptyEl.hidden = !kind;
  if (kind === 'trace') emptyEl.replaceChildren(h('p', null, 'Click a net in the schematic to see its curve.'));
  else if (kind) {
    emptyEl.replaceChildren(h('p', null, 'No curve yet.'), h('button', {
      class: 'btn primary',
      onclick: async () => {
        try {
          if (kind === 'op') await editBench((b) => { b.analysis = { ...app.info.analyses.tran, type: 'tran', stop: 0.01 }; });
          await startRun();
        } catch (error) {
          report(error);
        }
      },
    }, kind === 'op' ? 'Run a transient of 10 ms' : 'Run'));
  }
}

function pointerValueText(trace) {
  const data = hoveredX === null ? null : displayed.get(trace.expr)?.data;
  const step = data?.steps[shownStep(data.steps, true)];
  if (!step) return '';
  const y = interpolateAt(step.x, step.y, hoveredX, Boolean(data.log));
  if (y === null) return '';
  if (!data.complex) return fmt(y, data.unit || '', 4);
  const phase = interpolateAt(step.px, step.phase, hoveredX, true);
  return `${short(y, 'dB', 4)}${phase === null ? '' : `, ${short(phase, 'deg', 3)}`}`;
}

const drawChips = () => chips?.later();

function chipParts() {
  const run = currentRun();
  return app.traces.map((trace) => {
    const lost = run && traceErrors.get(`${run.id}\0${trace.expr}`);
    const wrong = lost && !lost.rerun ? lost.message : displayed.get(trace.expr)?.data.steps.find((s) => s.error)?.error;
    return h('div', {
      class: ['plot-chip', trace.moving && 'moving', trace.expr === selectedExpr && 'on'],
      style: { '--trace-color': trace.color },
      onpointerenter: () => {
        hoveredExpr = trace.expr;
        hoverChipNet = singleNetOfExpr(trace.expr);
        if (hoverChipNet) hover({ kind: 'net', net: hoverChipNet });
        scheduleDraw();
      },
      onpointerleave: () => {
        if (hoveredExpr === trace.expr) hoveredExpr = null;
        if (hoverChipNet) hover(null);
        hoverChipNet = null;
        scheduleDraw();
      },
    },
    h('button', {
      class: 'plot-chip-main',
      title: trace.expr,
      data: { key: `show ${trace.expr}` },
      'aria-pressed': String(trace.expr === selectedExpr),
      onclick: () => {
        selectedExpr = trace.expr;
        chips.draw();
        drawColumn();
        requestMeasure();
      },
    },
    h('span', { class: 'plot-chip-expr code' }, shortExpr(trace.expr)),
    wrong && h('span', { class: 'plot-chip-warn', role: 'img', title: wrong, 'aria-label': wrong }, icon('warn')),
    lost?.rerun && h('span', { class: 'plot-chip-note', title: lost.message }, 'run again'),
    h('span', { class: 'plot-chip-val', data: { expr: trace.expr } }, pointerValueText(trace))),
    trace.moving && h('button', { class: 'plot-chip-btn', title: 'Keep this trace. The next click on the circuit would replace it.', onclick: () => keepTrace(trace.expr) }, icon('pin')),
    h('button', { class: 'plot-chip-btn', title: 'Remove trace', onclick: () => removeTrace(trace.expr) }, icon('close')));
  });
}

function updateChipValues() {
  for (const el of chipsEl.querySelectorAll('.plot-chip-val')) {
    const trace = app.traces.find((t) => t.expr === el.dataset.expr);
    if (trace) el.textContent = pointerValueText(trace);
  }
}

function drawStatusAndActions() {
  status?.later();
  actions?.later();
}

function statusParts() {
  const run = currentRun();
  if (!run) return [];
  const notes = [...run.warnings, run.attempt && `ngspice stopped with the normal settings. It ran with ${run.attempt}.`].filter(Boolean);
  return [
    isOld(run) && h('span', { class: 'badge warn' }, 'old circuit'),
    isOld(run) && h('button', { class: 'btn small', onclick: () => startRun().catch(report) }, 'Run'),
    notes.length > 0 && h('button', {
      class: ['btn small plot-run-notes', run.warnings.length > 0 && 'warn'],
      data: { key: 'notes' },
      onclick: () => dialog({ title: 'Notes on this run', body: notes.map((t) => h('p', null, t)) }),
    }, icon(run.warnings.length ? 'warn' : 'info'), `${notes.length} note${notes.length > 1 ? 's' : ''}`),
  ];
}

function actionParts() {
  const run = currentRun();
  runsBtnEl = h('button', {
    class: 'btn small plot-run-btn',
    title: run ? runButtonTitle(run) : 'Select a run',
    data: { key: 'runs' },
    'aria-expanded': String(Boolean(runsPopEl)),
    onclick: toggleRunsPopover,
  }, h('span', { class: 'plot-run-btn-text' }, run ? run.title : 'Runs'), run && h('span', { class: 'plot-run-time' }, formatClock(run.created)), icon('down'));
  return [
    runsBtnEl,
    h('button', { class: 'btn small', title: 'Show full range (F)', disabled: !run, onclick: resetZoom }, icon('fit'), 'All'),
    h('button', { class: 'btn small', title: 'Download CSV', disabled: !run || !app.traces.length, onclick: downloadCsv }, icon('download'), 'CSV'),
    h('button', { class: 'btn small', title: 'Download PNG', disabled: !run || !app.traces.length, onclick: downloadPng }, icon('download'), 'PNG'),
    h('button', { class: 'btn small', 'aria-pressed': String(colOpen), title: 'Show or hide cursors and measurements', onclick: () => setColOpen(!colOpen) }, 'Measure'),
  ];
}

function downloadCsv() {
  const run = currentRun();
  if (!run || !app.traces.length) return;
  const params = [`run=${encodeURIComponent(run.id)}`, ...app.traces.map((t) => `expr=${encodeURIComponent(t.expr)}`)];
  const a = h('a', { href: `/api/csv?${params.join('&')}`, download: `run-${run.id}.csv`, hidden: true });
  document.body.append(a);
  a.click();
  a.remove();
}

function downloadPng() {
  const run = currentRun();
  if (!run || !canvasEl || !app.traces.length) return;
  const out = document.createElement('canvas');
  out.width = canvasEl.width;
  const ctx = out.getContext('2d');
  const { fontFamily, color } = getComputedStyle(rootEl);
  const scale = canvasEl.width / (canvasEl.clientWidth || canvasEl.width);
  const font = `400 ${11 * scale}px ${fontFamily}`;
  const [gap, row] = [8 * scale, 18 * scale];
  ctx.font = font;
  let [x, y] = [gap, 0];
  const names = app.traces.map((trace) => { // the page shows the names beside the canvas, so the picture needs its own
    const text = shortExpr(trace.expr);
    const width = ctx.measureText(text).width + 4 * gap;
    if (x > gap && x + width > out.width) [x, y] = [gap, y + row];
    const place = { text, color: trace.color, x, y };
    x += width;
    return place;
  });
  const top = Math.ceil(y + row);
  out.height = canvasEl.height + top; // this also resets the context
  let bg = getComputedStyle(stageEl || canvasEl).backgroundColor || '#ffffff';
  if (bg === 'rgba(0, 0, 0, 0)' || bg === 'transparent') {
    bg = getComputedStyle(document.body).backgroundColor || '#ffffff';
  }
  ctx.fillStyle = bg;
  ctx.fillRect(0, 0, out.width, out.height);
  ctx.font = font;
  ctx.textBaseline = 'middle';
  for (const name of names) {
    ctx.fillStyle = name.color;
    ctx.fillRect(name.x, name.y + row / 2 - scale, 1.5 * gap, 2 * scale);
    ctx.fillStyle = color;
    ctx.fillText(name.text, name.x + 2 * gap, name.y + row / 2);
  }
  ctx.drawImage(canvasEl, 0, top);
  const a = h('a', { href: out.toDataURL('image/png'), download: `run-${run.id}.png`, hidden: true });
  document.body.append(a);
  a.click();
  a.remove();
}

function setColOpen(open) {
  colOpen = open;
  localStorage.setItem(COL_KEY, open ? '1' : '0');
  colEl.hidden = !open;
  drawStatusAndActions();
  drawColumn();
  requestMeasure();
  scheduleDraw();
}

function setCursors(a, b) {
  cursorA = a;
  cursorB = b;
  drawColumn();
  requestMeasure();
  scheduleDraw();
}

function drawColumn() {
  if (colOpen) column?.later();
}

function columnParts() {
  const steps = stepsOnPlot();
  const shown = shownStep(steps);
  return [
    steps.length > 1 && h('label', { class: 'plot-col-section plot-step' }, 'Step', h('select', { onchange: (e) => pickStep(Number(e.target.value)) },
      steps.map((s, i) => h('option', { value: String(i), selected: i === shown, disabled: Boolean(s.error) }, s.label)))),
    h('div', { class: 'plot-col-section' }, cursorParts()),
    h('div', { class: 'plot-col-section' }, measureParts(steps[shown]?.label)),
  ];
}

const numberCell = (value, unit, digits = 3) => h('td', { class: 'num', title: value === null ? '' : fmt(value, unit, 7) }, value === null ? '—' : short(value, unit, digits));

/** The value of a trace at a cursor. Until the exact one is there, it comes from the curve on the screen. */
function valueAt(expr, x, part) {
  const data = displayed.get(expr).data;
  const i = shownStep(data.steps);
  if (x === null || i < 0) return null;
  const at = exact.run === app.run ? exact.places.indexOf(x) : -1;
  if (at >= 0 && exact.steps.has(expr)) return exact.steps.get(expr)[i][part][at];
  const step = data.steps[i];
  return part === 'phase' ? interpolateAt(step.px, step.phase, x, true) : interpolateAt(step.x, step.y, x, Boolean(data.log));
}

function cursorParts() {
  if (cursorA === null && cursorB === null) {
    return [h('div', { class: 'plot-col-head' }, 'Cursors'), h('p', { class: 'hint' }, 'Click for A, Shift + click for B. The arrow keys move them.')];
  }
  const both = cursorA !== null && cursorB !== null;
  const places = [['A', cursorA, axisUnit], ['B', cursorB, axisUnit]];
  if (both) places.push(['B − A', cursorB - cursorA, axisUnit]);
  if (both && axisName === 'time' && cursorA !== cursorB) places.push(['1 / Δt', Math.abs(1 / (cursorB - cursorA)), 'Hz']);
  const rows = [];
  for (const { expr, color } of app.traces) {
    const data = displayed.get(expr)?.data;
    if (!data) continue;
    for (const [part, unit] of data.complex ? [['y', 'dB'], ['phase', 'deg']] : [['y', data.unit || '']]) {
      const [a, b] = [cursorA, cursorB].map((x) => valueAt(expr, x, part));
      rows.push(h('tr', null,
        part === 'phase' ? h('td', { class: 'hint' }, 'phase') : h('td', { title: expr }, h('span', { class: 'plot-swatch', style: { background: color } }), shortExpr(expr)),
        numberCell(a, unit), numberCell(b, unit), numberCell(a === null || b === null ? null : b - a, unit)));
    }
  }
  return [
    h('div', { class: 'plot-col-head' }, 'Cursors', h('button', { class: 'plot-chip-btn', title: 'Clear cursors (Esc)', onclick: () => setCursors(null, null) }, icon('close'))),
    h('table', { class: 'plot-table' }, h('tbody', null, places.map(([name, x, unit]) => h('tr', null, h('td', null, name), numberCell(x, unit, 4))))),
    rows.length > 0 && h('table', { class: 'plot-table' },
      h('thead', null, h('tr', null, h('th', null, 'Trace'), h('th', { class: 'num' }, 'A'), h('th', { class: 'num' }, 'B'), h('th', { class: 'num' }, 'Δ'))),
      h('tbody', null, rows)),
  ];
}

function measureParts(step) {
  const m = currentMeasure?.expr === selectedExpr ? currentMeasure : null;
  const head = h('div', { class: 'plot-col-head' }, measuredPart()[0] === null ? 'Measurements' : 'Measurements from A to B');
  if (!selectedExpr) return [head, h('p', { class: 'hint' }, 'Select a trace.')];
  const name = shortExpr(selectedExpr) + (step ? ` at ${step}` : '');
  const data = m?.data;
  const many = data?.rows.length > 1;
  const inDb = Boolean(displayed.get(selectedExpr)?.data.complex);
  const rows = (data?.names || []).map((id) => {
    const db = inDb && IN_DB.has(id);
    const [scale, unit] = PERCENT_MEAS.has(id) ? [100, '%'] : [1, db ? 'dB' : data.units[id]];
    const values = data.rows.map(({ values: v }) => (Number.isFinite(v[id]) && !(db && v[id] <= 0) ? (db ? 20 * Math.log10(v[id]) : v[id] * scale) : null));
    const shown = shownStep(data.rows);
    const value = values[shown] ?? null;
    if (value === null) return null;
    const notes = data.rows[shown]?.notes?.[id] || [];
    const all = values.filter((v) => v !== null);
    return h('div', { class: 'plot-meas-row' },
      h('span', { class: 'plot-meas-name', title: [MEAS_HINTS[id] || MEAS_NAMES[id] || id, ...notes].join(' ') },
        MEAS_NAMES[id] || id,
        id === 'pm' && h('small', null, 'for a loop gain only'),
        notes.map((text) => h('small', null, text))),
      h('span', { class: 'plot-meas-vals' }, h('span', { class: 'plot-meas-val' }, short(value, unit, 4)),
        many && h('span', { class: 'plot-meas-range' }, `${short(Math.min(...all), unit, 3)} – ${short(Math.max(...all), unit, 3)}`)),
      h('button', { class: 'plot-meas-check', title: 'Add a check of this value', onclick: () => openTab('checks', { expr: `${id}(${db ? `db(${selectedExpr})` : selectedExpr})` }) }, icon('plus')));
  }).filter(Boolean);
  return [
    head,
    h('div', { class: 'plot-col-sub code', title: name }, name),
    m?.error ? h('p', { class: 'bad' }, m.error) : rows.length ? rows : m && h('p', { class: 'hint' }, 'No measurements.'),
    many && rows.length > 0 && h('p', { class: 'hint' }, `Below each value: the range of all ${data.rows.length} steps.`),
  ];
}

// ---- runs popover -------------------------------------------------------------------------------------------------------------

function closeRunsPopover() {
  if (!runsPopEl) return;
  runsPopEl.remove();
  runsPopEl = null;
  runRows = null;
  runsBtnEl.setAttribute('aria-expanded', 'false');
  document.removeEventListener('pointerdown', onRunsOutside, true);
  document.removeEventListener('keydown', onRunsKey, true);
}

function onRunsOutside(e) {
  if (runsPopEl?.contains(e.target) || runsBtnEl?.contains(e.target)) return;
  closeRunsPopover();
}

function onRunsKey(e) {
  if (e.key === 'Escape') {
    e.preventDefault();
    e.stopPropagation();
    closeRunsPopover();
    runsBtnEl?.focus();
  }
}

async function changeRun(method, id, body) {
  try {
    await api(method, `/api/runs/${id}`, body);
    await readRuns();
  } catch (error) {
    report(error);
  }
}

function runRow(run) {
  const here = run.id === app.run;
  const count = run.steps.length;
  return h('div', { class: ['plot-run-row', here && 'active'], data: { runId: run.id } },
    here ? h('span', { class: 'plot-run-here' }, icon('right')) : h('input', {
      type: 'checkbox',
      checked: overlayIds.has(run.id),
      title: 'Lay this run over the plot',
      'aria-label': `Lay ${runButtonTitle(run)} over the plot`,
      onchange: (e) => {
        if (e.target.checked) overlayIds.add(run.id);
        else overlayIds.delete(run.id);
        pruneRuns();
        requestAllTraces();
        scheduleDraw();
      },
    }),
    h('button', {
      class: 'plot-run-main',
      data: { key: `run ${run.id}` },
      'aria-current': here && 'true',
      onclick: () => {
        showRun(run.id);
        closeRunsPopover();
        runsBtnEl.focus();
      },
    },
    h('span', { class: 'plot-run-title', title: run.title }, run.title),
    h('span', { class: 'plot-run-time' }, formatClock(run.created)),
    here && h('span', { class: 'badge' }, 'shown'),
    run.live && h('span', { class: 'badge' }, 'live'),
    count > 1 && h('span', { class: 'badge' }, `${count} steps`),
    isOld(run) && h('span', { class: 'badge warn' }, 'old circuit')),
    h('button', {
      class: 'btn quiet small icon-only',
      title: run.pinned ? 'Do not keep this run any longer' : 'Keep this run: newer runs do not push it out',
      data: { key: `keep ${run.id}` },
      'aria-pressed': String(run.pinned),
      onclick: () => changeRun('POST', run.id, { pinned: !run.pinned }),
    }, icon('pin')),
    h('button', { class: 'btn quiet small icon-only', title: 'Delete run', onclick: () => changeRun('DELETE', run.id) }, icon('trash')));
}

/** Put a box above its control (clear of the curves below), or below when there is no room. */
function placeAbove(anchor, el) {
  const box = anchor.getBoundingClientRect();
  el.style.left = `${Math.max(4, Math.min(box.left, innerWidth - el.offsetWidth - 6))}px`;
  el.style.top = `${box.top - el.offsetHeight - 4 >= 4 ? box.top - el.offsetHeight - 4 : box.bottom + 4}px`;
}
/** Put a box below its control, or above it when there is no room. */
function placeAt(anchor, el, alignRight = false) {
  const box = anchor.getBoundingClientRect();
  const left = alignRight ? box.right - el.offsetWidth : box.left;
  el.style.left = `${Math.max(4, Math.min(left, innerWidth - el.offsetWidth - 6))}px`;
  el.style.top = `${box.bottom + el.offsetHeight + 8 <= innerHeight ? box.bottom + 4 : Math.max(4, box.top - el.offsetHeight - 4)}px`;
}

function refreshRunsPopover() {
  runRows?.later();
}

function toggleRunsPopover() {
  if (runsPopEl) {
    closeRunsPopover();
    return;
  }
  runsPopEl = h('div', { class: 'plot-runs-pop', role: 'dialog', 'aria-label': 'Runs' });
  document.body.append(runsPopEl);
  runRows = panel(runsPopEl, () => (app.runs.length
    ? [app.runs.length > 1 && h('p', { class: 'hint' }, 'Click a run to show it. Tick a run to lay it over the plot.'), [...app.runs].reverse().map(runRow)]
    : h('p', { class: 'hint' }, 'No runs yet.')));
  runRows.draw();
  placeAt(runsBtnEl, runsPopEl, true);
  runsBtnEl.setAttribute('aria-expanded', 'true');
  document.addEventListener('pointerdown', onRunsOutside, true);
  document.addEventListener('keydown', onRunsKey, true);
  (runsPopEl.querySelector('.active .plot-run-main') || runsPopEl.querySelector('button'))?.focus();
}

// ---- "Add a trace" box --------------------------------------------------------------------------------------------------------

function buildAddOptions() {
  const opts = [];
  for (const net of allNets()) {
    opts.push({ value: `V(${net})`, label: `V(${netLabel(net)})`, hint: 'voltage' });
  }
  for (const part of app.state?.parts || []) {
    if (part.two_pin) {
      opts.push({ value: `I(${part.ref})`, label: `I(${part.ref})`, hint: 'current' });
      opts.push({ value: `P(${part.ref})`, label: `P(${part.ref})`, hint: 'power' });
    }
  }
  const selRef = app.sel?.ref;
  if (selRef) {
    const part = app.state?.parts?.find((p) => p.ref === selRef);
    if (part) {
      for (const pin of part.pins || []) {
        opts.push({ value: `I(${selRef}.${pin.num})`, label: `I(${selRef}.${pin.num})`, hint: pin.name || 'pin current' });
      }
    }
  }
  for (const src of app.state?.bench?.sources || []) {
    opts.push({ value: `I(${src.id})`, label: `I(${src.id})`, hint: 'supply current' });
  }
  for (const fn of app.info?.functions || []) {
    opts.push({ value: `${fn}(`, label: `${fn}(`, hint: 'function' });
  }
  return opts;
}

function closeAddList() {
  if (addListEl) {
    addListEl.remove();
    addListEl = null;
  }
  addHighlight = -1;
}

function showAddError(text) {
  if (!text) {
    addErrorEl?.remove();
    addErrorEl = null;
    addInputEl?.classList.remove('wrong');
    addInputEl?.removeAttribute('aria-invalid');
    return;
  }
  addInputEl?.classList.add('wrong');
  addInputEl?.setAttribute('aria-invalid', 'true');
  if (!addErrorEl) {
    addErrorEl = h('div', { class: 'plot-add-error bad', role: 'alert' });
    document.body.append(addErrorEl);
  }
  addErrorEl.textContent = text;
  placeAbove(addInputEl, addErrorEl);
}

function renderAddList(filter) {
  const words = filter.trim().toLowerCase().split(/\s+/).filter(Boolean);
  const all = buildAddOptions();
  addOptions = all.filter((o) => words.every((w) => `${o.value} ${o.label} ${o.hint}`.toLowerCase().includes(w))).slice(0, 40);
  if (!addOptions.length) {
    closeAddList();
    return;
  }
  if (!addListEl) {
    addListEl = h('div', { class: 'picker-list', role: 'listbox' });
    document.body.append(addListEl);
  }
  addListEl.replaceChildren(...addOptions.map((o, i) => h('div', {
    role: 'option',
    class: i === addHighlight && 'at',
    onpointerdown: (e) => {
      e.preventDefault();
      addInputEl.value = o.value;
      closeAddList();
      if (o.value.endsWith('(')) addInputEl.focus();
      else submitAddTrace();
    },
  }, h('span', { class: 'code' }, o.label), h('small', null, o.hint))));
  const box = addInputEl.getBoundingClientRect();
  addListEl.style.left = `${Math.max(4, Math.min(box.left, innerWidth - 260))}px`;
  addListEl.style.minWidth = `${Math.max(180, box.width)}px`;
  addListEl.style.maxHeight = `${Math.min(260, Math.max(120, innerHeight - box.bottom - 12))}px`;
  addListEl.style.top = box.bottom + 180 < innerHeight ? `${box.bottom + 2}px` : '';
  addListEl.style.bottom = box.bottom + 180 < innerHeight ? '' : `${innerHeight - box.top + 2}px`;
}

async function submitAddTrace() {
  const expr = addInputEl.value.trim();
  if (!expr) return;
  closeAddList();
  if (hasTrace(expr)) {
    showAddError('');
    addInputEl.value = '';
    return;
  }
  const run = currentRun();
  if (run) {
    try {
      const data = await api('GET', traceUrl(run.id, expr, null, null, Math.min(MAX_PIXELS, 400)));
      traceCache.set(traceCacheKey(run.id, expr, null, null), { data, n: 400 });
      displayed.set(expr, { runId: run.id, data });
    } catch (error) {
      if (error?.rerun) {
        traceErrors.set(`${run.id}\0${expr}`, { rerun: true, message: error.message });
        showAddError('');
        addInputEl.value = '';
        await probe(expr, { add: true });
        if (!app.jobs.size) startRun().catch(report);
        return;
      }
      showAddError(error?.message || String(error));
      return;
    }
  }
  showAddError('');
  addInputEl.value = '';
  selectedExpr = expr;
  await probe(expr, { add: true });
}

// ---- pointer & keyboard events ------------------------------------------------------------------------------------------------

function xFromClientX(clientX) {
  const cur = currentRange();
  if (!cur) return null;
  const rect = canvasEl.getBoundingClientRect();
  const plotW = Math.max(1, rect.width - MARGIN_LEFT - MARGIN_RIGHT);
  const frac = Math.max(0, Math.min(1, (clientX - rect.left - MARGIN_LEFT) / plotW));
  const a = tx(cur[0], axisLog);
  const b = tx(cur[1], axisLog);
  return invTx(a + (b - a) * frac, axisLog);
}

function cursorHit(clientX) {
  const cur = currentRange();
  if (!cur) return null;
  const rect = canvasEl.getBoundingClientRect();
  const plotW = Math.max(1, rect.width - MARGIN_LEFT - MARGIN_RIGHT);
  const a = tx(cur[0], axisLog);
  const b = tx(cur[1], axisLog);
  const sxClient = (val) => rect.left + MARGIN_LEFT + ((tx(val, axisLog) - a) / Math.max(1e-30, b - a)) * plotW;
  if (cursorA !== null && Math.abs(clientX - sxClient(cursorA)) <= CURSOR_HIT_PX) return 'cursorA';
  if (cursorB !== null && Math.abs(clientX - sxClient(cursorB)) <= CURSOR_HIT_PX) return 'cursorB';
  return null;
}

/** With the keyboard: the arrow keys move cursor A, with Shift cursor B. + and - zoom. */
function onCanvasKey(e) {
  const cur = currentRange();
  const way = { ArrowLeft: -1, ArrowRight: 1 }[e.key];
  const zoom = { '+': 1 / WHEEL_FACTOR, '=': 1 / WHEEL_FACTOR, '-': WHEEL_FACTOR }[e.key];
  if (!cur || !(way || zoom) || e.ctrlKey || e.metaKey || e.altKey) return;
  e.preventDefault();
  e.stopPropagation();
  const [a, b] = cur.map((x) => tx(x, axisLog));
  if (zoom) {
    const rect = canvasEl.getBoundingClientRect();
    zoomAt(rect.left + MARGIN_LEFT + (rect.width - MARGIN_LEFT - MARGIN_RIGHT) / 2, zoom);
    return;
  }
  const old = e.shiftKey ? cursorB : cursorA;
  const next = invTx(Math.min(b, Math.max(a, (old === null ? (a + b) / 2 : tx(old, axisLog)) + (way * (b - a)) / 200)), axisLog);
  if (e.shiftKey) setCursors(cursorA, next);
  else setCursors(next, cursorB);
}

function bindCanvasEvents() {
  canvasEl.addEventListener('keydown', onCanvasKey);
  canvasEl.addEventListener('pointerenter', () => { pointerInside = true; });
  canvasEl.addEventListener('pointerleave', () => {
    pointerInside = false;
    pointerPos = null;
    hoveredX = null;
    nearestStep = null;
    updateChipValues();
    scheduleDraw();
  });

  canvasEl.addEventListener('pointerdown', (e) => {
    if (!currentRange()) return;
    if (e.button === 1) {
      e.preventDefault();
      canvasEl.setPointerCapture(e.pointerId);
      dragState = { mode: 'pan', startX: e.clientX, startRange: [...currentRange()], moved: true };
      return;
    }
    if (e.button !== 0) return;
    const hit = cursorHit(e.clientX);
    if (hit) {
      e.preventDefault();
      canvasEl.setPointerCapture(e.pointerId);
      dragState = { mode: hit, startX: e.clientX, moved: true };
      return;
    }
    const rect = canvasEl.getBoundingClientRect();
    dragState = {
      mode: 'zoom',
      startX: e.clientX - rect.left,
      curX: e.clientX - rect.left,
      startClientX: e.clientX,
      moved: false,
      shiftKey: e.shiftKey,
      pointerId: e.pointerId,
    };
  });

  canvasEl.addEventListener('pointermove', (e) => {
    const rect = canvasEl.getBoundingClientRect();
    pointerPos = { x: e.clientX - rect.left, y: e.clientY - rect.top };
    hoveredX = xFromClientX(e.clientX);

    if (dragState) {
      if (dragState.mode === 'zoom') {
        dragState.curX = e.clientX - rect.left;
        if (!dragState.moved && Math.abs(dragState.curX - dragState.startX) >= DRAG_THRESHOLD) {
          dragState.moved = true;
          try { canvasEl.setPointerCapture(dragState.pointerId); } catch { /* pointer already up */ }
        }
      } else if (dragState.mode === 'pan') {
        const plotW = Math.max(1, rect.width - MARGIN_LEFT - MARGIN_RIGHT);
        const dxFrac = (dragState.startX - e.clientX) / plotW;
        const a = tx(dragState.startRange[0], axisLog);
        const b = tx(dragState.startRange[1], axisLog);
        const span = b - a;
        const full = effectiveFull();
        if (full) {
          range = clampRange(invTx(a + span * dxFrac, axisLog), invTx(b + span * dxFrac, axisLog), full);
        }
      } else if (dragState.mode === 'cursorA') cursorA = hoveredX;
      else cursorB = hoveredX;
      if (dragState.mode.startsWith('cursor')) {
        drawColumn();
        readExact();
      }
      scheduleDraw();
      return;
    }

    canvasEl.style.cursor = cursorHit(e.clientX) ? 'col-resize' : 'crosshair';
    updateChipValues();
    scheduleDraw();
  });

  canvasEl.addEventListener('pointerup', (e) => {
    if (!dragState) return;
    const ds = dragState;
    dragState = null;

    if (ds.mode === 'pan') {
      scheduleFetchZoom();
      return;
    }
    if (ds.mode === 'cursorA' || ds.mode === 'cursorB') {
      drawColumn();
      requestMeasure();
      return;
    }
    if (ds.mode === 'zoom') {
      if (ds.moved) {
        const x1 = xFromClientX(ds.startClientX);
        const x2 = xFromClientX(e.clientX);
        const full = effectiveFull();
        if (x1 !== null && x2 !== null && full && x1 !== x2) {
          range = clampRange(x1, x2, full);
          scheduleDraw();
          scheduleFetchZoom();
        }
      } else {
        const x = xFromClientX(e.clientX);
        if (x !== null) {
          if (nearestStep) pickedStep = nearestStep.index;
          if (!colOpen) setColOpen(true);
          if (ds.shiftKey) setCursors(cursorA, x);
          else setCursors(x, cursorB);
        }
      }
    }
  });

  canvasEl.addEventListener('dblclick', () => resetZoom());

  canvasEl.addEventListener('wheel', (e) => {
    if (!effectiveFull()) return;
    e.preventDefault();
    if (e.shiftKey) {
      const dir = (e.deltaY || e.deltaX) > 0 ? 0.12 : -0.12;
      panByFrac(dir);
    } else {
      const factor = e.deltaY > 0 ? WHEEL_FACTOR : 1 / WHEEL_FACTOR;
      zoomAt(e.clientX, factor);
    }
  }, { passive: false });
}

function handleRunsUpdate() {
  pruneRuns();
  const next = currentRun();
  if (!sameAnalysis(lastPrimary, next)) {
    range = null;
    fullRange = null;
    cursorA = null;
    cursorB = null;
  }
  const labels = (next?.steps || []).map((s) => s.label).join();
  if (labels !== lastPrimary?.labels) pickedStep = null;
  lastPrimary = next ? { id: next.id, analysis: next.analysis, path: next.path, labels } : null;
  drawStatusAndActions();
  drawChips();
  refreshRunsPopover();
  drawColumn();
  requestAllTraces();
  requestMeasure();
}

function handleTracesUpdate() {
  syncDisplayedTraces();
  drawChips();
  drawColumn();
  drawStatusAndActions();
  requestAllTraces();
  requestMeasure();
  scheduleDraw();
}

// ---- public API ---------------------------------------------------------------------------------------------------------------

export function debugState() {
  const cur = currentRange();
  const full = effectiveFull();
  return {
    panes: lastPanes.map((p) => ({ unit: p.unit, low: p.low, high: p.high })),
    range: cur ? [cur[0], cur[1]] : null,
    full: full ? [full[0], full[1]] : null,
    curves: lastCurveCount,
    key: lastKey,
    step: nearestStep ? nearestStep.index : pickedStep,
    held: [traceCache.size, measureCache.size],
    cursors: { a: cursorA, b: cursorB },
  };
}

export function init(root) {
  rootEl = root;
  colOpen = localStorage.getItem(COL_KEY) !== '0';

  chipsEl = h('div', { class: 'plot-chips' });
  addInputEl = h('input', {
    class: 'plot-add',
    type: 'text',
    placeholder: 'Add a trace',
    'aria-label': 'Add a trace',
    spellcheck: 'false',
    autocomplete: 'off',
    onfocus: () => renderAddList(addInputEl.value),
    oninput: () => {
      addHighlight = -1;
      showAddError('');
      renderAddList(addInputEl.value);
    },
    onblur: () => {
      closeAddList();
    },
    onkeydown: (e) => {
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        if (!addListEl) renderAddList(addInputEl.value);
        if (addOptions.length) {
          addHighlight = (addHighlight + (e.key === 'ArrowDown' ? 1 : -1) + addOptions.length) % addOptions.length;
          [...addListEl.children].forEach((c, i) => c.classList.toggle('at', i === addHighlight));
          addListEl.children[addHighlight]?.scrollIntoView({ block: 'nearest' });
        }
        e.preventDefault();
        e.stopPropagation();
      } else if (e.key === 'Enter') {
        e.preventDefault();
        e.stopPropagation();
        if (addListEl && addHighlight >= 0 && addOptions[addHighlight]) {
          const opt = addOptions[addHighlight];
          addInputEl.value = opt.value;
          closeAddList();
          if (!opt.value.endsWith('(')) submitAddTrace();
        } else {
          submitAddTrace();
        }
      } else if (e.key === 'Escape') {
        if (addListEl) {
          closeAddList();
          e.preventDefault();
          e.stopPropagation();
        } else if (addErrorEl) {
          showAddError('');
          e.preventDefault();
          e.stopPropagation();
        }
      }
    },
  });
  addWrapEl = h('div', { class: 'plot-add-wrap' }, addInputEl);
  statusEl = h('div', { class: 'plot-head-status' });
  actionsEl = h('div', { class: 'plot-head-actions' });

  const head = h('div', { class: 'plot-head' },
    chipsEl,
    addWrapEl,
    h('span', { class: 'plot-head-space' }),
    statusEl,
    actionsEl);

  canvasEl = h('canvas', { class: 'plot-canvas', role: 'application', tabindex: '0', 'aria-label': 'Empty plot' });
  emptyEl = h('div', { class: 'plot-empty', hidden: true });
  stageEl = h('div', { class: 'plot-stage' }, canvasEl, emptyEl);
  colEl = h('aside', { class: 'plot-col', 'aria-label': 'Cursors and measurements', hidden: !colOpen });

  const body = h('div', { class: 'plot-body' }, stageEl, colEl);

  // Keep the first child splitter (#split-plot) placed by main.js.
  root.append(head, body);
  chips = panel(chipsEl, chipParts);
  status = panel(statusEl, statusParts);
  actions = panel(actionsEl, actionParts);
  column = panel(colEl, columnParts);

  bindCanvasEvents();

  let resizeTimer = null;
  const ro = new ResizeObserver(() => {
    scheduleDraw();
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
      if (isVisible()) requestAllTraces();
    }, 150);
  });
  ro.observe(stageEl);

  const mo = new MutationObserver(() => {
    if (isVisible()) {
      requestAllTraces();
      requestMeasure();
      scheduleDraw();
    }
  });
  mo.observe(root, { attributes: true, attributeFilter: ['hidden'] });

  // Clear cursors on Escape when focus or pointer is in the plot.
  addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    if (runsPopEl || document.querySelector('dialog[open], .menu')) return;
    if (e.target.closest?.('input, textarea, select')) return;
    if ((pointerInside || root.contains(document.activeElement)) && (cursorA !== null || cursorB !== null)) {
      e.preventDefault();
      e.stopPropagation();
      setCursors(null, null);
    }
  }, true);

  on('runs', handleRunsUpdate);
  on('traces', handleTracesUpdate);
  on('state', () => {
    drawStatusAndActions();
    refreshRunsPopover();
  });
  on('theme', () => scheduleDraw());
  on('fit', () => {
    if (pointerInside) resetZoom();
  });

  const run = currentRun();
  lastPrimary = run ? { id: run.id, analysis: run.analysis, path: run.path, labels: run.steps.map((s) => s.label).join() } : null;
  syncDisplayedTraces();
  drawStatusAndActions();
  drawChips();
  drawColumn();
  if (isVisible()) {
    requestAllTraces();
    requestMeasure();
  }
  scheduleDraw();
}
