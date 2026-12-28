// End-to-end test for the Analyze tab (Spectrum, Noise, Loop gain, Power and efficiency).
import { bench } from './harness.mjs';

const assert = (ok, message) => {
  if (!ok) throw new Error(message);
};

function parseHz(text) {
  const clean = text.replace(/\u00a0/g, ' ').replace('−', '-').trim();
  const m = /^([\d.]+)\s*(f|p|n|µ|u|m|k|M|G|T)?Hz$/i.exec(clean);
  if (!m) return NaN;
  const scale = { '': 1, f: 1e-15, p: 1e-12, n: 1e-9, µ: 1e-6, u: 1e-6, m: 1e-3, k: 1e3, M: 1e6, G: 1e9, T: 1e12 };
  return Number(m[1]) * (scale[m[2] || ''] ?? 1);
}

const scrollGroup = (page, group) => page.evaluate((g) => {
  const el = document.querySelector(`#tab-analyze [data-group="${g}"]`);
  if (el) el.scrollIntoView({ block: 'start' });
}, group);

const clickInGroup = (page, group, text) => page.evaluate((g, t) => {
  const btn = [...document.querySelectorAll(`#tab-analyze [data-group="${g}"] button`)].find((b) => b.textContent.trim() === t);
  if (!btn) throw new Error(`Button "${t}" not found in group "${g}"`);
  btn.click();
}, group, text);

const scenario = async ({ page, shot, until, click, fill, forgive }) => {
  const set = async (selector, text, enter = true) => {
    await fill(selector, text);
    if (enter) await page.keyboard.press('Enter');
    await page.evaluate(() => document.activeElement?.blur?.());
    await new Promise((r) => setTimeout(r, 50));
  };

  // Open Analyze tab.
  await click('#for-analyze');
  await until(() => document.querySelector('#tab-analyze [data-group="spectrum"]'));

  // Without a finished transient run, Spectrum prompts and offers "Run transient".
  const promptText = await page.$eval('#tab-analyze [data-group="spectrum"] .analyze-empty', (el) => el.textContent);
  assert(/transient/i.test(promptText), `Expected transient prompt, got: ${promptText}`);
  await page.evaluate(() => import('/js/core.js').then((c) => c.editBench((b) => { b.analysis = { type: 'ac', start: 10, stop: '100k', source: 'SIG1' }; })));
  await clickInGroup(page, 'spectrum', 'Run transient');
  await until(() => import('/js/core.js').then((c) => c.app.runs.some((r) => r.analysis?.type === 'tran' && r.steps?.some((s) => s.ok))));
  await until(() => [...document.querySelectorAll('#tab-analyze [data-group="spectrum"] button')].some((b) => b.textContent.trim() === 'Compute spectrum' && !b.disabled));

  const kept = await page.evaluate(() => import('/js/core.js').then((c) => c.app.state.bench.analysis.type));
  assert(kept === 'ac', `Run transient changed the analysis of the bench to ${kept}`);

  // ---- Spectrum ----
  await set('#tab-analyze [data-group="spectrum"] input[title="Trace for the spectrum"]', 'V(/SENSE_IN)');
  const firstSpectrum = page.waitForRequest((r) => r.url().endsWith('/spectrum'));
  await clickInGroup(page, 'spectrum', 'Compute spectrum');
  const firstAsked = await firstSpectrum;
  await until(() => document.querySelector('#tab-analyze [data-group="spectrum"] .study-result svg.chart'));
  const specText = await page.$eval('#tab-analyze [data-group="spectrum"] .study-result', (el) => el.textContent);
  assert(/dBV/.test(specText), `Expected dBV label in spectrum result, got: ${specText}`);
  assert(await page.$('#tab-analyze [data-group="spectrum"] table.analyze-table tbody tr'), 'Expected peaks table row in spectrum');

  // Toggle Linear and back to dB.
  await clickInGroup(page, 'spectrum', 'Linear');
  await until(() => !/dBV/.test(document.querySelector('#tab-analyze [data-group="spectrum"] .study-result table')?.textContent || ''));
  await clickInGroup(page, 'spectrum', 'dB');
  await until(() => /dBV/.test(document.querySelector('#tab-analyze [data-group="spectrum"] .study-result table')?.textContent || ''));

  await scrollGroup(page, 'spectrum');
  await shot('analyze-spectrum');

  // ---- Noise ----
  await set('#tab-analyze [data-group="noise"] input[title="Output net for noise"]', '/AMP_OUT');
  await set('#tab-analyze [data-group="noise"] input[title="Noise source"]', 'SIG1');
  await clickInGroup(page, 'noise', 'Run noise');
  await until(() => document.querySelector('#tab-analyze [data-group="noise"] .study-result svg.chart'));
  const noiseText = await page.$eval('#tab-analyze [data-group="noise"] .study-result', (el) => el.textContent);
  assert(/Output noise/.test(noiseText) && /Input noise/.test(noiseText), `Expected noise totals, got: ${noiseText}`);
  assert(/divides the output noise by the gain at each frequency/i.test(noiseText), `Expected input noise explanation, got: ${noiseText}`);
  assert(await page.$('#tab-analyze [data-group="noise"] table.analyze-table tbody tr'), 'Expected parts table row in noise');

  await scrollGroup(page, 'noise');
  await shot('analyze-noise');

  // ---- Loop gain ----
  await set('#tab-analyze [data-group="loop"] input[title="Pin for loop gain"]', 'U2.1');
  await clickInGroup(page, 'loop', 'Measure loop gain');
  await until(() => document.querySelectorAll('#tab-analyze [data-group="loop"] .study-result svg.chart').length === 2);

  const crossoverText = await page.evaluate(() => {
    const metrics = [...document.querySelectorAll('#tab-analyze [data-group="loop"] .analyze-metric')];
    const row = metrics.find((m) => m.querySelector('.hint')?.textContent === 'Crossover');
    return row?.querySelector('strong')?.textContent || '';
  });
  const crossoverHz = parseHz(crossoverText);
  assert(crossoverHz >= 85e3 && crossoverHz <= 95e3, `Expected U2.1 crossover between 85 and 95 kHz, got "${crossoverText}" (${crossoverHz} Hz)`);

  await scrollGroup(page, 'loop');
  await shot('analyze-loop');

  // ---- Power and efficiency ----
  await until(() => document.querySelector('#tab-analyze [data-group="balance"] .study-result table.analyze-table tbody tr'));
  const effBefore = await page.evaluate(() => {
    const metrics = [...document.querySelectorAll('#tab-analyze [data-group="balance"] .analyze-metric')];
    return metrics.find((m) => m.querySelector('.hint')?.textContent === 'Efficiency')?.querySelector('strong')?.textContent || '';
  });
  assert(effBefore === '-', `Expected efficiency "-" with no loads ticked, got "${effBefore}"`);

  // Tick first part as a load and verify efficiency updates.
  await click('#tab-analyze [data-group="balance"] table.analyze-table tbody input[type="checkbox"]');
  await until(() => {
    const metrics = [...document.querySelectorAll('#tab-analyze [data-group="balance"] .analyze-metric')];
    const txt = metrics.find((m) => m.querySelector('.hint')?.textContent === 'Efficiency')?.querySelector('strong')?.textContent || '';
    return /%/.test(txt);
  });

  await scrollGroup(page, 'balance');
  const energyHint = 'Coil and capacitor power can include energy stored or released between the ends of the averaging window.';
  const balanceHints = () => page.$$eval('#tab-analyze [data-group="balance"] .study-result p.hint.analyze-sub', (hints) => hints.map((el) => el.textContent));
  const hints = await balanceHints();
  assert(hints.includes(energyHint), `Expected stored energy hint for the capacitor, got: ${hints.join(' ')}`);
  await shot('analyze-balance');

  // The average can start later, when the circuit is settled.
  const later = page.waitForRequest((r) => /\/balance\?/.test(r.url()));
  await set('#tab-analyze [data-group="balance"] input[title^="Start of the average"]', '1m');
  assert(new URL((await later).url()).searchParams.get('from') === '0.001', 'The balance does not start at 1 ms');
  await until(() => document.querySelector('#tab-analyze [data-group="balance"] input[title^="Start of the average"]')?.value.replace(/\s/g, '') === '1ms'
    && !document.querySelector('#tab-analyze [data-group="balance"] header button').disabled);
  await set('#tab-analyze [data-group="balance"] input[title^="Start of the average"]', '0');

  // ---- Stored energy hint for transient coils and capacitors ----
  await until(() => !document.querySelector('#tab-analyze [data-group="balance"] header button').disabled);
  let balanceResponse;
  const mockBalance = (request) => new URL(request.url()).pathname.endsWith('/balance')
    ? request.respond({ status: 200, contentType: 'application/json', body: JSON.stringify(balanceResponse) })
    : request.continue();
  const balanceRow = (ref) => `#tab-analyze [data-group="balance"] input[aria-label="Count ${ref} as a load"]`;
  const showBalance = async (parts, window) => {
    balanceResponse = { input: 1, loads: 0, losses: 0.01, parts, window };
    await clickInGroup(page, 'balance', 'Refresh');
    await until((sel) => document.querySelector(sel), balanceRow(parts[0].ref));
  };
  await page.setRequestInterception(true);
  page.on('request', mockBalance);
  await showBalance([{ ref: 'L1', watts: 0.01 }], [0, 0.005]);
  assert((await balanceHints()).includes(energyHint), 'Expected stored energy hint for the coil alone');
  await showBalance([{ ref: 'L2', watts: 0 }, { ref: 'R1', watts: 0.01 }], [0, 0.005]);
  assert((await balanceHints()).length === 0, 'Unexpected stored energy hint without a coil or capacitor taking or releasing power');
  await showBalance([{ ref: 'L3', watts: 0.01 }], null);
  assert((await balanceHints()).length === 0, 'Unexpected stored energy hint without an averaging window');
  await page.setRequestInterception(false);
  page.off('request', mockBalance);
  await clickInGroup(page, 'balance', 'Refresh');
  await until((sel) => !document.querySelector(sel), balanceRow('L3'));

  // ---- An answer that comes while the user types does not take the text away ----
  const trace = '#tab-analyze [data-group="spectrum"] input[title="Trace for the spectrum"]';
  await scrollGroup(page, 'spectrum');
  await set(trace, 'V(+5V)');
  await fill(trace, 'V(/SEN');
  const reply = page.waitForResponse((r) => /\/balance/.test(r.url()));
  const tick = () => page.evaluate((s) => {
    document.querySelector('#tab-analyze [data-group="balance"] table.analyze-table tbody input[type="checkbox"]').click();
    return document.querySelector(s).value;
  }, trace);
  const texts = [await tick()];
  await reply;
  await new Promise((r) => setTimeout(r, 200));
  await page.keyboard.type('SE_IN)');
  texts.push(await page.$eval(trace, (el) => el.value));
  assert(texts.join(' ') === 'V(/SEN V(/SENSE_IN)', `The panel took the text of the user away: ${texts.join(' ')}`);
  await page.keyboard.press('Enter');
  await click('#tab-analyze [data-group="balance"] table.analyze-table tbody input[type="checkbox"]');

  // ---- A run that ends while the balance is on its way is not lost ----
  const newerRunId = await page.evaluate(async () => {
    const { runJob, readRuns } = await import('/js/core.js');
    document.querySelector('#tab-analyze [data-group="balance"] header button').click();
    const { result } = await runJob('/api/run', { live: false, analysis: { type: 'tran', stop: '5m' } });
    await readRuns();
    return result.run;
  });
  await until(() => import('/js/core.js').then((c) => {
    const newest = c.app.runs.filter((r) => r.analysis?.type === 'tran').at(-1);
    const old = /changed after/.test(document.querySelector('#tab-analyze [data-group="balance"]').textContent);
    return !old && document.querySelector('#tab-analyze [data-group="balance"] .analyze-intro').textContent.includes(`run ${newest.id} `);
  }));

  // ---- The CSV file holds the trace of the chart, also when the form changed ----
  await scrollGroup(page, 'spectrum');
  await set('#tab-analyze [data-group="spectrum"] input[title="Trace for the spectrum"]', 'V(/OUT)');
  const asked = page.waitForRequest((r) => r.url().endsWith('/spectrum/csv'));
  await clickInGroup(page, 'spectrum', 'CSV');
  const editedExport = await asked;
  assert(editedExport.url() === `${firstAsked.url()}/csv` && editedExport.postData() === firstAsked.postData(),
    'The CSV file does not use the run and form of the chart');

  // ---- A failed spectrum disables CSV until the window is corrected ----
  const spectrumGroup = '#tab-analyze [data-group="spectrum"]';
  const spectrumPath = `/api/runs/${newerRunId}/spectrum`;
  const chart = `${spectrumGroup} .study-result svg.chart`;
  const csv = `${spectrumGroup} button[title^="Save the spectrum"]`;
  const showSpectrum = () => until((chart, csv) => document.querySelector(chart) && document.querySelector(`${csv}:enabled`), chart, csv);
  const to = `${spectrumGroup} input[title="Spectrum end time"]`;
  await set(`${spectrumGroup} input[title="Spectrum start time"]`, '1m');
  await set(to, '4m');
  const valid = page.waitForResponse((r) => new URL(r.url()).pathname === spectrumPath);
  await clickInGroup(page, 'spectrum', 'Compute spectrum');
  assert((await valid).ok(), 'The 1 to 4 ms spectrum failed');
  await showSpectrum();

  await set(to, '6m');
  const failed = page.waitForResponse((r) => new URL(r.url()).pathname === spectrumPath);
  await clickInGroup(page, 'spectrum', 'Compute spectrum');
  assert((await failed).status() === 422, 'The 1 to 6 ms spectrum should fail on the 5 ms run');
  await until((sel) => /the window 1m to 6m is outside the data \([^)]+\)/.test(document.querySelector(sel)?.textContent || ''), `${spectrumGroup} .error-inline`);
  forgive(new RegExp(`^422 POST ${spectrumPath}$|^console: Failed to load resource: the server responded with a status of 422(?: \\([^)]+\\))?$`));
  assert(!await page.$(`${spectrumGroup} .study-result`), 'The old result still stands below the error');
  assert(await page.$(`${csv}:disabled`), 'CSV is still enabled after the spectrum failed');
  let strayExports = 0;
  const countExports = (r) => { if (r.url().endsWith('/spectrum/csv')) strayExports++; };
  page.on('request', countExports);
  await clickInGroup(page, 'spectrum', 'CSV');

  // Reversed bounds (start after end) are refused with a clear message and no plot.
  await set(`${spectrumGroup} input[title="Spectrum start time"]`, '4m');
  await set(to, '1m');
  const reversed = page.waitForResponse((r) => new URL(r.url()).pathname === spectrumPath);
  await clickInGroup(page, 'spectrum', 'Compute spectrum');
  assert((await reversed).status() === 422, 'The 4 to 1 ms reversed spectrum should fail');
  await until((sel) => /Spectrum start time must be less than end time\./.test(document.querySelector(sel)?.textContent || ''), `${spectrumGroup} .error-inline`);
  forgive(new RegExp(`^422 POST ${spectrumPath}$|^console: Failed to load resource: the server responded with a status of 422(?: \\([^)]+\\))?$`));
  assert(!await page.$(`${spectrumGroup} .study-result`), 'Expected no spectrum plot for reversed bounds');
  await set(`${spectrumGroup} input[title="Spectrum start time"]`, '1m');

  await set(to, '3m');
  await clickInGroup(page, 'spectrum', 'Compute spectrum');
  await showSpectrum();
  page.off('request', countExports);
  assert(strayExports === 0, 'Clicking CSV after the range error sent an export request');
  const corrected = page.waitForResponse((r) => r.url().endsWith('/spectrum/csv'));
  await clickInGroup(page, 'spectrum', 'CSV');
  const exported = await corrected;
  const { expr, low, high } = JSON.parse(exported.request().postData());
  assert(exported.ok() && new URL(exported.url()).pathname === `${spectrumPath}/csv`
    && expr === 'V(/OUT)' && low === 0.001 && high === 0.003, 'CSV did not export the corrected 1 to 3 ms spectrum for the new run');

  // ---- Changing the circuit marks results as old ----
  await page.evaluate(() => import('/js/core.js').then((c) => c.setValue('PSU1.volts', 11)));
  await until(() => {
    const groups = ['spectrum', 'noise', 'loop', 'balance'];
    return groups.every((g) => /The circuit changed after this study\./.test(document.querySelector(`#tab-analyze [data-group="${g}"]`)?.textContent || ''));
  });

  // ---- Tab row fits at smallest panel width (300 px) and 360 px ----
  await page.evaluate(() => {
    const last = document.querySelector('#tabs button:last-child');
    if (!last.querySelector('.count')) last.append(Object.assign(document.createElement('span'), { className: 'count', textContent: '12' }));
  });
  for (const width of [300, 360]) {
    await page.evaluate((w) => document.documentElement.style.setProperty('--side', `${w}px`), width);
    await new Promise((r) => setTimeout(r, 100));
    const overflow = await page.evaluate(() => {
      const tabs = document.getElementById('tabs');
      const panel = document.getElementById('tab-analyze');
      return {
        tabs: tabs.scrollWidth - tabs.clientWidth,
        panel: panel.scrollWidth - panel.clientWidth,
      };
    });
    assert(overflow.tabs <= 1, `Expected tabs to fit at ${width} px, overflow: ${overflow.tabs}px`);
    assert(overflow.panel <= 1, `Expected Analyze panel to fit at ${width} px, overflow: ${overflow.panel}px`);
  }
  await page.evaluate(() => document.documentElement.style.setProperty('--side', '330px'));
  await shot('analyze-narrow');
};

await bench('analyze light', scenario, { width: 1440, height: 900, keepBench: true });

await bench('buck loop pin selection', async ({ page, click, fill }) => {
  let loopRequests = 0;
  page.on('request', (r) => { if (new URL(r.url()).pathname === '/api/loop') loopRequests++; });
  await click('#for-analyze');
  const group = '#tab-analyze [data-group="loop"]';
  const pin = `${group} input[title="Pin for loop gain"]`;
  const measure = `${group} .panel-run button`;
  const disabled = () => page.$eval(measure, (b) => b.disabled);
  await page.waitForSelector(pin, { visible: true });
  assert(await page.$eval(pin, (el) => el.value === '' && el.placeholder === 'choose a pin'), 'Expected the buck loop picker to start empty');
  assert(await disabled(), 'Measure loop gain should be disabled without a pin');
  await clickInGroup(page, 'loop', 'Measure loop gain');
  await fill(pin, 'L1.1');
  assert(await disabled(), 'Typing without choosing a pin should not enable Measure loop gain');
  await page.keyboard.press('Enter');
  assert(await page.$eval(pin, (el) => el.value.startsWith('L1.1 (')), 'Expected the connected pin L1.1 to be selected');
  assert(!await disabled(), 'Choosing a pin should enable Measure loop gain immediately');
  assert(loopRequests === 0, 'Clicking Measure loop gain without a pin sent a request');
}, { project: 'examples/buck-converter', keepBench: true });
