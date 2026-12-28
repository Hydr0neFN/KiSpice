// End-to-end test for Power, Tune, Parts, Debug and Checks tabs in light and dark themes.
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { bench } from './harness.mjs';

const assert = (ok, message) => {
  if (!ok) throw new Error(message);
};

/** A Touchstone file of a ferrite bead between two ports: 0.15 ohm and 1.5 uH, with 600 ohm across the coil. */
function beadFile() {
  const rows = ['# MHZ S RI R 50'];
  for (let i = 0; i <= 80; i++) {
    const f = 1e6 * 10 ** (i / 27);
    const x = 2 * Math.PI * f * 1.5e-6;
    const under = 600 ** 2 + x ** 2;
    const [re, im] = [0.15 + 600 * x ** 2 / under, 600 ** 2 * x / under];
    const size = (re + 100) ** 2 + im ** 2;
    const same = [(re * (re + 100) + im ** 2) / size, 100 * im / size];
    const through = [100 * (re + 100) / size, -100 * im / size];
    rows.push([f / 1e6, ...same, ...through, ...through, ...same].map((v) => v.toPrecision(8)).join(' '));
  }
  return rows.join('\n');
}

/** An IBIS file with two chips: SHIFTED has other pin numbers than the comparator U3, DUAL has the same. The outputs have two strengths. */
function chipFile() {
  const volts = [-5, -2, -1, -0.6, 0, 1, 2, 3, 4, 5, 7, 10];
  const table = (name, amps) => [`[${name}]`, ...volts.map((v) => [v, amps(v), 0.7 * amps(v), 1.4 * amps(v)].map((x) => x.toPrecision(5)).join(' '))];
  const output = (name, size) => [`[Model] ${name}`, 'Model_type 3-state', 'C_comp 5pF 4pF 6pF', '[Voltage Range] 5 4.5 5.5',
    ...table('Pulldown', (v) => size * Math.tanh(v / 1.5)), ...table('Pullup', (v) => -size * Math.tanh(v / 1.5)),
    '[Ramp]', 'dV/dt_r 3/1n 2.5/1.5n 3.5/0.8n', 'dV/dt_f 3/1n 2.5/1.5n 3.5/0.8n'];
  const signals = ['Y1 OUT', 'A1 IN', 'B1 IN', 'GND GND', 'B2 IN', 'A2 IN', 'Y2 OUT', 'VCC POWER'];
  const chip = (name, first) => [`[Component] ${name}`, '[Manufacturer] none', '[Package]', 'R_pkg 0.1 NA NA', 'L_pkg 3nH NA NA', 'C_pkg 1pF NA NA',
    '[Pin] signal_name model_name', ...signals.map((s, i) => `${first + i} ${s}`)];
  return ['[IBIS Ver] 3.2', '[File Name] dual.ibs', '[File Rev] 1', ...chip('SHIFTED', 11), ...chip('DUAL', 1), '[Model Selector] OUT', 'WEAK 4 mA', 'STRONG 24 mA',
    ...output('WEAK', 0.004), ...output('STRONG', 0.024), '[Model] IN', 'Model_type Input', 'Vinl = 0.8', 'Vinh = 2', 'C_comp 3pF NA NA', '[Voltage Range] 5 4.5 5.5', '[End]'].join('\n');
}

const scenario = (theme) => async ({ page, shot, until, api, click, fill, server, forgive }) => {
  const set = async (selector, text, enter = true) => {
    await fill(selector, text);
    if (enter) await page.keyboard.press('Enter');
    await page.evaluate(() => document.activeElement?.blur?.());
    await new Promise((r) => setTimeout(r, 50));
  };
  const core = (fn, ...args) => page.evaluate(new Function('args', `return import('/js/core.js').then((core) => (${fn})(core, ...args))`), args);

  await until(() => document.querySelector('#tab-power .entry[data-id="PSU1"]'));

  // ---- Power ----
  // The input of the new bench floats, so the LED is on or off: 9.6 mA or 18.7 mA
  const psuText = await page.$eval('#tab-power .entry[data-id="PSU1"] .entry-read', (e) => e.textContent);
  assert(/12\s*V, current not computed \(check floating nets\)/.test(psuText), `PSU1 with a floating input: ${psuText}`);

  await core((c) => c.select({ kind: 'net', net: '/SENSE_IN' }));
  await click('#tab-power .group header button');
  await until(() => [...document.querySelectorAll('.menu button')].some((b) => /Signal generator/.test(b.textContent)));
  await page.evaluate(() => [...document.querySelectorAll('.menu button')].find((b) => /Signal generator/.test(b.textContent)).click());
  await until(() => import('/js/core.js').then((c) => c.app.state.bench.sources.some((s) => s.type === 'generator')));
  await until(() => document.querySelector('#tab-power .entry[data-id="SIG1"]'));

  await set('#tab-power .entry[data-id="SIG1"] input[title="SIG1 amplitude"]', '0.05');
  await until(() => import('/js/core.js').then((c) => c.app.state.bench.sources.find((s) => s.id === 'SIG1')?.amplitude === 0.05));
  await set('#tab-power .entry[data-id="SIG1"] input[title="SIG1 offset"]', '0.2');
  await set('#tab-power .entry[data-id="SIG1"] input[title="SIG1 frequency"]', '100');
  await until(() => import('/js/core.js').then((c) => c.app.state.bench.sources.find((s) => s.id === 'SIG1')?.frequency === 100));
  await until(() => /9\.6\d*\s*mA/.test(document.querySelector('#tab-power .entry[data-id="PSU1"] .entry-read').textContent));

  await shot(`panels-power-${theme}`);

  // A new state does not take the text that the user types, and the focus stays on a control that the redraw makes new.
  const amplitude = '#tab-power .entry[data-id="SIG1"] input[title="SIG1 amplitude"]';
  await click(amplitude);
  await page.type(amplitude, '0.07');
  await core((c) => c.editBench((b) => { b.sources[0].volts = 11; }));
  assert((await page.$eval(amplitude, (e) => `${e.value} ${document.activeElement === e}`)).endsWith('0.07 true'), 'the typed text is gone');
  assert(await page.$eval('#tab-power input[title="PSU1 volts"]', (e) => e.value.startsWith('12')), 'the panel was drawn while the user typed');
  await page.keyboard.press('Escape');
  await page.evaluate(() => document.activeElement.blur());
  await until(() => document.querySelector('#tab-power input[title="PSU1 volts"]').value.startsWith('11'));
  await core((c) => c.editBench((b) => { b.sources[0].volts = 12; }));

  await click('#tab-power .entry[data-id="SIG1"] button[title="Switch SIG1 off"]');
  await until(() => import('/js/core.js').then((c) => c.app.state.bench.sources.find((s) => s.id === 'SIG1')?.on === false));
  await until(() => document.activeElement?.title === 'Switch SIG1 on');
  await click('#tab-power .entry[data-id="SIG1"] button[title="Switch SIG1 on"]');
  await until(() => import('/js/core.js').then((c) => c.app.state.bench.sources.find((s) => s.id === 'SIG1')?.on === true));

  await click('#tab-power .entry[data-id="SIG1"] button[title="Remove SIG1"]');
  await until(() => import('/js/core.js').then((c) => !c.app.state.bench.sources.some((s) => s.id === 'SIG1')));

  // Undo brings SIG1 back.
  await page.evaluate(() => document.activeElement?.blur?.());
  await page.keyboard.down('Control');
  await page.keyboard.press('z');
  await page.keyboard.up('Control');
  await until(() => import('/js/core.js').then((c) => c.app.state.bench.sources.some((s) => s.id === 'SIG1')));

  // Unpowered row: error sits below Add (order: 2) so fixing the number and clicking Add once works.
  await core((c) => c.editBench((b) => { b.sources = []; }));
  await until(() => document.querySelector('#tab-power .unpowered-row input.number'));
  await fill('#tab-power .unpowered-row input.number', 'abc');
  await page.keyboard.press('Enter');
  await until(() => document.querySelector('#tab-power .unpowered-row > .number-error'));
  const errBelow = await page.$eval('#tab-power .unpowered-row', (row) => {
    const err = row.querySelector('.number-error');
    const btn = row.querySelector('button.btn');
    return getComputedStyle(err).order === '2' && err.getBoundingClientRect().top >= btn.getBoundingClientRect().bottom - 1;
  });
  assert(errBelow, 'unpowered-row error must appear below the Add button');
  await fill('#tab-power .unpowered-row input.number', '5');
  await click('#tab-power .unpowered-row button.btn');
  await until(() => import('/js/core.js').then((c) => c.app.state.bench.sources.some((s) => s.volts === 5)));
  await core((c) => c.editBench((b) => {
    b.sources = [
      { id: 'PSU1', type: 'psu', plus: '/VIN', minus: '', volts: 12, limit: 0.5, rout: 0.01, ramp: 0, on: true },
      { id: 'SIG1', type: 'generator', plus: '/SENSE_IN', minus: '', shape: 'sine', offset: 0.2, amplitude: 0.05, frequency: 100, phase: 0, duty: 0.5, edge: 0, delay: 0, rout: 50, points: [], file: '', on: true },
    ];
  }));
  await until(() => document.querySelector('#tab-power .entry[data-id="PSU1"]'));

  // Configure transient 50 ms so Tune sweep/solve/Monte Carlo work on max(V(/OUT)).
  await core((c) => c.editBench((b) => {
    b.analysis = { type: 'tran', stop: '50m', step: null, start: 0, max_step: null, uic: false };
    const sig = b.sources.find((s) => s.id === 'SIG1');
    if (sig) Object.assign(sig, { shape: 'sine', offset: 0.2, amplitude: 0.05, frequency: 100, on: true });
  }));
  await until(() => import('/js/core.js').then((c) => c.app.state.bench.analysis.type === 'tran'));

  // ---- Tune ----
  await click('#for-tune');
  await until(() => document.querySelector('#tab-tune .tune[data-path="PSU1.volts"]'));

  const sliderBefore = (await api('GET', '/api/state')).bench.sources.find((s) => s.id === 'PSU1').volts;
  const rangeRect = await page.$eval('#tab-tune .tune[data-path="PSU1.volts"] input[type="range"]', (el) => {
    el.scrollIntoView({ block: 'center' });
    const r = el.getBoundingClientRect();
    return { x: r.left + r.width * 0.5, y: r.top + r.height * 0.5 };
  });
  await page.mouse.move(rangeRect.x, rangeRect.y);
  await page.mouse.down();
  await page.mouse.move(rangeRect.x + 25, rangeRect.y);
  await page.mouse.up();
  await until(() => import('/js/core.js').then((c) => c.app.state.bench.sources.find((s) => s.id === 'PSU1')?.volts !== 12));
  const sliderAfter = (await api('GET', '/api/state')).bench.sources.find((s) => s.id === 'PSU1').volts;
  assert(sliderAfter !== sliderBefore, `Expected PSU1 slider drag to change server value from ${sliderBefore}`);
  assert(await page.$('#tab-tune .tune[data-path="PSU1.volts"] input[type="range"]'), 'Expected PSU1 slider to remain in panel');

  // Put PSU1 back to 12 V so solve & writeback behave predictably.
  await core((c) => c.setValue('PSU1.volts', 12));
  await until(() => import('/js/core.js').then((c) => Math.abs(c.app.state.bench.sources.find((s) => s.id === 'PSU1').volts - 12) < 0.01));

  // Tune rejects inverted variable bounds and keeps the saved interval.
  await page.evaluate(() => [...document.querySelectorAll('#tab-tune button')].find((b) => b.textContent === 'Add a variable').click());
  await set('#tab-tune input[aria-label="K1 high"]', '1k');
  await until(() => import('/js/core.js').then((c) => c.app.state.bench.vars.find((v) => v.name === 'K1')?.high === 1000));
  const savedK1 = (await api('GET', '/api/state')).bench.vars.find((v) => v.name === 'K1');
  const [rejected] = await Promise.all([
    page.waitForResponse((r) => r.request().method() === 'PUT' && new URL(r.url()).pathname === '/api/bench'),
    set('#tab-tune input[aria-label="K1 low"]', '100k'),
  ]);
  assert(rejected.status() === 422, `Expected inverted K1 bounds to give 422, got ${rejected.status()}`);
  await until(() => document.querySelector('#tab-tune p.error-inline')?.textContent === 'vars: K1: low must be below high');
  const keptK1 = (await api('GET', '/api/state')).bench.vars.find((v) => v.name === 'K1');
  assert(keptK1.low === savedK1.low && keptK1.high === savedK1.high, 'Expected K1 bounds to stay unchanged after the refusal');
  forgive(/^422 PUT \/api\/bench$|^console: Failed to load resource: the server responded with a status of 422(?: \([^)]+\))?$/);
  await click('#tab-tune button[title="Remove K1"]');
  await until(() => import('/js/core.js').then((c) => !c.app.state.bench.vars.some((v) => v.name === 'K1')));

  // Invalid Steps text shows count examples, not component SI examples (tuning P10).
  await set('#tab-tune input[title="Number of steps"]', 'abc');
  await until(() => {
    const input = document.querySelector('#tab-tune input[title="Number of steps"], #tab-tune input[aria-label="Number of steps"]');
    const err = input && document.getElementById(input.getAttribute('aria-describedby') || '');
    return err?.textContent === 'This is not a number. Examples: 5, 10, 50.';
  });

  // Sweep with 5 steps.
  await set('#tab-tune input[aria-label="Number of steps"]', '5');
  await page.evaluate(() => [...document.querySelectorAll('#tab-tune button')].find((b) => b.textContent === 'Run the sweep').click());
  await until(() => import('/js/core.js').then((c) => c.app.runs.some((r) => r.kind === 'sweep' || r.steps.length === 5)));
  await until(() => [...document.querySelectorAll('#tab-tune button')].find((b) => b.textContent === 'Run the sweep')?.disabled === false);

  // Find R4 for max(V(/OUT)) = 2.
  await fill('#tab-tune input[title="Value to find"]', 'R4');
  await until(() => [...document.querySelectorAll('.picker-list [role="option"] span')].some((o) => o.textContent === 'R4'));
  await page.evaluate(() => [...document.querySelectorAll('.picker-list [role="option"]')].find((o) => o.querySelector('span').textContent === 'R4').dispatchEvent(new PointerEvent('pointerdown', { bubbles: true })));
  await set('#tab-tune input[aria-label="Measurement to reach"]', 'max(V(/OUT))');
  await set('#tab-tune input[title="Target"]', '2');
  await page.evaluate(() => [...document.querySelectorAll('#tab-tune button')].find((b) => b.textContent === 'Find it').click());
  await until(() => /gives/.test(document.querySelector('#tab-tune')?.textContent || ''));

  // Monte Carlo with 10 runs.
  await set('#tab-tune input[title="Number of Monte Carlo runs"]', '10');
  await page.evaluate(() => [...document.querySelectorAll('#tab-tune button')].find((b) => b.textContent === 'Monte Carlo').click());
  await until(() => /Mean [\d.]+\s*V/.test(document.querySelector('#tab-tune')?.textContent || ''));

  // Set R4 to 75k so writeback appears, then write it to the schematic file.
  await core((c) => c.setValue('R4', 75000));
  await core((c) => c.readState());
  await until(() => [...document.querySelectorAll('#tab-tune h3')].some((h) => h.textContent === 'Write to the schematic'));
  await page.evaluate(() => document.querySelectorAll('#toasts .toast').forEach((t) => t.remove()));
  await shot(`panels-tune-${theme}`);

  const schPath = join(server.folder, 'sensor-board.kicad_sch');
  const schBefore = readFileSync(schPath, 'utf8');
  assert(await page.evaluate(() => !document.querySelector('#tab-tune .wb-also')), 'Non-shared resistor should have no shared-symbol note');
  await page.evaluate(() => [...document.querySelectorAll('#tab-tune button')].find((b) => /^Write \d+ value/.test(b.textContent)).click());
  await until(() => document.querySelector('dialog[open]'));
  const singleDialog = await page.evaluate(() => document.querySelector('dialog[open]').textContent);
  assert(!singleDialog.includes('This also changes'), `Non-shared resistor confirmation should not warn about another ref: ${singleDialog}`);
  await page.evaluate(() => [...document.querySelectorAll('dialog footer button')].find((b) => b.textContent === 'Write').click());
  await until(() => /Backup:/.test(document.querySelector('#toasts')?.textContent || ''));
  const schAfter = readFileSync(schPath, 'utf8');
  assert(schBefore !== schAfter, 'Expected writeback to update the schematic file');

  // Shared sheet symbol: conflicting values blocked, single selection warns before write and Cancel preserves both, identical values allowed.
  let postedWrite = 0;
  let sharedPlan = [
    { ref: 'R3', kind: 'R', number: 3000, old: '1k', new: '3k', file: '/tmp/channel.kicad_sch', uuids: ['uuid-shared'], also: ['R4'], problem: '' },
    { ref: 'R4', kind: 'R', number: 4000, old: '1k', new: '4k', file: '/tmp/channel.kicad_sch', uuids: ['uuid-shared'], also: ['R3'], problem: '' },
  ];
  await page.setRequestInterception(true);
  const intercept = (req) => {
    if (req.url().endsWith('/api/writeback')) {
      if (req.method() === 'POST') {
        postedWrite += 1;
        req.respond({ status: 500, contentType: 'application/json', body: JSON.stringify({ error: 'unexpected write' }) });
        return;
      }
      req.respond({ status: 200, contentType: 'application/json', body: JSON.stringify({ changes: sharedPlan, locks: [] }) });
      return;
    }
    req.continue();
  };
  page.on('request', intercept);
  try {
    await core((c) => c.readState());
    await until(() => [...document.querySelectorAll('#tab-tune .wb-row strong')].some((el) => el.textContent === 'R3'));
    const wbRowsText = await page.evaluate(() => [...document.querySelectorAll('#tab-tune .wb-row')].map((el) => el.textContent).join(' | '));
    assert(wbRowsText.includes('Also changes R4') && wbRowsText.includes('channel.kicad_sch'), `Expected shared-symbol alias on plan rows: ${wbRowsText}`);
    const conflictText = await page.evaluate(() => document.querySelector('#tab-tune [role="alert"]')?.textContent || '');
    assert(conflictText.includes('R3 and R4 share a symbol in channel.kicad_sch. Select one value to write, or give both the same value.'), `Expected shared-symbol conflict alert: ${conflictText}`);
    assert(await page.evaluate(() => document.querySelector('#tab-tune button[data-key="write"]').disabled), 'Expected Write button to be disabled on shared-symbol conflict');

    await page.evaluate(() => document.querySelector('#tab-tune input[aria-label="Write R4"]').click());
    await until(() => !document.querySelector('#tab-tune button[data-key="write"]').disabled);
    await page.evaluate(() => document.querySelector('#tab-tune button[data-key="write"]').click());
    await until(() => document.querySelector('dialog[open]'));
    const sharedDialog = await page.evaluate(() => document.querySelector('dialog[open]').textContent);
    assert(sharedDialog.includes('This also changes R4 (same symbol in channel.kicad_sch).'), `Expected confirmation to name R4: ${sharedDialog}`);
    await page.evaluate(() => [...document.querySelectorAll('dialog footer button')].find((b) => b.textContent === 'Cancel').click());
    await until(() => !document.querySelector('dialog[open]'));
    assert(postedWrite === 0, 'Cancel must not send a write request');
    assert(await page.evaluate(() => document.querySelector('#tab-tune input[aria-label="Write R3"]').checked && !document.querySelector('#tab-tune input[aria-label="Write R4"]').checked), 'Cancel must preserve selection');

    sharedPlan = sharedPlan.map((c) => ({ ...c, number: 3000, new: '3k' }));
    await page.evaluate(() => document.querySelector('#tab-tune input[aria-label="Write R4"]').click());
    await core((c) => c.readState());
    await until(() => document.querySelector('#tab-tune button[data-key="write"]').textContent === 'Write 2 values');
    assert(await page.evaluate(() => !document.querySelector('#tab-tune [role="alert"]') && !document.querySelector('#tab-tune button[data-key="write"]').disabled), 'Identical values for shared symbol should be allowed');
  } finally {
    page.off('request', intercept);
    await page.setRequestInterception(false);
  }

  // ---- Parts ----
  await page.evaluate(() => document.querySelector('#for-parts').click());
  await until(() => document.querySelector('#tab-parts .parts-table'));
  await page.evaluate(() => document.querySelectorAll('#toasts .toast').forEach((t) => t.remove()));
  await shot(`panels-parts-list-${theme}`);

  await set('#tab-parts input[type="search"]', 'U2');
  await until(() => document.querySelectorAll('#tab-parts .parts-table tbody tr.link').length >= 1);
  await page.evaluate(() => [...document.querySelectorAll('#tab-parts .parts-table tbody tr.link')].find((tr) => tr.textContent.includes('U2')).click());
  await until(() => document.querySelector('#tab-parts .part-head strong')?.textContent === 'U2');
  await page.evaluate(() => document.querySelectorAll('#toasts .toast').forEach((t) => t.remove()));
  await shot(`panels-parts-detail-${theme}`);

  const hasLtspice = await core((c) => Boolean(c.app.state.ltspice));
  if (hasLtspice) {
    await page.select('#tab-parts select[aria-label="Model source"]', 'ltspice');
    await set('#tab-parts input[aria-label="Search LTspice library"]', 'LT1001');
    await until(() => [...document.querySelectorAll('#tab-parts .model-item')].some((b) => b.textContent.includes('LT1001')));
    await page.evaluate(() => [...document.querySelectorAll('#tab-parts .model-item')].find((b) => b.textContent.includes('LT1001')).click());
    await until(() => document.querySelector('#tab-parts .pin-map'));
    await page.select('#tab-parts select[aria-label="Model source"]', 'auto');
    await click('#tab-parts .model-actions button');
    await until(() => !document.querySelector('#tab-parts .pin-map'));
  }

  // SPICE text on R1: a whole model gets a pin table, a text that KiSpice cannot use has a reason, and a line can name the pins itself.
  await page.evaluate(() => [...document.querySelectorAll('#tab-parts button')].find((b) => b.textContent.includes('All parts')).click());
  await set('#tab-parts input[type="search"]', 'R1');
  await page.evaluate(() => [...document.querySelectorAll('#tab-parts .parts-table tbody tr.link')].find((tr) => tr.querySelector('.part-ref')?.textContent === 'R1').click());
  await until(() => document.querySelector('#tab-parts .part-head strong')?.textContent === 'R1');
  await page.select('#tab-parts select[aria-label="Model source"]', 'spice');
  for (const [text, table, reason] of [
    ['.subckt x 1 2\nR1 1 2 2k\n.ends', true, 'The model has pin numbers without names. Check the pin table.'],
    ['NOT VALID SPICE {{{', false, 'No line of the text is on a pin of the part. Write {1} for the pin 1.'],
    ['R1 {1} {2} 2k', false, ''],
  ]) {
    await fill('#tab-parts textarea[aria-label="SPICE text"]', text);
    await click('#tab-parts ::-p-text(Use this text)'); // a real click: the focus leaves the text, so that the panel can draw
    await until((t, r) => Boolean(document.querySelector('#tab-parts .pin-map')) === t
      && document.querySelector('#tab-parts .part-title')?.textContent.includes('SPICE text')
      && (document.querySelector('#tab-parts .part-head ~ .note.warning')?.textContent || '') === r, table, reason);
    if (!table) continue;
    await page.evaluate(() => document.querySelector('#tab-parts .pin-map').scrollIntoView({ block: 'end' }));
    await shot(`panels-parts-text-${theme}`);
  }

  // S-parameters: the list has the ways to use the file, and a file that KiSpice cannot read has a reason.
  const openPart = async (ref) => {
    await page.evaluate(() => [...document.querySelectorAll('#tab-parts button')].find((b) => b.textContent.includes('All parts')).click());
    await set('#tab-parts input[type="search"]', ref);
    await page.evaluate((r) => [...document.querySelectorAll('#tab-parts .parts-table tbody tr.link')].find((tr) => tr.querySelector('.part-ref')?.textContent === r).click(), ref);
    await until((r) => document.querySelector('#tab-parts .part-head strong')?.textContent === r, ref);
    await page.select('#tab-parts select[aria-label="Model source"]', 'file');
  };
  const addFile = async (name, text) => {
    const path = join(server.folder, name);
    writeFileSync(path, text);
    await (await page.$('#tab-parts input[type="file"]')).uploadFile(path);
    await until((n) => [...document.querySelectorAll('#tab-parts .model-list > *')].some((e) => e.textContent.includes(n)), name);
  };
  const useModel = (text) => page.evaluate((t) => [...document.querySelectorAll('#tab-parts .model-item')].find((b) => b.textContent.includes(t)).click(), text);
  await openPart('R7');
  await addFile('bead.s2p', beadFile());
  await addFile('broken.s2p', '# GHz S RI R 50\n1 0 0 what');
  const shown = await page.$$eval('#tab-parts .model-list > *', (rows) => rows.map((r) => r.textContent));
  assert(JSON.stringify(shown) === JSON.stringify(['A part between the two portsbead.s2pfits the data2 pins', 'A part from the line to groundbead.s2p2 pins', 'All ports, and their common groundbead.s2p3 pins',
    'broken.s2p KiSpice cannot read this line of the file: 1 0 0 what']), `the list of files: ${JSON.stringify(shown)}`);
  // The fit of a big file takes some seconds: the page says that it works, and the message goes away with the answer.
  let go = null;
  const hold = (request) => {
    if (request.url().includes('/api/part')) go = () => request.continue();
    else request.continue();
  };
  await page.setRequestInterception(true);
  page.on('request', hold);
  await useModel('A part between the two ports');
  await until(() => /computes the new model/.test(document.querySelector('#tab-parts .model-section.working .model-wait')?.textContent || ''));
  await shot(`panels-parts-wait-${theme}`);
  go();
  await until(() => !document.querySelector('#tab-parts .model-wait'));
  page.off('request', hold);
  await page.setRequestInterception(false);
  await until(() => document.querySelector('#tab-parts .pin-map') && !document.querySelector('#tab-parts .pin-map .note')
    && document.querySelector('#tab-parts .model-section .hint').textContent === 'Uses the S-parameters of kispice-models/bead.s2p.');
  await until(() => /DC resistance/.test(document.querySelector('#tab-parts').textContent));
  await page.evaluate(() => document.querySelectorAll('#toasts .toast').forEach((t) => t.remove()));
  await shot(`panels-parts-network-${theme}`);
  // The symbol for KiCad gets the letter of the part.
  await page.evaluate(() => [...document.querySelectorAll('#tab-parts button')].find((b) => b.textContent === 'Make a KiCad symbol').click());
  await until(() => /Symbol KiSpice:bead created\./.test(document.querySelector('#toasts').textContent));
  assert(/\(symbol "bead"[^]*?\(property "Reference" "R"/.test(readFileSync(join(server.folder, 'kispice.kicad_sym'), 'utf8')), 'the reference of the new symbol');
  await openPart('Q1');
  await useModel('All ports');
  await until(() => [...document.querySelectorAll('#tab-parts .pin-map select')].map((s) => s.selectedOptions[0].textContent).join() === '1 B,3 C,2 E');
  await core((c) => Promise.all(['R7', 'Q1'].map((ref) => c.setPart(ref, { model: null }))));

  // IBIS: the table of the chip sets what an output does. A text that KiSpice cannot read stays in its box, with the reason.
  await openPart('U3');
  await addFile('dual.ibs', chipFile());
  // The chip that fits the part has a mark, and it is before the other one.
  await until(() => [...document.querySelectorAll('#tab-parts .model-item')].map((b) => b.textContent).filter((t) => t.includes('dual.ibs')).join() === 'DUALdual.ibspins fit8 pins,SHIFTEDdual.ibs8 pins');
  await useModel('DUAL');
  await until(() => document.querySelector('#tab-parts .chip-table'));
  const saved = (key, value) => until((k, v) => import('/js/core.js').then((c) => JSON.stringify(c.app.state.bench.parts.U3.model[k]) === v), key, JSON.stringify(value));
  const alarm = (low, high) => until((a, b) => import('/js/core.js').then((c) => {
    const volts = c.app.op?.ok && parseFloat(document.querySelector('#tab-parts table').rows[1].cells[3].textContent);
    return volts >= a && volts <= b;
  }), low, high);
  const firstCells = await page.$$eval('#tab-parts .chip-table tbody tr', (rows) => rows.map((r) => r.cells[0].textContent));
  assert(firstCells.join() === '1 Y1,2 -A1,3 +B1,5 +B2,6 -A2', `the pins of the chip: ${firstCells}`);
  assert(await page.evaluate(() => [...document.querySelectorAll('#tab-parts button')].every((b) => b.textContent !== 'Make a KiCad symbol' || !b.offsetParent)), 'a chip of an IBIS file has no button for a symbol');
  const state = '#tab-parts select[aria-label="State of the pin 1"]';
  const logic = '#tab-parts input[aria-label="Logic of the pin 1"]';
  await page.select(state, 'high');
  await saved('states', { 1: 'high' });
  await alarm(4.6, 4.7); // 0.9 mA from an output of 4 mA
  await page.select('#tab-parts select[aria-label="Buffer of the pin 1"]', 'STRONG');
  await saved('buffers', { 1: 'STRONG' });
  await alarm(4.93, 4.95);
  await page.select('#chip-corner', 'slow');
  await saved('corner', 'slow');
  await alarm(4.9, 4.929);
  await page.select(state, 'logic');
  await until((box) => document.activeElement === document.querySelector(box), logic);
  await page.keyboard.type('!A1');
  await page.keyboard.press('Enter');
  await saved('states', { 1: '!A1' });
  await until(() => /^\S+\s*mV/.test(document.querySelector('#tab-parts table').rows[1].cells[3].textContent)); // A1 is on 2.5 V
  await fill(logic, 'A1 &');
  await page.keyboard.press('Enter');
  await until((box) => document.querySelector(box).matches('.wrong') && document.querySelector(box).value === 'A1 &' && /^KiSpice cannot read 'A1 &'/.test(document.querySelector(box).nextSibling.textContent), logic);
  await page.evaluate(() => document.querySelectorAll('#toasts .toast').forEach((t) => t.remove()));
  await page.evaluate(() => document.querySelector('#tab-parts .chip-table').scrollIntoView({ block: 'end' }));
  await shot(`panels-parts-chip-${theme}`);
  await page.select(state, '');
  await saved('states', {});
  await until((s) => document.querySelector(s).value === 'off' && !document.querySelector(s).matches('.own-value'), state);
  // The new model of U3 takes a while, and the user goes on with R7. Then a second change of U3 has the first one too.
  const held = [];
  const holdChip = (request) => {
    if (request.url().includes('/api/part') && JSON.parse(request.postData()).ref === 'U3') held.push(request);
    else request.continue();
  };
  await page.setRequestInterception(true);
  page.on('request', holdChip);
  await page.select(state, 'high');
  await until(() => document.querySelector('#tab-parts .model-wait'));
  await openPart('R7');
  assert(!await page.$('#tab-parts .model-wait'), 'R7 does not wait for U3');
  await useModel('A part between the two ports');
  await until(() => import('/js/core.js').then((c) => c.app.state.bench.parts.R7?.model?.path === 'kispice-models/bead.s2p'));
  await openPart('U3');
  await until(() => document.querySelector('#tab-parts .model-wait'));
  await page.select('#chip-corner', 'fast');
  await until(() => new Promise((done) => setTimeout(() => done(true), 400)));
  const second = JSON.parse(held[1].postData()).changes.model;
  assert(second.corner === 'fast' && second.states[1] === 'high', `the second change lost the first one: ${JSON.stringify(second)}`);
  // An error belongs to its part, also when it comes late.
  await openPart('R7');
  await held[0].continue();
  await held[1].respond({ status: 400, contentType: 'application/json', body: '{"error": "no such corner"}' });
  await until(() => /U3: no such corner/.test(document.querySelector('#toasts')?.textContent || ''));
  assert(!await page.$('#tab-parts .error-inline'), 'the page of R7 shows the error of U3');
  forgive(/400/);
  page.off('request', holdChip);
  await page.setRequestInterception(false);
  await saved('states', { 1: 'high' });
  await core((c) => c.setPart('R7', { model: null }));
  await page.evaluate(() => document.querySelectorAll('#toasts .toast').forEach((t) => t.remove()));
  await openPart('U3');
  await until(() => document.querySelector('#tab-parts .chip-table') && !document.querySelector('#tab-parts .model-wait'));
  // A chip with other numbers: the user chooses its pins.
  await useModel('SHIFTED');
  await until(() => document.querySelector('#tab-parts .part-head ~ .note.warning')?.textContent === 'The file has no pin for 1, 2 (-), 3 (+), 4 (V-), 5 (+), 6 (-), 8 (V+). Choose the pins of the chip in the table.');
  for (const [pin, name] of [[1, '11 Y1'], [2, '12 A1'], [4, '14 GND'], [8, '18 VCC']]) {
    await fill(`#tab-parts input[title="Pin of the chip for the pin ${pin}"]`, name.slice(3));
    await until((n) => [...document.querySelectorAll('.picker-list [role="option"]')].some((o) => o.textContent === n), name);
    await page.evaluate((n) => [...document.querySelectorAll('.picker-list [role="option"]')].find((o) => o.textContent === n).dispatchEvent(new PointerEvent('pointerdown', { bubbles: true })), name);
    await until((p, n) => import('/js/core.js').then((c) => c.app.state.bench.parts.U3.model.pins?.[p] === n), pin, name.slice(0, 2));
  }
  await saved('pins', { 1: '11', 2: '12', 4: '14', 8: '18' });
  const chosen = () => page.$$eval('#tab-parts .chip-table tbody tr', (rows) => rows.map((r) => `${r.cells[0].textContent}=${r.querySelector('input').value}`).join());
  assert(await chosen() === '1 Y1=11 Y1,2 -=12 A1,3 +=,4 V-=14 GND,5 +=,6 -=,8 V+=18 VCC', `the pins that the user chose: ${await chosen()}`);
  await fill('#tab-parts input[title="Pin of the chip for the pin 2"]', 'Automatic');
  await page.keyboard.press('Enter');
  await saved('pins', { 1: '11', 4: '14', 8: '18' });
  await until(() => document.querySelector('#tab-parts input[title="Pin of the chip for the pin 2"]').value === '');
  await shot(`panels-parts-chip-pins-${theme}`);
  await core((c) => c.setPart('U3', { model: null }));

  // Restore R1 to automatic so the board simulates cleanly for Debug and Checks.
  await core((c) => c.setPart('R1', { model: null }));
  await until(() => import('/js/core.js').then((c) => c.app.op?.ok === true));

  // ---- Debug ----
  await page.evaluate(() => document.querySelector('#for-debug').click());
  await until(() => document.querySelector('#tab-debug input[title="Measured V(+5V)"]'));
  const unclipped = await page.evaluate(() => {
    const cell = document.querySelector('#tab-debug .bringup-table td:nth-child(1)');
    const btn = cell.querySelector('.ref');
    const old = btn.textContent;
    btn.textContent = 'Debugger/SWD_TRG_VERY_LONG_NET_NAME';
    const ok = cell.scrollWidth <= cell.clientWidth && btn.scrollWidth <= btn.clientWidth;
    btn.textContent = old;
    return ok;
  });
  assert(unclipped, 'long net name in First power-on table must wrap without clipping');

  // Point 4: type one reading without Enter, ONE real mouse click holding 150 ms starts the search.
  await core((c) => c.editBench((b) => { b.readings = {}; }));
  await until(() => import('/js/core.js').then((c) => Object.keys(c.app.state.bench.readings || {}).length === 0));
  await click('#tab-debug input[title="Measured V(/AMP_OUT)"]');
  await page.keyboard.type('0.2');
  const findBtn = await page.evaluateHandle(() => [...document.querySelectorAll('#tab-debug button')].find((b) => b.textContent === 'Find the fault'));
  await findBtn.asElement().evaluate((el) => el.scrollIntoView({ block: 'center' }));
  const findBox = await findBtn.asElement().boundingBox();
  assert(findBox, 'Find the fault button must be visible');
  const [fx, fy] = [findBox.x + findBox.width / 2, findBox.y + findBox.height / 2];
  const hit = await page.evaluate((x, y, el) => el.contains(document.elementFromPoint(x, y)), fx, fy, findBtn);
  assert(hit, `Find the fault button must be clickable at (${fx}, ${fy})`);
  await page.mouse.move(fx, fy);
  await page.mouse.down();
  await new Promise((r) => setTimeout(r, 150));
  await page.mouse.up();
  await findBtn.dispose();
  await until(() => document.querySelector('#tab-debug .study-result'));

  // Point 7: list off readings under the result note.
  const offNote = await page.$eval('#tab-debug .reading-notes', (el) => el.textContent);
  assert(/AMP_OUT:.*instead of.*±/.test(offNote), `expected off reading note for AMP_OUT, got: ${offNote}`);

  // A search that fails does not leave the old result under its error.
  await page.setRequestInterception(true);
  const failFind = (request) => (['/api/debug/find', '/api/jobs/find-bad'].includes(new URL(request.url()).pathname)
    ? request.respond({ status: 200, contentType: 'application/json', body: JSON.stringify({ id: 'find-bad', kind: 'find', title: 'Fault finder', status: 'failed', done: 0, total: 1, text: 'No operating point.', parts: [], log: [] }) })
    : request.continue());
  page.on('request', failFind);
  await page.evaluate(() => [...document.querySelectorAll('#tab-debug button')].find((b) => b.textContent === 'Find the fault').click());
  await until(() => /No operating point/.test(document.querySelector('#tab-debug .error-inline')?.textContent || ''));
  assert(!(await page.$('#tab-debug .reading-notes')), 'a failed search must remove the old result');
  page.off('request', failFind);

  // A search that ran out of time says how much is left.
  const partFind = (request) => (['/api/debug/find', '/api/jobs/find-part'].includes(new URL(request.url()).pathname)
    ? request.respond({
      status: 200, contentType: 'application/json', body: JSON.stringify({
        id: 'find-part', kind: 'find', title: 'Fault finder', status: 'done', done: 1, total: 1, text: '', parts: [], log: [],
        result: { readings: [], searched: 40, total: 100, left: 60, failed: [], groups: [], next: [], coverage: { seen: 3, of: 40 }, status: 'healthy', text: '', floating: [] },
      }),
    })
    : request.continue());
  page.on('request', partFind);
  await page.evaluate(() => [...document.querySelectorAll('#tab-debug button')].find((b) => b.textContent === 'Find the fault').click());
  await until(() => /60 of 100 faults are not calculated yet/.test(document.querySelector('#tab-debug .search-left')?.textContent || ''));
  page.off('request', partFind);
  await page.setRequestInterception(false);
  await page.evaluate(() => [...document.querySelectorAll('#tab-debug button')].find((b) => b.textContent === 'Find the fault').click());
  await until(() => document.querySelector('#tab-debug .reading-notes'));
  assert(!(await page.$('#tab-debug .find-old')), 'Fresh search result must not say the bench changed');

  // Changing the bench marks the old fault search result as stale.
  await core((c) => c.editBench((b) => { b.parts = b.parts || {}; b.parts.R4 = { params: { R: 82000 } }; }));
  await core((c) => c.readState());
  await until(() => document.querySelector('#tab-debug .find-old'));
  await core((c) => c.editBench((b) => { if (b.parts) delete b.parts.R4; }));
  await core((c) => c.readState());

  // Point 5 (order 1): Clear the readings removes the finished result and error.
  await page.evaluate(() => [...document.querySelectorAll('#tab-debug button')].find((b) => b.textContent === 'Clear the readings').click());
  await until(() => document.querySelector('dialog[open]'));
  await page.evaluate(() => [...document.querySelectorAll('dialog footer button')].find((b) => b.textContent === 'Clear').click());
  await until(() => !document.querySelector('#tab-debug .study-result') && !document.querySelector('#tab-debug .error-inline'));

  // A failed bring-up op removes the old table rows under its error.
  await until(() => document.querySelector('#tab-debug .bringup-table'));
  await page.setRequestInterception(true);
  const failBringup = (request) => (new URL(request.url()).pathname === '/api/debug/bringup'
    ? request.respond({ status: 500, contentType: 'application/json', body: JSON.stringify({ error: 'Operating point failed.' }) })
    : request.continue());
  page.on('request', failBringup);
  await page.evaluate(() => { document.querySelector('#for-parts').click(); document.querySelector('#for-debug').click(); });
  await until(() => /Operating point failed/.test(document.querySelector('#tab-debug .error-inline')?.textContent || ''));
  assert(!(await page.$('#tab-debug .bringup-table')), 'A failed bring-up op must clear old table rows');
  forgive(/^500 GET \/api\/debug\/bringup$|^console: Failed to load resource: the server responded with a status of 500(?: \([^)]+\))?$/);
  page.off('request', failBringup);
  await page.setRequestInterception(false);
  await page.evaluate(() => { document.querySelector('#for-parts').click(); document.querySelector('#for-debug').click(); });
  await until(() => document.querySelector('#tab-debug .bringup-table'));

  // Point 6: 300 mV off mark fits in td.mark, and 11.77 fits in its input box.
  await set('#tab-debug input[title="Measured V(+12V)"]', '11.4');
  await until(() => document.querySelector('#tab-debug input[title="Measured V(+12V)"]').closest('tr').querySelector('td.mark .bad'));
  const markFits = await page.evaluate(() => {
    const td = document.querySelector('#tab-debug input[title="Measured V(+12V)"]').closest('tr').querySelector('td.mark');
    return td.scrollWidth <= td.clientWidth;
  });
  assert(markFits, 'td.mark must fit a 300 mV difference without clipping');
  await set('#tab-debug input[title="Measured V(+12V)"]', '11.77');
  const boxFits = await page.evaluate(() => {
    const input = document.querySelector('#tab-debug input[title="Measured V(+12V)"]');
    return input.value.includes('11.77') && input.scrollWidth <= input.clientWidth;
  });
  assert(boxFits, 'input box must show 11.77 in full');

  // Point 8: unexplained group shows "Does not explain: ...".
  await set('#tab-debug input[title="Measured V(+5V)"]', '5.0');
  await set('#tab-debug input[title="Measured V(/VIN)"]', '2.0');
  await set('#tab-debug input[title="Measured V(/AMP_OUT)"]', '0.2');
  await until(() => import('/js/core.js').then((c) => c.app.state.bench.readings['V(/VIN)'] === 2 && c.app.state.bench.readings['V(/AMP_OUT)'] === 0.2));
  await page.evaluate(() => [...document.querySelectorAll('#tab-debug button')].find((b) => b.textContent === 'Find the fault').click());
  await until(() => document.querySelector('#tab-debug .fault-missed'));
  const missedText = await page.$eval('#tab-debug .fault-missed', (el) => el.textContent);
  assert(/Does not explain:.*VIN/.test(missedText), `expected missed readings text, got: ${missedText}`);

  // Point 5 (order 2): Clear while a search is running ignores the late result.
  let releaseFind;
  const findGate = new Promise((resolve) => { releaseFind = resolve; });
  let jobPolled;
  const polledPromise = new Promise((resolve) => { jobPolled = resolve; });
  let staleDone;
  const staleDonePromise = new Promise((resolve) => { staleDone = resolve; });
  const holdFind = (request) => {
    const pathname = new URL(request.url()).pathname;
    if (pathname === '/api/debug/find') {
      request.respond({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ id: 'find-stale', kind: 'find', title: 'Fault finder', status: 'running', done: 0, total: 1, text: '', parts: [], log: [] }),
      });
    } else if (pathname === '/api/jobs/find-stale') {
      jobPolled();
      findGate.then(() => {
        request.respond({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            id: 'find-stale', kind: 'find', title: 'Fault finder', status: 'done', done: 1, total: 1, text: '', parts: [],
            result: {
              readings: [], searched: 1, total: 1, failed: [], next: [], coverage: null, status: 'found',
              text: 'Stale fault should not appear', floating: [],
              groups: [{ text: 'Stale fault', causes: [], faults: [], refs: [], pads: [], nets: [], misses: 0, missed: [], score: 0, fits: true, predicted: {} }],
            },
            log: [],
          }),
        }).then(staleDone);
      });
    } else {
      request.continue();
    }
  };
  await page.setRequestInterception(true);
  page.on('request', holdFind);
  await page.evaluate(() => [...document.querySelectorAll('#tab-debug button')].find((b) => b.textContent === 'Find the fault').click());
  await polledPromise;
  await page.evaluate(() => [...document.querySelectorAll('#tab-debug button')].find((b) => b.textContent === 'Clear the readings').click());
  await until(() => document.querySelector('dialog[open]'));
  await page.evaluate(() => [...document.querySelectorAll('dialog footer button')].find((b) => b.textContent === 'Clear').click());
  await until(() => !document.querySelector('#tab-debug .study-result'));
  releaseFind();
  await staleDonePromise;
  await new Promise((r) => setTimeout(r, 150));
  const staleShown = await page.evaluate(() => (document.querySelector('#tab-debug')?.textContent || '').includes('Stale fault'));
  assert(!staleShown, 'search started before Clear must not write its result');
  page.off('request', holdFind);
  await page.setRequestInterception(false);

  // Restore clean readings for screenshot and subsequent tabs.
  await set('#tab-debug input[title="Measured V(+5V)"]', '5.0');
  await set('#tab-debug input[title="Measured V(/AMP_OUT)"]', '0.2');
  await until(() => import('/js/core.js').then((c) => c.app.state.bench.readings['V(/AMP_OUT)'] === 0.2));
  await page.evaluate(() => [...document.querySelectorAll('#tab-debug button')].find((b) => b.textContent === 'Find the fault').click());
  await until(() => document.querySelectorAll('#tab-debug .fault-group').length >= 1);
  await page.evaluate(() => document.querySelectorAll('#toasts .toast').forEach((t) => t.remove()));
  await shot(`panels-debug-${theme}`);

  // ---- Checks ----
  await core((c) => c.editBench((b) => { b.analysis = { type: 'op' }; }));
  await until(() => import('/js/core.js').then((c) => c.app.state.bench.analysis.type === 'op'));
  await page.evaluate(() => document.querySelector('#for-checks').click());
  await until(() => document.querySelector('#tab-checks'));
  await page.evaluate(() => [...document.querySelectorAll('#tab-checks button')].find((b) => b.textContent.includes('Add a check')).click());
  await until(() => document.querySelector('dialog[open]'));
  await set('dialog input[aria-label="Check name"]', '5 V rail', false);
  await set('dialog input[aria-label="Expression"]', 'V(+5V)', false);
  await set('dialog input[title="Minimum value"]', '4.8');
  await set('dialog input[title="Maximum value"]', '5.2');
  await page.evaluate(() => [...document.querySelectorAll('dialog footer button')].find((b) => b.textContent === 'Add').click());
  await until(() => document.querySelectorAll('#tab-checks .check-row').length === 1);
  await page.evaluate(() => [...document.querySelectorAll('#tab-checks button')].find((b) => b.textContent === 'Run all').click());
  await until(() => /pass|in range/.test(document.querySelector('#tab-checks .check-row .badge')?.textContent || ''));
  await page.evaluate(() => document.querySelectorAll('#toasts .toast').forEach((t) => t.remove()));
  await shot(`panels-checks-${theme}`);

  // Change limit to 5.5 to 6 -> fail.
  await click('#tab-checks .check-row button[title^="Edit "]');
  await until(() => document.querySelector('dialog[open]'));
  await set('dialog input[title="Minimum value"]', '5.5');
  await set('dialog input[title="Maximum value"]', '6');
  await page.evaluate(() => [...document.querySelectorAll('dialog footer button')].find((b) => b.textContent === 'Save').click());
  await until(() => /5\.5/.test(document.querySelector('#tab-checks .check-row')?.textContent || ''));
  await page.evaluate(() => [...document.querySelectorAll('#tab-checks button')].find((b) => b.textContent === 'Run all').click());
  await until(() => document.querySelector('#tab-checks .check-row .badge')?.textContent === 'fail');

  // An inverted electrical range is an error, not a failed measurement.
  await core((c) => c.editBench((b) => b.checks.push({ name: 'Inverted range', expr: 'V(+5V)', min: 6, max: 5 })));
  await until(() => document.querySelector('#tab-checks button[title="Remove Inverted range"]'));
  await page.evaluate(() => [...document.querySelectorAll('#tab-checks button')].find((b) => b.textContent === 'Run all').click());
  await until(() => {
    const row = document.querySelector('#tab-checks button[title="Remove Inverted range"]')?.closest('.check-row');
    return row?.querySelector('.badge').textContent === 'error' && row.querySelector('.check-text')?.textContent === 'the minimum is above the maximum' && row.querySelector('.check-val').textContent === 'no data';
  });
  await click('#tab-checks button[title="Remove Inverted range"]');
  await until(() => document.querySelectorAll('#tab-checks .check-row').length === 1);

  // Temperature limit check: add, run all -> fail, lower margin -> pass, reload -> still present.
  await core((c) => c.editBench((b) => {
    b.heat = { ambient: 25, cell: 2, traces: false, parts: { R1: { power: 1.0, ja: 50, limit: 100 } } };
  }));
  await until(() => import('/js/core.js').then((c) => c.app.state.bench.heat?.parts?.R1?.power === 1));
  await page.evaluate(() => [...document.querySelectorAll('#tab-checks button')].find((b) => b.textContent.includes('Add a temperature limit')).click());
  await until(() => document.querySelector('dialog[open] input[title="Part"]'));
  await fill('dialog input[title="Part"]', 'R1');
  await until(() => [...document.querySelectorAll('.picker-list [role="option"]')].some((o) => o.textContent.startsWith('R1')));
  await page.evaluate(() => [...document.querySelectorAll('.picker-list [role="option"]')].find((o) => o.textContent.startsWith('R1')).dispatchEvent(new PointerEvent('pointerdown', { bubbles: true })));
  await until(() => document.querySelector('dialog input[aria-label="Check name"]').value === 'R1');
  await set('dialog input[title="Margin (K)"]', '40', false);
  await page.evaluate(() => [...document.querySelectorAll('dialog footer button')].find((b) => b.textContent === 'Add').click());
  await until(() => document.querySelectorAll('#tab-checks .check-row').length === 2);
  const heatLimit = (text) => until((wanted) => document.querySelectorAll('#tab-checks .check-row')[1]?.querySelector('.check-meta .hint')?.textContent.replaceAll('\u00a0', ' ') === wanted, text);
  await heatLimit('Part limit · margin 40 K');
  await click('#tab-checks button[title="Edit R1"]');
  await until(() => document.querySelector('dialog[open] input[title="Highest temperature (degC)"]'));
  await set('dialog input[title="Highest temperature (degC)"]', '100', false);
  await page.evaluate(() => [...document.querySelectorAll('dialog footer button')].find((b) => b.textContent === 'Save').click());
  await heatLimit('≤ 100 °C · margin 40 K');
  await page.evaluate(() => [...document.querySelectorAll('#tab-checks button')].find((b) => b.textContent === 'Run all').click());
  await until(() => document.querySelectorAll('#tab-checks .check-row')[1]?.querySelector('.badge')?.textContent === 'fail');
  await heatLimit('≤ 60 °C');

  await page.evaluate(() => document.querySelectorAll('#tab-checks .check-row')[1].querySelector('button[title="Edit R1"]').click());
  await until(() => document.querySelector('dialog[open] input[title="Margin (K)"]'));
  await set('dialog input[title="Margin (K)"]', '0', false);
  await page.evaluate(() => [...document.querySelectorAll('dialog footer button')].find((b) => b.textContent === 'Save').click());
  await until(() => import('/js/core.js').then((c) => c.app.state.bench.checks[1]?.margin === 0));
  await heatLimit('≤ 100 °C · margin 0 K');
  await page.evaluate(() => [...document.querySelectorAll('#tab-checks button')].find((b) => b.textContent === 'Run all').click());
  await until(() => document.querySelectorAll('#tab-checks .check-row')[1]?.querySelector('.badge')?.textContent === 'pass');

  await page.reload({ waitUntil: 'domcontentloaded' });
  await until(() => document.body.dataset.ready === 'true');
  await page.evaluate(() => document.querySelector('#for-checks').click());
  await until(() => document.querySelectorAll('#tab-checks .check-row').length === 2);
  const kept = await page.$$eval('#tab-checks .check-row .check-name', (els) => els.map((e) => e.textContent));
  assert(kept[1] === 'R1', `temperature check did not persist after reload: ${JSON.stringify(kept)}`);
  await page.evaluate(() => document.querySelectorAll('#tab-checks .check-row')[1].querySelector('button[title="Open R1 in Heat"]').click());
  await until(() => import('/js/core.js').then((c) => c.app.tab === 'heat'));
};

const powerBadges = async ({ page, until }) => {
  const readBadges = async (id) => {
    await until((target) => document.querySelector(`#tab-power .entry[data-id="${target}"] .entry-read`), id);
    return page.$eval(`#tab-power .entry[data-id="${id}"] .entry-read`, (el) => ({
      badges: [...el.querySelectorAll('.badge')].map((b) => b.textContent),
      text: el.textContent,
    }));
  };
  const setBench = (fn) => page.evaluate(new Function('fn', `return import('/js/core.js').then(async (c) => {
    await c.editBench((b) => { (${fn})(b); });
    await c.readOp();
  });`), fn.toString());

  await until(() => document.querySelector('#top .project').textContent === 'badges');
  await page.evaluate(() => document.querySelector('#for-power').click());

  // Positive rail delivering power (3 V into 1 kΩ = 3 mA < 10 mA limit): no badge
  await setBench((b) => {
    b.vars = [{ name: 'vrail', value: 3, unit: 'V' }, { name: 'ilim', value: 0.01, unit: 'A' }];
    b.sources = [{ id: 'PSU1', type: 'psu', plus: '/RAIL', minus: 'GND', on: true, volts: 'vrail', limit: 'ilim', rout: 0, ramp: 0 }];
    b.loads = [{ id: 'LOAD1', type: 'r', plus: '/RAIL', minus: 'GND', on: true, ohms: 1000 }];
  });
  let r = await readBadges('PSU1');
  assert(r.badges.length === 0, `positive delivering supply should have no badge: ${JSON.stringify(r)}`);

  // Positive rail loaded into expression current limit: "current limit", not "absorbs power"
  await setBench((b) => { b.loads[0].ohms = 100; });
  await until(() => document.querySelector('#tab-power .entry[data-id="PSU1"] .entry-read .badge'));
  r = await readBadges('PSU1');
  assert(r.badges.includes('current limit') && !r.badges.includes('absorbs power'), `positive limited supply badges: ${JSON.stringify(r)}`);

  // Negative rail loaded into expression current limit: "current limit", not "absorbs power" or "takes current"
  await setBench((b) => {
    b.vars[0].value = -3;
    b.loads[0].ohms = 100;
  });
  await until(() => document.querySelector('#tab-power .entry[data-id="PSU1"] .entry-read')?.textContent.includes('−'));
  r = await readBadges('PSU1');
  assert(r.badges.includes('current limit') && !r.badges.includes('absorbs power') && !r.badges.includes('takes current'), `negative limited supply badges: ${JSON.stringify(r)}`);

  // Negative rail delivering power (below limit): no badge
  await setBench((b) => { b.loads[0].ohms = 1000; });
  await until(() => !document.querySelector('#tab-power .entry[data-id="PSU1"] .entry-read .badge'));
  r = await readBadges('PSU1');
  assert(r.badges.length === 0, `negative delivering supply should have no badge: ${JSON.stringify(r)}`);

  // Back-fed positive supply: "absorbs power", not "current limit"
  await setBench((b) => {
    b.vars = [];
    b.sources = [
      { id: 'PSU1', type: 'psu', plus: '/RAIL', minus: 'GND', on: true, volts: 5, limit: 0.1, rout: 0.1, ramp: 0 },
      { id: 'PSU2', type: 'psu', plus: '/RAIL', minus: 'GND', on: true, volts: 2, limit: 0.01, rout: 10, ramp: 0 },
    ];
    b.loads = [];
  });
  await until(() => document.querySelector('#tab-power .entry[data-id="PSU2"] .entry-read .badge'));
  r = await readBadges('PSU2');
  assert(r.badges.includes('absorbs power') && !r.badges.includes('current limit'), `back-fed positive supply badges: ${JSON.stringify(r)}`);

  // Back-fed negative supply: "absorbs power", not "current limit"
  await setBench((b) => {
    b.sources = [
      { id: 'PSU1', type: 'psu', plus: '/RAIL', minus: 'GND', on: true, volts: -5, limit: 0.1, rout: 0.1, ramp: 0 },
      { id: 'PSU2', type: 'psu', plus: '/RAIL', minus: 'GND', on: true, volts: -2, limit: 0.01, rout: 10, ramp: 0 },
    ];
  });
  await until(() => document.querySelector('#tab-power .entry[data-id="PSU2"] .entry-read')?.textContent.includes('−'));
  r = await readBadges('PSU2');
  assert(r.badges.includes('absorbs power') && !r.badges.includes('current limit'), `back-fed negative supply badges: ${JSON.stringify(r)}`);
};

function makeBadgeProject() {
  const dir = mkdtempSync(join(tmpdir(), 'kispice-badges-'));
  writeFileSync(join(dir, 'badges.kicad_pro'), '{}');
  writeFileSync(join(dir, 'badges.kicad_sch'), `(kicad_sch (version 20250114) (generator "eeschema") (uuid "11111111-0000-4000-8000-000000000001") (paper "A4")
    (lib_symbols
      (symbol "R" (symbol "R_1_1"
        (pin passive line (at 0 3.81 270) (length 1.27) (name "") (number "1"))
        (pin passive line (at 0 -3.81 90) (length 1.27) (name "") (number "2"))))
      (symbol "GND" (power) (symbol "GND_0_1"
        (pin power_in line (at 0 0 270) (length 0) (name "GND") (number "1")))))
    (symbol (lib_id "R") (at 50 50 0) (unit 1) (uuid "22222222-0000-4000-8000-000000000002")
      (property "Reference" "R1") (property "Value" "100k")
      (instances (project "badges" (path "/11111111-0000-4000-8000-000000000001" (reference "R1") (unit 1)))))
    (symbol (lib_id "GND") (at 50 60 0) (unit 1) (uuid "33333333-0000-4000-8000-000000000003")
      (property "Reference" "#PWR01") (property "Value" "GND")
      (instances (project "badges" (path "/11111111-0000-4000-8000-000000000001" (reference "#PWR01") (unit 1)))))
    (wire (pts (xy 50 53.81) (xy 50 60)) (uuid "44444444-0000-4000-8000-000000000004"))
    (label "RAIL" (at 50 46.19 0) (uuid "55555555-0000-4000-8000-000000000005"))
    (sheet_instances (path "/" (page "1"))))`);
  return dir;
}

await bench('panels light', scenario('light'), { width: 1440, height: 900 });
await bench('panels dark', scenario('dark'), { theme: 'dark', width: 1440, height: 900 });
const badgeDir = makeBadgeProject();
try {
  await bench('power badges', powerBadges, { width: 1440, height: 900, project: badgeDir });
} finally {
  rmSync(badgeDir, { recursive: true, force: true });
}
