// Makes the pictures of the README: node docs/images/make.mjs. It needs the same programs as the page tests.
// button.png is a crop of a picture of KiCad 10 and is not made here.
import { copyFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { bench, ROOT } from '../../tests/ui/harness.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const size = { width: 1360, height: 850, keepBench: true };

/** Run fn(core, ...args) in the page. core is the module js/core.js. */
const inPage = (page, fn, ...args) => page.evaluate(new Function('args', `return import('/js/core.js').then((core) => (${fn})(core, ...args))`), args);
const oneRun = (steps) => import('/js/core.js').then((c) => !c.app.job && c.app.runs.some((r) => r.steps.length >= steps));

/** Take the pointer away, so that nothing is under it, and make the picture. */
async function save({ page, shot }, name) {
  await page.mouse.move(2, 2);
  await shot(join(HERE, name));
}

await bench('picture 1: click a net', async (t) => {
  await t.click('#run');
  await t.until(oneRun, 1);
  await inPage(t.page, (c) => c.select({ kind: 'net', net: '/OUT' }, 'click'));
  await save(t, 'probe');
}, size);

await bench('picture 2: change a value', async (t) => {
  await inPage(t.page, async (c) => {
    c.openTab('tune');
    await c.editBench((b) => {
      b.analysis = { type: 'ac', start: 10, stop: '10k', source: 'SIG1' };
      b.probes = ['V(/OUT)'];
    });
    const { starred, toggleStar } = await import('/js/tune.js');
    for (const ref of ['R7', 'RV1', 'C6']) toggleStar(c.partOf(ref).params[0].path);
    c.runJob('/api/sweep', { path: 'C6', low: '4.7n', high: '220n', count: 7, log: true });
  });
  await t.until(oneRun, 7);
  await inPage(t.page, (c) => c.select({ kind: 'part', ref: 'C6' }, 'click'));
  await save(t, 'tune');
}, size);

await bench('picture 3: find a fault on the board', async (t) => {
  await inPage(t.page, async (c) => {
    c.setView('pcb');
    c.openTab('debug');
    await c.editBench((b) => { b.readings = { 'V(+5V)': 5, 'V(/AMP_OUT)': 0.2, 'V(/OUT)': 0.2 }; });
  });
  await t.page.evaluate(() => [...document.querySelectorAll('#tab-debug button')].find((b) => b.textContent.trim() === 'Find the fault').click());
  await t.until(() => /R3 is open/.test(document.querySelector('#tab-debug .fault-group')?.textContent));
  await inPage(t.page, (c) => {
    c.select({ kind: 'part', ref: 'R3' }, 'click');
    const tab = document.querySelector('#tab-debug');
    tab.scrollTop = tab.scrollHeight;
  });
  await save(t, 'debug');
}, size);

await bench('picture 4: the temperature', async (t) => {
  await inPage(t.page, async (c) => {
    c.setView('pcb');
    c.openTab('heat');
    await c.editBench((b) => { b.heat = { parts: { U1: { power: 1 } } }; });
  });
  await t.page.evaluate(() => [...document.querySelectorAll('#tab-heat button')].find((b) => b.textContent === 'Work out temperatures').click());
  await t.until(() => import('/js/core.js').then((c) => c.app.heat.ready && !c.app.heat.stale));
  await inPage(t.page, (c) => c.setHeatMap(true));
  await save(t, 'heat');
}, size);

const BUCK = join(ROOT, 'examples/buck-converter');
await bench('picture 5: the magnetic field of two layouts', async (t) => {
  const board = join(t.server.folder, 'buck-converter.kicad_pcb');
  const press = (text) => t.page.evaluate((s) => [...document.querySelectorAll('#tab-emi button')].find((b) => b.textContent === s).click(), text);
  const slow = (fn) => t.page.waitForFunction(fn, { timeout: 300000, polling: 200 });
  const calculate = async () => {
    await press('Calculate the field');
    await slow(() => import('/js/core.js').then((c) => !c.app.job && c.app.emi.ready && !c.app.emi.stale));
  };
  copyFileSync(join(BUCK, 'buck-converter-wide.kicad_pcb'), board);
  await t.page.reload();
  await t.until(() => document.body.dataset.ready === 'true');
  await inPage(t.page, (c) => { c.setView('pcb'); c.openTab('emi'); });
  await t.click('#run');
  await slow(() => import('/js/core.js').then((c) => !c.app.job && c.app.runs.some((r) => r.steps.some((s) => s.ok))));
  await calculate();
  await press('Keep as reference');
  await t.until(() => /Reference:/.test(document.querySelector('#tab-emi .emi-compare-group')?.textContent));
  copyFileSync(join(BUCK, 'buck-converter.kicad_pcb'), board);
  await slow(() => import('/js/core.js').then((c) => c.app.emi.stale));
  await calculate();
  await save(t, 'emi');
}, { ...size, project: BUCK });
