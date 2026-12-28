// Analyze tab: spectrum, noise, loop gain, and power balance.

import { line } from './charts.js';
import { api, app, fmt, h, icon, netLabel, netOptions, numberBox, on, panel, partOf, picker, readRuns, runStudy, select } from './core.js';

let view = null;

// Forms and results persist across redraws.
const spectrum = {
  expr: '',
  window: 'hann',
  low: null,
  high: null,
  scale: 'db',
  row: null,
  busy: false,
  error: '',
  result: null,
  asked: null, // the run and the form of the result, so that the CSV file holds what the chart shows
  circuit: 0,
  seq: 0,
};

const noise = {
  output: '',
  source: '',
  start: 10,
  stop: 100e3,
  row: null,
  error: '',
  result: null,
  circuit: 0,
  seq: 0,
};

const loop = {
  pin: '',
  start: 10,
  stop: 10e6,
  row: null,
  error: '',
  result: null,
  circuit: 0,
  seq: 0,
};

const balance = {
  loadRefs: new Set(),
  row: null,
  busy: false,
  error: '',
  rerun: false, // the run does not hold the currents of all parts
  from: 0, // start of the average in seconds
  result: null,
  runId: null,
  fetchedRunId: null,
  circuit: 0,
  seq: 0,
};

const WINDOWS = [
  ['hann', 'Hann'],
  ['flattop', 'Flat top'],
  ['blackman', 'Blackman'],
  ['rect', 'Rect'],
];

const fmtDb = (v, unit = 'dB', digits = 3) => (v === null || v === undefined || !Number.isFinite(v) ? 'no data' : `${fmt(v, '', digits)}\u00a0${unit}`);
const dbUnitOf = (unit) => (unit === 'V' ? 'dBV' : unit === 'A' ? 'dBA' : 'dB');
const densityUnitOf = (unit) => String(unit || 'V/sqrt(Hz)').replace('sqrt(Hz)', '√Hz');
const oldNote = (state) => state.circuit !== app.state.circuit && h('p', { class: 'hint' }, 'The circuit changed after this study.');
const studyState = (state) => [state.row, state.error && h('p', { class: 'error-inline' }, state.error)];
const notesList = (notes) => notes?.length > 0 && h('div', { class: 'analyze-notes' }, notes.map((n) => h('p', { class: 'note' }, n)));

/** The name of a part. A click selects the part on the schematic. A source of the bench is no part. */
const refButton = (ref) => (partOf(ref) ? h('button', { class: 'ref', type: 'button', onclick: () => select({ kind: 'part', ref }, 'link') }, ref) : ref);

function isFinished(run, type) {
  return run?.analysis?.type === type && Array.isArray(run.steps) && run.steps.some((s) => s.ok);
}

const newestRun = (type) => [...app.runs].reverse().find((r) => isFinished(r, type)) || null;
const newestPowerRun = () => newestRun('tran') || newestRun('op');

function probeOptions() {
  const probes = app.state?.bench?.probes || [];
  return probes.map((expr) => ({ value: expr, label: expr, hint: 'probe' }));
}

function sourceOptions() {
  return (app.state?.bench?.sources || [])
    .filter((s) => s.on !== false)
    .map((s) => ({ value: s.id, label: s.id, hint: `${s.type} at ${netLabel(s.plus)}` }));
}

function pinOptions() {
  const list = [];
  for (const part of app.state?.parts || []) {
    for (const pin of part.pins || []) {
      if (!pin.net) continue;
      const id = `${part.ref}.${pin.num}`;
      list.push({ value: id, label: `${id} (${netLabel(pin.net)})`, hint: pin.name || part.value || '' });
    }
  }
  return list;
}

function defaultNet() {
  const ground = app.state?.ground || '';
  const nets = (app.state?.parts || [])
    .flatMap((p) => (p.pins || []).map((pin) => pin.net))
    .filter((n) => n && n !== ground);
  const unique = [...new Set(nets)];
  return unique.find((n) => /(^|\/)v?out$/i.test(n)) || unique.find((n) => /out/i.test(n)) || app.sel?.net || unique[0] || '';
}

function defaultPin() {
  const parts = app.state?.parts || [];
  for (const part of parts) {
    if (part.kind !== 'opamp') continue;
    const out = (part.pins || []).find((p) => p.type === 'output' && p.net);
    if (out) return `${part.ref}.${out.num}`;
  }
  return '';
}

function fillForms() {
  if (!spectrum.expr) {
    const firstProbe = app.state?.bench?.probes?.[0];
    if (firstProbe) spectrum.expr = firstProbe;
    else {
      const net = defaultNet();
      if (net) spectrum.expr = `V(${net})`;
    }
  }
  if (!noise.output) noise.output = defaultNet();
  const activeSources = sourceOptions();
  if (!noise.source || !activeSources.some((s) => s.value === noise.source)) {
    const gen = (app.state?.bench?.sources || []).find((s) => s.on !== false && s.type === 'generator');
    noise.source = gen ? gen.id : (activeSources[0]?.value || noise.source);
  }
  if (!loop.pin) loop.pin = defaultPin();
}

async function runJobStudy(state, path, body) {
  const seq = ++state.seq;
  const { circuit } = app.state;
  const job = await runStudy(state, view.later, path, body);
  if (seq !== state.seq) return null;
  if (job) {
    Object.assign(state, { result: job.result, circuit });
    view.later();
  }
  return job;
}

// ---- Spectrum ----------------------------------------------------------------------------------------------------------------------

/** Run a transient for a group. The analysis of the bench stays as it is. */
async function runTransient(state, analysis = app.state.bench.analysis, currents = false) {
  const job = await runStudy(state, view.later, '/api/run', {
    live: false,
    currents,
    analysis: analysis?.type === 'tran' ? analysis : { type: 'tran', ...(app.info?.analyses?.tran || { stop: '10m' }) },
  });
  if (!job) return;
  if (job.result?.error) state.error = job.result.error;
  await readRuns();
  view.later();
}

function spectrumBody() {
  const body = { expr: spectrum.expr.trim(), window: spectrum.window, points: 0 };
  if (typeof spectrum.low === 'number' && Number.isFinite(spectrum.low)) body.low = spectrum.low;
  if (typeof spectrum.high === 'number' && Number.isFinite(spectrum.high)) body.high = spectrum.high;
  return body;
}

async function computeSpectrum() {
  const run = newestRun('tran');
  if (!run) {
    Object.assign(spectrum, { asked: null, result: null, error: 'No finished transient run is available.' });
    view.draw();
    return;
  }
  const seq = ++spectrum.seq;
  const asked = { run: run.id, body: spectrumBody() };
  spectrum.busy = true;
  spectrum.error = '';
  view.draw();
  try {
    const result = await api('POST', `/api/runs/${asked.run}/spectrum`, asked.body);
    if (seq !== spectrum.seq) return;
    Object.assign(spectrum, { result, asked, circuit: run.circuit });
  } catch (error) {
    if (seq !== spectrum.seq) return;
    Object.assign(spectrum, { asked: null, result: null, error: error.message || String(error) });
  } finally {
    if (seq === spectrum.seq) {
      spectrum.busy = false;
      view.later();
    }
  }
}

async function downloadSpectrumCsv() {
  const { asked, seq } = spectrum;
  if (!asked || spectrum.busy) return;
  spectrum.error = '';
  try {
    const csv = await api('POST', `/api/runs/${asked.run}/spectrum/csv`, asked.body);
    const blob = new Blob([csv], { type: 'text/csv;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const link = h('a', { href: url, download: `spectrum-run${asked.run}.csv`, hidden: true });
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch (error) {
    if (seq !== spectrum.seq) return;
    spectrum.error = error.message || String(error);
    view.later();
  }
}

function spectrumResult() {
  const { result } = spectrum;
  if (!result) return null;
  const dbUnit = dbUnitOf(result.unit);
  const useDb = spectrum.scale === 'db';
  const trace = (result.traces || []).find((t) => Array.isArray(t.x) && t.x.length);
  const pts = [];
  let skippedZero = 0;

  if (trace) {
    for (let i = 0; i < trace.x.length; i++) {
      const f = trace.x[i];
      const v = trace.y[i];
      if (!Number.isFinite(f) || f <= 0) continue; // omit DC (0 Hz) on log axis
      if (useDb) {
        if (!Number.isFinite(v) || v <= 0) {
          skippedZero++;
          continue;
        }
        pts.push([f, 20 * Math.log10(v)]);
      } else if (Number.isFinite(v)) {
        pts.push([f, v]);
      }
    }
  }

  if (useDb && pts.length > 0) {
    let maxDb = -Infinity;
    for (const p of pts) if (p[1] > maxDb) maxDb = p[1];
    const floorDb = maxDb - 120;
    for (const p of pts) if (p[1] < floorDb) p[1] = floorDb;
  }

  const levelText = (val) => {
    if (!useDb) return fmt(val, result.unit, 3);
    if (!Number.isFinite(val) || val <= 0) return '—';
    return fmtDb(20 * Math.log10(val), dbUnit, 3);
  };

  return h('div', { class: 'study-result' },
    oldNote(spectrum),
    trace && result.traces.length > 1 && h('p', { class: 'hint' }, `Step: ${trace.label}`),
    h('p', { class: 'hint' }, `Resolution: ${fmt(result.resolution, 'Hz', 3)}`),
    pts.length > 0
      ? h('div', { class: 'chart-box' }, line(pts, {
        xUnit: 'Hz',
        log: true,
        dots: false,
        leftMargin: 60,
        yFormat: (v) => (useDb ? fmtDb(v, dbUnit, 3) : fmt(v, result.unit, 3)),
      }))
      : h('p', { class: 'hint' }, 'No non-zero frequency points to plot.'),
    skippedZero > 0 && h('p', { class: 'hint' }, `${skippedZero} zero-value ${skippedZero === 1 ? 'point' : 'points'} omitted from the dB chart.`),
    result.peaks?.length > 0 && h('table', { class: 'analyze-table' },
      h('thead', null, h('tr', null, h('th', null, 'Frequency'), h('th', { class: 'num' }, useDb ? `Level (${dbUnit})` : 'Level'))),
      h('tbody', null, result.peaks.map((p) => h('tr', null,
        h('td', null, fmt(p.f, 'Hz', 4)),
        h('td', { class: 'num' }, levelText(p.value)))))),
    notesList(result.notes));
}

function spectrumGroup() {
  const tran = newestRun('tran');
  const scaleSeg = h('div', { class: 'seg', role: 'group', 'aria-label': 'Spectrum scale' },
    [['db', 'dB'], ['linear', 'Linear']].map(([id, label]) => h('button', {
      type: 'button',
      'aria-pressed': String(spectrum.scale === id),
      onclick: () => {
        spectrum.scale = id;
        view.draw();
      },
    }, label)));

  const windowSel = h('select', {
    'aria-label': 'Spectrum window',
    onchange: (e) => { spectrum.window = e.target.value; },
  }, WINDOWS.map(([id, label]) => h('option', { value: id, selected: id === spectrum.window }, label)));

  return h('div', { class: 'group', data: { group: 'spectrum' } },
    h('header', null, h('h3', null, 'Spectrum')),
    !tran && h('div', { class: 'analyze-empty' },
      h('p', { class: 'hint' }, 'Run a transient analysis first to compute a spectrum.'),
      h('div', { class: 'panel-run' },
        h('button', {
          class: 'btn primary small',
          type: 'button',
          disabled: Boolean(spectrum.row),
          onclick: () => runTransient(spectrum),
        }, 'Run transient'))),
    h('div', { class: 'panel-form' },
      h('label', null, 'Trace'),
      picker({
        value: spectrum.expr,
        options: probeOptions,
        free: true,
        title: 'Trace for the spectrum',
        placeholder: 'V(/OUT)',
        onChange: (v) => { spectrum.expr = v; view.draw(); },
      }),
      h('label', null, 'Window'),
      windowSel,
      h('label', null, 'From'),
      numberBox({ value: spectrum.low, unit: 's', empty: 'start', title: 'Spectrum start time', min: 0, onChange: (v) => { spectrum.low = v; } }),
      h('label', null, 'To'),
      numberBox({ value: spectrum.high, unit: 's', empty: 'end', title: 'Spectrum end time', min: 0, onChange: (v) => { spectrum.high = v; } }),
      h('label', null, 'Scale'),
      scaleSeg),
    h('div', { class: 'panel-run' },
      h('button', {
        class: 'btn primary small',
        type: 'button',
        disabled: !tran || spectrum.busy || Boolean(spectrum.row),
        onclick: computeSpectrum,
      }, spectrum.busy ? 'Computing...' : 'Compute spectrum'),
      h('button', {
        class: 'btn small',
        type: 'button',
        disabled: !spectrum.asked || spectrum.busy,
        title: 'Save the spectrum below as a CSV file',
        onclick: downloadSpectrumCsv,
      }, 'CSV')),
    studyState(spectrum),
    !spectrum.error && spectrumResult());
}

// ---- Noise -------------------------------------------------------------------------------------------------------------------------

function noiseResult() {
  const { result } = noise;
  if (!result) return null;
  const outUnit = densityUnitOf(result.output_unit);
  const outTotalUnit = result.output_total_unit || 'V';
  const inTotalUnit = result.input_total_unit || 'V';
  const pts = (result.frequency || []).map((f, i) => [f, result.onoise?.[i]]);
  const small = (result.parts || []).filter((p) => p.share < 0.001).length;
  const hasSilent = Array.isArray(result.silent) && result.silent.length > 0;
  const otherNotes = (result.notes || []).filter((n) => !(hasSilent && /does not have the noise of the real part/.test(n)));

  const freqs = result.frequency || [];
  const bandNote = freqs.length >= 2
    ? `Input noise divides the output noise by the gain at each frequency from ${fmt(freqs[0], 'Hz', 3)} to ${fmt(freqs[freqs.length - 1], 'Hz', 3)}.`
    : 'Input noise divides the output noise by the gain at each frequency in the band.';

  return h('div', { class: 'study-result' },
    oldNote(noise),
    hasSilent && h('div', { class: 'note warning analyze-silent' },
      icon('warn'),
      h('p', null, `No noise data for: ${result.silent.join(', ')}. Real noise is higher than shown.`)),
    h('div', { class: 'analyze-metrics' },
      h('div', { class: 'analyze-metric' },
        h('span', { class: 'hint' }, 'Output noise'),
        h('strong', null, fmt(result.onoise_total, outTotalUnit, 3))),
      h('div', { class: 'analyze-metric' },
        h('span', { class: 'hint' }, 'Input noise'),
        h('strong', null, fmt(result.inoise_total, inTotalUnit, 3)))),
    h('p', { class: 'hint analyze-sub' }, bandNote),
    h('p', { class: 'chart-name' }, `Output noise density (${outUnit})`),
    h('div', { class: 'chart-box' }, line(pts, {
      xUnit: 'Hz',
      log: true,
      logY: true,
      dots: false,
      leftMargin: 64,
      yFormat: (v) => fmt(v, outUnit, 3),
    })),
    result.parts?.length > 0 && h('table', { class: 'analyze-table' },
      h('thead', null, h('tr', null, h('th', null, 'Part'), h('th', { class: 'num' }, 'RMS'), h('th', { class: 'num' }, 'Share'))),
      h('tbody', null, result.parts.filter((p) => p.share >= 0.001).map((p) => h('tr', null,
      h('td', null, refButton(p.ref)),
      h('td', { class: 'num' }, fmt(p.rms, outTotalUnit, 3)),
      h('td', { class: 'num' }, fmt(p.share * 100, '%', 3)))))),
    small > 0 && h('p', { class: 'hint analyze-sub' }, `${small} more with less than 0.1 % each.`),
    notesList(otherNotes));
}

function noiseGroup() {
  return h('div', { class: 'group', data: { group: 'noise' } },
    h('header', null, h('h3', null, 'Noise')),
    h('div', { class: 'panel-form' },
      h('label', null, 'Output'),
      picker({
        value: noise.output,
        options: () => netOptions({ ground: false }),
        free: true,
        title: 'Output net for noise',
        placeholder: 'choose a net',
        onChange: (v) => { noise.output = v; },
      }),
      h('label', null, 'Source'),
      picker({
        value: noise.source,
        options: sourceOptions,
        title: 'Noise source',
        placeholder: 'choose a source',
        onChange: (v) => { noise.source = v; },
      }),
      h('label', null, 'From'),
      numberBox({ value: noise.start, unit: 'Hz', title: 'Noise band start', min: 1e-6, onChange: (v) => { noise.start = v; } }),
      h('label', null, 'To'),
      numberBox({ value: noise.stop, unit: 'Hz', title: 'Noise band stop', min: 1e-6, onChange: (v) => { noise.stop = v; } })),
    !sourceOptions().length && h('p', { class: 'hint analyze-sub' }, 'Turn on a source in Power to run noise analysis.'),
    h('div', { class: 'panel-run' },
      h('button', {
        class: 'btn primary small',
        type: 'button',
        disabled: Boolean(noise.row),
        onclick: () => runJobStudy(noise, '/api/noise', {
          output: noise.output,
          source: noise.source,
          start: noise.start,
          stop: noise.stop,
        }),
      }, 'Run noise')),
    studyState(noise),
    !noise.error && noiseResult());
}

// ---- Loop gain ---------------------------------------------------------------------------------------------------------------------

function loopResult() {
  const { result } = loop;
  if (!result) return null;
  const freqs = result.f || [];
  const dbPts = freqs.map((f, i) => [f, result.db?.[i]]);
  const phasePts = freqs.map((f, i) => [f, result.phase?.[i]]);
  const hasCrossover = typeof result.crossover === 'number' && Number.isFinite(result.crossover);
  const hasPm = typeof result.phase_margin === 'number' && Number.isFinite(result.phase_margin);
  const hasGm = typeof result.gain_margin === 'number' && Number.isFinite(result.gain_margin);

  return h('div', { class: 'study-result' },
    oldNote(loop),
    h('div', { class: 'analyze-metrics' },
      h('div', { class: 'analyze-metric' },
        h('span', { class: 'hint' }, 'Crossover'),
        h('strong', null, hasCrossover ? fmt(result.crossover, 'Hz', 3) : 'none in the band')),
      h('div', { class: 'analyze-metric' },
        h('span', { class: 'hint' }, 'Phase margin'),
        h('strong', null, hasPm ? fmt(result.phase_margin, 'deg', 3) : 'none in the band')),
      h('div', { class: 'analyze-metric' },
        h('span', { class: 'hint' }, 'Gain margin'),
        h('strong', null, hasGm ? fmtDb(result.gain_margin, 'dB', 3) : 'none in the band'))),
    h('p', { class: 'chart-name' }, 'Magnitude (dB). Dashed: 0 dB.'),
    h('div', { class: 'chart-box' }, line(dbPts, {
      xUnit: 'Hz',
      log: true,
      dots: false,
      target: 0,
      leftMargin: 56,
      mark: hasCrossover ? { x: result.crossover, y: 0 } : null,
      yFormat: (v) => fmtDb(v, 'dB', 3),
    })),
    h('p', { class: 'chart-name' }, 'Phase (degrees). Dashed: −180°.'),
    h('div', { class: 'chart-box' }, line(phasePts, {
      xUnit: 'Hz',
      yUnit: 'deg',
      log: true,
      dots: false,
      target: -180,
      leftMargin: 56,
    })),
    notesList(result.notes));
}

function loopGroup() {
  const disabled = () => !loop.pin || Boolean(loop.row);
  const measure = h('button', {
    class: 'btn primary small',
    type: 'button',
    disabled: disabled(),
    onclick: () => {
      if (disabled()) return;
      measure.disabled = true;
      runJobStudy(loop, '/api/loop', { pin: loop.pin, start: loop.start, stop: loop.stop });
    },
  }, 'Measure loop gain');
  return h('div', { class: 'group', data: { group: 'loop' } },
    h('header', null, h('h3', null, 'Loop gain')),
    h('p', { class: 'hint analyze-intro' }, 'Choose the output of the amplifier or its feedback input.'),
    h('div', { class: 'panel-form' },
      h('label', null, 'Pin'),
      picker({
        value: loop.pin,
        options: pinOptions,
        title: 'Pin for loop gain',
        placeholder: 'choose a pin',
        onChange: (v) => { loop.pin = v; measure.disabled = disabled(); },
      }),
      h('label', null, 'From'),
      numberBox({ value: loop.start, unit: 'Hz', title: 'Loop gain band start', min: 1e-6, onChange: (v) => { loop.start = v; } }),
      h('label', null, 'To'),
      numberBox({ value: loop.stop, unit: 'Hz', title: 'Loop gain band stop', min: 1e-6, onChange: (v) => { loop.stop = v; } })),
    h('div', { class: 'panel-run' }, measure),
    studyState(loop),
    !loop.error && loopResult());
}

// ---- Power and efficiency ----------------------------------------------------------------------------------------------------------

async function fetchBalance() {
  const run = newestPowerRun();
  if (!run) return;
  const seq = ++balance.seq;
  balance.busy = true;
  balance.error = '';
  balance.rerun = false;
  balance.fetchedRunId = run.id;
  view.later(); // a new run starts this too
  const params = new URLSearchParams();
  if (balance.loadRefs.size) params.set('loads', [...balance.loadRefs].sort().join(','));
  if (run.analysis.type === 'tran' && balance.from) params.set('from', balance.from);
  const query = params.toString();
  try {
    const result = await api('GET', `/api/runs/${run.id}/balance${query ? `?${query}` : ''}`);
    if (seq !== balance.seq) return;
    Object.assign(balance, { result, runId: run.id, circuit: run.circuit });
  } catch (error) {
    if (seq !== balance.seq) return;
    balance.error = error.message || String(error);
    balance.rerun = Boolean(error.rerun);
  } finally {
    if (seq === balance.seq) {
      balance.busy = false;
      view.later();
      maybeFetchBalance(); // a run that ended during the request
    }
  }
}

function maybeFetchBalance() {
  if (app.tab !== 'analyze') return;
  const run = newestPowerRun();
  if (run && run.id !== balance.fetchedRunId && !balance.busy) fetchBalance();
}

function toggleLoad(ref, checked) {
  if (checked) balance.loadRefs.add(ref);
  else balance.loadRefs.delete(ref);
  fetchBalance();
}

function balanceResult() {
  const { result } = balance;
  if (!result) return null;
  const effText = result.efficiency === null || result.efficiency === undefined ? '-' : fmt(result.efficiency * 100, '%', 3);
  const parts = (result.parts || []).slice().sort((a, b) => b.watts - a.watts);

  return h('div', { class: 'study-result' },
    oldNote(balance),
    h('div', { class: 'analyze-metrics' },
      h('div', { class: 'analyze-metric' },
        h('span', { class: 'hint' }, 'Input'),
        h('strong', null, fmt(result.input, 'W', 3))),
      h('div', { class: 'analyze-metric' },
        h('span', { class: 'hint' }, 'Loads'),
        h('strong', null, fmt(result.loads, 'W', 3))),
      h('div', { class: 'analyze-metric' },
        h('span', { class: 'hint' }, 'Losses'),
        h('strong', null, fmt(result.losses, 'W', 3))),
      h('div', { class: 'analyze-metric' },
        h('span', { class: 'hint' }, 'Efficiency'),
        h('strong', null, effText))),
    notesList(result.notes), // above the parts: a large circuit has a long list
    parts.length > 0 && h('table', { class: 'analyze-table' },
      h('thead', null, h('tr', null,
        h('th', null, 'Load'),
        h('th', null, 'Part'),
        h('th', { class: 'num' }, 'Power'))),
      h('tbody', null, parts.map((p) => h('tr', null,
        h('td', { class: 'analyze-check' }, h('input', {
          type: 'checkbox',
          checked: balance.loadRefs.has(p.ref),
          'aria-label': `Count ${p.ref} as a load`,
          onchange: (e) => toggleLoad(p.ref, e.target.checked),
        })),
        h('td', null, refButton(p.ref)),
        h('td', { class: 'num' }, fmt(p.watts, 'W', 3)))))),
    result.unknown?.length > 0 && h('p', { class: 'hint analyze-sub' }, `Unknown power: ${result.unknown.join(', ')}`),
    result.window && parts.some((p) => /^[CL]\d/i.test(p.ref) && p.watts !== 0) && h('p', { class: 'hint analyze-sub' },
      'Coil and capacitor power can include energy stored or released between the ends of the averaging window.'));
}

function balanceGroup() {
  const run = newestPowerRun();
  return h('div', { class: 'group', data: { group: 'balance' } },
    h('header', null,
      h('h3', null, 'Power and efficiency'),
      run && h('button', {
        class: 'btn quiet small',
        type: 'button',
        disabled: balance.busy,
        onclick: fetchBalance,
      }, 'Refresh')),
    !run
      ? h('div', { class: 'analyze-empty' },
        h('p', { class: 'hint' }, 'Run a transient analysis first.'),
        h('div', { class: 'panel-run' },
          h('button', {
            class: 'btn primary small',
            type: 'button',
            disabled: Boolean(balance.row),
            onclick: () => runTransient(balance),
          }, 'Run transient')))
      : h('p', { class: 'hint analyze-intro' }, `Using run ${run.id} (${run.analysis.type === 'tran' ? 'transient' : 'operating point'}). Tick the parts that count as loads.`),
    run?.analysis.type === 'tran' && h('div', { class: 'panel-form' },
      h('label', null, 'Average from'),
      numberBox({ value: balance.from, unit: 's', title: 'Start of the average. Leave out the time in which the circuit settles.', min: 0, onChange: (v) => { balance.from = v; fetchBalance(); } })),
    studyState(balance),
    run && balance.error && balance.rerun && h('div', { class: 'panel-run' },
      h('button', {
        class: 'btn primary small',
        type: 'button',
        disabled: Boolean(balance.row),
        onclick: () => runTransient(balance, run.analysis, true),
      }, 'Run again with all currents')),
    !balance.error && balanceResult());
}

export async function init(root) {
  view = panel(root, () => {
    fillForms();
    return [spectrumGroup(), noiseGroup(), loopGroup(), balanceGroup()];
  });
  view.draw();
  maybeFetchBalance();
  on('state', () => view.later());
  on('circuit', () => view.later());
  on('runs', () => {
    view.later();
    maybeFetchBalance();
  });
  on('tab', ({ name }) => {
    if (name === 'analyze') {
      view.later();
      maybeFetchBalance();
    }
  });
}
