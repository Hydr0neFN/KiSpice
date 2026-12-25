// End-to-end test for Power, Tune, Parts, Debug and Checks tabs in light and dark themes.
import { readFileSync, writeFileSync } from 'node:fs';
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

const scenario = (theme) => async ({ page, shot, until, api, click, fill, server }) => {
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
  assert(/12\s*V, unknown current/.test(psuText), `PSU1 with a floating input: ${psuText}`);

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

  // Sweep with 5 steps.
  await set('#tab-tune input[title="Number of steps"]', '5');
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
  await page.evaluate(() => [...document.querySelectorAll('#tab-tune button')].find((b) => /^Write \d+ value/.test(b.textContent)).click());
  await until(() => document.querySelector('dialog[open]'));
  await page.evaluate(() => [...document.querySelectorAll('dialog footer button')].find((b) => b.textContent === 'Write').click());
  await until(() => /Backup:/.test(document.querySelector('#toasts')?.textContent || ''));
  const schAfter = readFileSync(schPath, 'utf8');
  assert(schBefore !== schAfter, 'Expected writeback to update the schematic file');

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
    await page.evaluate(() => [...document.querySelectorAll('#tab-parts button')].find((b) => b.textContent === 'Use this text').click());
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
  const useModel = (text) => page.evaluate((t) => [...document.querySelectorAll('#tab-parts .model-item')].find((b) => b.textContent.includes(t)).click(), text);
  await openPart('R7');
  for (const [name, text] of [['bead.s2p', beadFile()], ['broken.s2p', '# GHz S RI R 50\n1 0 0 what']]) {
    const path = join(server.folder, name);
    writeFileSync(path, text);
    await (await page.$('#tab-parts input[type="file"]')).uploadFile(path);
    await until((n) => [...document.querySelectorAll('#tab-parts .model-list > *')].some((e) => e.textContent.includes(n)), name);
  }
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

  // Restore R1 to automatic so the board simulates cleanly for Debug and Checks.
  await core((c) => c.setPart('R1', { model: null }));
  await until(() => import('/js/core.js').then((c) => c.app.op?.ok === true));

  // ---- Debug ----
  await page.evaluate(() => document.querySelector('#for-debug').click());
  await until(() => document.querySelector('#tab-debug input[title="Measured V(+5V)"]'));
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
};

await bench('panels light', scenario('light'), { width: 1440, height: 900 });
await bench('panels dark', scenario('dark'), { theme: 'dark', width: 1440, height: 900 });
