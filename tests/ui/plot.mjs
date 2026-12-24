// Plot and small charts: panes, readout, zoom, cursors, measurements, validation, sweep, AC, overlay, delete, old circuit.
import { bench } from './harness.mjs';

const assert = (cond, msg) => {
  if (!cond) throw new Error(msg);
};

async function setupBench(api, page) {
  const state = await api('GET', '/api/state');
  const next = structuredClone(state.bench);
  if (!next.sources.some((s) => s.id === 'SIG1')) {
    next.sources.push({
      id: 'SIG1',
      type: 'generator',
      plus: '/SENSE_IN',
      minus: '',
      on: true,
      shape: 'sine',
      offset: 0.2,
      amplitude: 0.05,
      frequency: 100,
      phase: 0,
      duty: 0.5,
      edge: 0,
      delay: 0,
      rout: 50,
      points: [],
      file: '',
    });
  }
  next.analysis = { type: 'tran', stop: '50m', step: null, start: 0, max_step: null, uic: false };
  next.probes = [];
  await api('PUT', '/api/bench', { rev: state.rev, bench: next });
  await page.evaluate(async () => {
    const c = await import('/js/core.js');
    await c.readState();
    await c.startRun();
    await c.probe('V(/OUT)', { add: true });
    await c.probe('V(/SENSE_IN)', { add: true });
    await c.probe('I(R1)', { add: true });
  });
}

function interpolateTrace(xs, ys, targetX) {
  if (!xs.length) return null;
  let lo = 0;
  let hi = xs.length - 1;
  while (hi - lo > 1) {
    const mid = (lo + hi) >> 1;
    if (xs[mid] <= targetX) lo = mid;
    else hi = mid;
  }
  if (xs[hi] === xs[lo]) return (ys[lo] + ys[hi]) / 2;
  const f = (targetX - xs[lo]) / (xs[hi] - xs[lo]);
  return ys[lo] + (ys[hi] - ys[lo]) * f;
}

const mainScenario = async ({ page, shot, until, api, click, forgive }) => {
  await until(() => document.querySelector('#top .project').textContent === 'sensor-board');
  // Make plot area comfortable for multi-pane screenshots.
  await page.evaluate(() => document.documentElement.style.setProperty('--plot', '340px'));

  const traceZoomRequests = [];
  page.on('request', (req) => {
    const u = req.url();
    if (u.includes('/api/trace?') && u.includes('from=') && u.includes('to=')) traceZoomRequests.push(u);
  });

  await setupBench(api, page);

  const dbg = () => page.evaluate(() => import('/js/plot.js').then((p) => p.debugState()));

  await until(async () => {
    const p = await import('/js/plot.js');
    const st = p.debugState();
    return st.panes.length === 2 && st.curves === 3 && st.full && st.full[1] > 0;
  });

  // Two panes: V and A
  const st0 = await dbg();
  const units = st0.panes.map((p) => p.unit);
  assert(units.includes('V') && units.includes('A'), `Expected V and A panes, got ${JSON.stringify(units)}`);
  assert(st0.curves === 3, `Expected 3 curves, got ${st0.curves}`);

  // Light screenshot of transient
  await shot('plot-tran-light');

  // Pointer readout agrees with /api/trace within 2%
  const runId = await page.evaluate(() => import('/js/core.js').then((c) => c.app.run));
  const canvasBox = await page.$eval('.plot-canvas', (el) => {
    const r = el.getBoundingClientRect();
    return { x: r.x, y: r.y, w: r.width, h: r.height };
  });
  const ptrX = canvasBox.x + 66 + (canvasBox.w - 66 - 14) * 0.5;
  const ptrY = canvasBox.y + 45;
  await page.mouse.move(ptrX, ptrY);
  await new Promise((r) => setTimeout(r, 150));

  const chipValText = await page.$eval('.plot-chip-val[data-expr="V(/OUT)"]', (el) => el.textContent.trim());
  assert(chipValText.length > 0, 'Expected pointer value text on V(/OUT) chip');
  const shownNum = await page.evaluate((t) => import('/js/core.js').then((c) => c.parseNumber(t)), chipValText);
  const fullData = await api('GET', `/api/trace?run=${runId}&expr=${encodeURIComponent('V(/OUT)')}&n=1200`);
  const midX = (st0.full[0] + st0.full[1]) * 0.5;
  const expectedVal = interpolateTrace(fullData.steps[0].x, fullData.steps[0].y, midX);
  const relErr = Math.abs(shownNum - expectedVal) / Math.max(Math.abs(expectedVal), 1e-6);
  assert(relErr <= 0.02, `Readout ${shownNum} differs from expected ${expectedVal} by ${(relErr * 100).toFixed(2)}%`);

  // Measurements column shows Frequency near 100 Hz for V(/OUT) (select V(/OUT) chip first)
  await page.evaluate(() => {
    const chips = [...document.querySelectorAll('.plot-chip')];
    chips.find((c) => c.title === 'V(/OUT)')?.click();
  });
  await until(() => {
    const col = document.querySelector('.plot-col');
    return col && col.textContent.includes('Frequency');
  });
  const freqText = await page.evaluate(() => {
    const rows = [...document.querySelectorAll('.plot-meas-row')];
    const row = rows.find((r) => r.textContent.includes('Frequency'));
    return row?.querySelector('.plot-meas-val')?.textContent?.trim() || '';
  });
  const freqVal = await page.evaluate((t) => import('/js/core.js').then((c) => c.parseNumber(t)), freqText);
  assert(Math.abs(freqVal - 100) < 10, `Expected Frequency near 100 Hz, got ${freqText} (${freqVal})`);

  // Drag zooms and sends from/to to the server
  const zStart = canvasBox.x + 66 + (canvasBox.w - 66 - 14) * 0.25;
  const zEnd = canvasBox.x + 66 + (canvasBox.w - 66 - 14) * 0.6;
  await page.mouse.move(zStart, ptrY);
  await page.mouse.down();
  await page.mouse.move(zEnd, ptrY, { steps: 6 });
  await page.mouse.up();
  await new Promise((r) => setTimeout(r, 350));
  const stZoom = await dbg();
  const fullSpan = st0.full[1] - st0.full[0];
  const zoomSpan = stZoom.range[1] - stZoom.range[0];
  assert(zoomSpan < fullSpan * 0.6, `Expected zoomed span < 60% of full, got ${zoomSpan} vs ${fullSpan}`);
  assert(traceZoomRequests.length > 0, 'Expected /api/trace request with from and to after zoom');

  // Double click resets zoom to full
  await page.mouse.click(ptrX, ptrY, { count: 2 });
  await new Promise((r) => setTimeout(r, 250));
  const stReset = await dbg();
  const resetSpan = stReset.range[1] - stReset.range[0];
  assert(Math.abs(resetSpan - fullSpan) / fullSpan < 0.01, `Expected double click to reset zoom, got ${resetSpan} vs ${fullSpan}`);

  // Click sets cursor A, shift+click sets cursor B, table shows difference
  const cAx = canvasBox.x + 66 + (canvasBox.w - 66 - 14) * 0.2;
  const cBx = canvasBox.x + 66 + (canvasBox.w - 66 - 14) * 0.45;
  await page.mouse.click(cAx, ptrY);
  await page.keyboard.down('Shift');
  await page.mouse.click(cBx, ptrY);
  await page.keyboard.up('Shift');
  await until(async () => {
    const p = await import('/js/plot.js');
    const c = p.debugState().cursors;
    return c.a !== null && c.b !== null;
  });
  const colText = await page.$eval('.plot-col', (el) => el.textContent);
  assert(colText.includes('B − A') && colText.includes('1 / Δt'), 'Expected cursor difference and 1 / Δt in column');
  await shot('plot-cursors');

  // Wrong expression V(/NOPE) shows error text and does not add trace
  const tracesBefore = await page.evaluate(() => import('/js/core.js').then((c) => c.app.traces.length));
  await page.type('.plot-add', 'V(/NOPE)');
  await page.keyboard.press('Enter');
  await until(() => {
    const err = document.querySelector('.plot-add-error.bad');
    return err && err.textContent.trim().length > 0;
  });
  const tracesAfter = await page.evaluate(() => import('/js/core.js').then((c) => c.app.traces.length));
  assert(tracesAfter === tracesBefore, `Expected V(/NOPE) not to add a trace (${tracesAfter} vs ${tracesBefore})`);
  const inputVal = await page.$eval('.plot-add', (el) => el.value);
  assert(inputVal === 'V(/NOPE)', `Expected input text to remain V(/NOPE), got ${inputVal}`);
  await page.keyboard.press('Escape');
  await page.$eval('.plot-add', (el) => { el.value = ''; });
  forgive(); // V(/NOPE) returns 422 on purpose

  // Sweep: 5 steps -> 5 curves per trace (3 traces => 15 curves)
  await page.evaluate(async () => {
    const c = await import('/js/core.js');
    const job = await c.runJob('/api/sweep', { path: 'R4', low: '10k', high: '100k', count: 5 });
    c.showRun(job.result.run);
  });
  await until(async () => {
    const p = await import('/js/plot.js');
    return p.debugState().curves === 15;
  });
  await shot('plot-sweep');

  // AC run: dB and phase panes with log axis
  await page.evaluate(async () => {
    const c = await import('/js/core.js');
    const job = await c.runJob('/api/run', { analysis: { type: 'ac', source: 'SIG1', start: 10, stop: '1M', points: 20 } });
    c.showRun(job.result.run);
  });
  await until(async () => {
    const p = await import('/js/plot.js');
    const st = p.debugState();
    const u = st.panes.map((x) => x.unit);
    return u.includes('dB') && u.includes('deg') && st.full && st.full[0] <= 11 && st.full[1] >= 900000;
  });
  await shot('plot-ac');

  // Overlay two runs (open runs popover, tick the previous sweep run while AC or tran is shown)
  await page.evaluate(async () => {
    const c = await import('/js/core.js');
    const tranRuns = c.app.runs.filter((r) => r.analysis.type === 'tran' && r.steps.length === 1);
    const sweepRuns = c.app.runs.filter((r) => r.steps.length === 5);
    if (tranRuns.length) c.showRun(tranRuns[0].id);
    if (sweepRuns.length) window.__ovRunId = sweepRuns[0].id;
  });
  await until(async () => (await import('/js/plot.js')).debugState().curves === 3);
  await click('.plot-run-btn');
  await until(() => document.querySelector('.plot-runs-pop'));
  const ovId = await page.evaluate(() => window.__ovRunId);
  await page.evaluate((id) => {
    const row = document.querySelector(`.plot-run-row[data-run-id="${id}"] input[type="checkbox"]`);
    row?.click();
  }, ovId);
  await until(async () => (await import('/js/plot.js')).debugState().curves === 18);
  await shot('plot-runs');

  // Delete a run from the popover
  const runCountBefore = await page.evaluate(() => import('/js/core.js').then((c) => c.app.runs.length));
  await page.evaluate((id) => {
    const del = document.querySelector(`.plot-run-row[data-run-id="${id}"] button[title="Delete run"]`);
    del?.click();
  }, ovId);
  await until((before) => import('/js/core.js').then((c) => c.app.runs.length === before - 1), runCountBefore);
  await page.keyboard.press('Escape');

  // Changed value shows "old circuit"
  await api('POST', '/api/set', { changes: { R4: '47k' } });
  await until(() => document.querySelector('.plot-head-status .badge.warn')?.textContent === 'old circuit');

  // Show all four chart functions in a dialog and take screenshot
  await page.evaluate(async () => {
    const { dialog, h } = await import('/js/core.js');
    const { histogram, bars, line, wave } = await import('/js/charts.js');
    const histValues = Array.from({ length: 80 }, (_, i) => 2.2 + Math.sin(i * 1.7) * 0.08 + Math.cos(i * 0.6) * 0.05);
    const barRows = [
      { label: 'U2.Vos', value: 0.0298, title: 'Offset voltage' },
      { label: 'R4.R', value: 0.0114, title: 'Feedback resistor' },
      { label: 'R3.R', value: -0.0086, title: 'Input resistor' },
      { label: 'R1.R', value: 0.0042, title: 'Divider resistor' },
      { label: 'C1.C', value: -0.0019, title: 'Filter capacitor' },
    ];
    const linePts = [
      [1000, 0.42], [2200, 0.68], [4700, 1.05], [10000, 1.48],
      [22000, 1.82], [47000, 2.02], [100000, 2.41],
    ];
    const grid = h('div', { style: { display: 'grid', 'grid-template-columns': '1fr 1fr', gap: '16px', padding: '4px' } },
      h('div', null, h('h3', { style: { 'margin-bottom': '6px' } }, 'Histogram'), histogram(histValues, { unit: 'V', limits: [2.08, 2.31] })),
      h('div', null, h('h3', { style: { 'margin-bottom': '6px' } }, 'Sensitivity bars'), bars(barRows, { unit: 'V' })),
      h('div', null, h('h3', { style: { 'margin-bottom': '6px' } }, 'Solve curve'),
        line(linePts, { xUnit: 'ohm', yUnit: 'V', log: true, target: 2.0, mark: { x: 47000, y: 2.02 } })),
      h('div', null, h('h3', { style: { 'margin-bottom': '6px' } }, 'Waveform preview'),
        wave((t) => Math.sin(t * Math.PI * 4), { from: 0, to: 1, width: 280, height: 68 })));
    dialog({ title: 'Small charts', body: grid, wide: true });
  });
  await until(() => document.querySelector('dialog[open] svg.chart'));
  await shot('plot-charts');
  await page.keyboard.press('Escape');
};

const darkScenario = async ({ page, shot, until, api }) => {
  await until(() => document.querySelector('#top .project').textContent === 'sensor-board');
  await page.evaluate(() => document.documentElement.style.setProperty('--plot', '340px'));
  await setupBench(api, page);
  await until(async () => {
    const p = await import('/js/plot.js');
    const st = p.debugState();
    return st.panes.length === 2 && st.curves === 3;
  });
  await shot('plot-tran-dark');
};

await bench('plot main', mainScenario, { theme: 'light', width: 1440, height: 900 });
await bench('plot dark', darkScenario, { theme: 'dark', width: 1440, height: 900 });
