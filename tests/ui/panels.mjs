// End-to-end test for Power, Tune, Parts, Debug and Checks tabs in light and dark themes.
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { bench } from './harness.mjs';

const assert = (ok, message) => {
  if (!ok) throw new Error(message);
};

async function setInputValue(page, selector, value, submit = true) {
  const el = await page.waitForSelector(selector, { visible: true, timeout: 10000 });
  await el.click();
  await el.evaluate((n) => n.select());
  await el.press('Backspace');
  await el.type(value);
  if (submit) await el.press('Enter');
  await page.evaluate(() => document.activeElement?.blur?.());
  await new Promise((r) => setTimeout(r, 50));
}

const scenario = (theme) => async ({ page, shot, until, api, click, server, forgive }) => {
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

  await setInputValue(page, '#tab-power .entry[data-id="SIG1"] input[title="SIG1 amplitude"]', '0.05');
  await until(() => import('/js/core.js').then((c) => c.app.state.bench.sources.find((s) => s.id === 'SIG1')?.amplitude === 0.05));
  await setInputValue(page, '#tab-power .entry[data-id="SIG1"] input[title="SIG1 offset"]', '0.2');
  await setInputValue(page, '#tab-power .entry[data-id="SIG1"] input[title="SIG1 frequency"]', '100');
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
  await setInputValue(page, '#tab-tune input[title="Number of steps"]', '5');
  await page.evaluate(() => [...document.querySelectorAll('#tab-tune button')].find((b) => b.textContent === 'Run the sweep').click());
  await until(() => import('/js/core.js').then((c) => c.app.runs.some((r) => r.kind === 'sweep' || r.steps.length === 5)));
  await until(() => [...document.querySelectorAll('#tab-tune button')].find((b) => b.textContent === 'Run the sweep')?.disabled === false);

  // Find R4 for max(V(/OUT)) = 2.
  const solvePicker = await page.waitForSelector('#tab-tune input[title="Value to find"]');
  await solvePicker.click();
  await solvePicker.evaluate((n) => n.select());
  await solvePicker.type('R4');
  await until(() => [...document.querySelectorAll('.picker-list [role="option"] span')].some((o) => o.textContent === 'R4'));
  await page.evaluate(() => [...document.querySelectorAll('.picker-list [role="option"]')].find((o) => o.querySelector('span').textContent === 'R4').dispatchEvent(new PointerEvent('pointerdown', { bubbles: true })));
  await setInputValue(page, '#tab-tune input[aria-label="Measurement to reach"]', 'max(V(/OUT))');
  await setInputValue(page, '#tab-tune input[title="Target"]', '2');
  await page.evaluate(() => [...document.querySelectorAll('#tab-tune button')].find((b) => b.textContent === 'Find it').click());
  await until(() => /gives/.test(document.querySelector('#tab-tune')?.textContent || ''));

  // Monte Carlo with 10 runs.
  await setInputValue(page, '#tab-tune input[title="Number of Monte Carlo runs"]', '10');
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

  await setInputValue(page, '#tab-parts input[type="search"]', 'U2');
  await until(() => document.querySelectorAll('#tab-parts .parts-table tbody tr.link').length >= 1);
  await page.evaluate(() => [...document.querySelectorAll('#tab-parts .parts-table tbody tr.link')].find((tr) => tr.textContent.includes('U2')).click());
  await until(() => document.querySelector('#tab-parts .part-head strong')?.textContent === 'U2');
  await page.evaluate(() => document.querySelectorAll('#toasts .toast').forEach((t) => t.remove()));
  await shot(`panels-parts-detail-${theme}`);

  const hasLtspice = await core((c) => Boolean(c.app.state.ltspice));
  if (hasLtspice) {
    await page.select('#tab-parts select[aria-label="Model source"]', 'ltspice');
    await setInputValue(page, '#tab-parts input[aria-label="Search LTspice library"]', 'LT1001');
    await until(() => [...document.querySelectorAll('#tab-parts .model-item')].some((b) => b.textContent.includes('LT1001')));
    await page.evaluate(() => [...document.querySelectorAll('#tab-parts .model-item')].find((b) => b.textContent.includes('LT1001')).click());
    await until(() => document.querySelector('#tab-parts .pin-map'));
    await page.select('#tab-parts select[aria-label="Model source"]', 'auto');
    await click('#tab-parts .model-actions button');
    await until(() => !document.querySelector('#tab-parts .pin-map'));
  }

  // SPICE text on R1, then invalid SPICE text.
  await page.evaluate(() => [...document.querySelectorAll('#tab-parts button')].find((b) => b.textContent.includes('All parts')).click());
  await setInputValue(page, '#tab-parts input[type="search"]', 'R1');
  await page.evaluate(() => [...document.querySelectorAll('#tab-parts .parts-table tbody tr.link')].find((tr) => tr.querySelector('.part-ref')?.textContent === 'R1').click());
  await until(() => document.querySelector('#tab-parts .part-head strong')?.textContent === 'R1');
  await page.select('#tab-parts select[aria-label="Model source"]', 'spice');
  const spiceArea = await page.waitForSelector('#tab-parts textarea[aria-label="SPICE text"]');
  await spiceArea.click();
  await spiceArea.evaluate((n) => n.select());
  await spiceArea.press('Backspace');
  await spiceArea.type('.subckt x 1 2\nR1 1 2 2k\n.ends');
  await page.evaluate(() => [...document.querySelectorAll('#tab-parts button')].find((b) => b.textContent === 'Use this text').click());
  await until(() => /own text|SPICE text/.test(document.querySelector('#tab-parts .part-head')?.textContent || '') || /Uses own SPICE text/.test(document.querySelector('#tab-parts')?.textContent || ''));

  const spiceArea2 = await page.waitForSelector('#tab-parts textarea[aria-label="SPICE text"]');
  await spiceArea2.click();
  await spiceArea2.evaluate((n) => n.select());
  await spiceArea2.press('Backspace');
  await spiceArea2.type('NOT VALID SPICE {{{');
  await page.evaluate(() => [...document.querySelectorAll('#tab-parts button')].find((b) => b.textContent === 'Use this text').click());
  await until(() => Boolean(document.querySelector('#tab-parts .error-inline')?.textContent));
  // Restore R1 to automatic so the board simulates cleanly for Debug and Checks.
  await core((c) => c.setPart('R1', { model: null }));
  await until(() => import('/js/core.js').then((c) => c.app.op?.ok === true));
  forgive();

  // ---- Debug ----
  await page.evaluate(() => document.querySelector('#for-debug').click());
  await until(() => document.querySelector('#tab-debug input[title="Measured V(+5V)"]'));
  await setInputValue(page, '#tab-debug input[title="Measured V(+5V)"]', '5.0');
  await setInputValue(page, '#tab-debug input[title="Measured V(/AMP_OUT)"]', '0.2');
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
  await setInputValue(page, 'dialog input[aria-label="Check name"]', '5 V rail', false);
  await setInputValue(page, 'dialog input[aria-label="Expression"]', 'V(+5V)', false);
  await setInputValue(page, 'dialog input[title="Minimum value"]', '4.8');
  await setInputValue(page, 'dialog input[title="Maximum value"]', '5.2');
  await page.evaluate(() => [...document.querySelectorAll('dialog footer button')].find((b) => b.textContent === 'Add').click());
  await until(() => document.querySelectorAll('#tab-checks .check-row').length === 1);
  await page.evaluate(() => [...document.querySelectorAll('#tab-checks button')].find((b) => b.textContent === 'Run all').click());
  await until(() => /pass|in range/.test(document.querySelector('#tab-checks .check-row .badge')?.textContent || ''));
  await page.evaluate(() => document.querySelectorAll('#toasts .toast').forEach((t) => t.remove()));
  await shot(`panels-checks-${theme}`);

  // Change limit to 5.5 to 6 -> fail.
  await click('#tab-checks .check-row button[title^="Edit "]');
  await until(() => document.querySelector('dialog[open]'));
  await setInputValue(page, 'dialog input[title="Minimum value"]', '5.5');
  await setInputValue(page, 'dialog input[title="Maximum value"]', '6');
  await page.evaluate(() => [...document.querySelectorAll('dialog footer button')].find((b) => b.textContent === 'Save').click());
  await until(() => /5\.5/.test(document.querySelector('#tab-checks .check-row')?.textContent || ''));
  await page.evaluate(() => [...document.querySelectorAll('#tab-checks button')].find((b) => b.textContent === 'Run all').click());
  await until(() => document.querySelector('#tab-checks .check-row .badge')?.textContent === 'fail');
};

await bench('panels light', scenario('light'), { width: 1440, height: 900 });
await bench('panels dark', scenario('dark'), { theme: 'dark', width: 1440, height: 900 });
