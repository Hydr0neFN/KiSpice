// UI checks for user walk fixes in Parts tab: F9, F10, M1, M7, M8, M9.
import { writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { bench } from './harness.mjs';

const assert = (ok, message) => {
  if (!ok) throw new Error(message);
};

function beadFile() {
  const rows = ['# MHZ S RI R 50'];
  for (let i = 0; i <= 24; i++) {
    const f = 1e6 * 10 ** (i / 8);
    const x = 2 * Math.PI * f * 1.5e-6;
    const under = 600 ** 2 + x ** 2;
    const [re, im] = [0.15 + 600 * x ** 2 / under, 600 ** 2 * x / under];
    const size = (re + 100) ** 2 + im ** 2;
    const same = [(re * (re + 100) + im ** 2) / size, 100 * im / size];
    const through = [100 * (re + 100) / size, -100 * im / size];
    rows.push([f / 1e6, ...same, ...through, ...through, ...same].map((v) => v.toPrecision(6)).join(' '));
  }
  return rows.join('\n');
}

const badIncludeLib = [
  '.include missing_helper_cells.lib',
  '.subckt BADREG 1 2 3',
  'X1 1 2 3 HELPER_REG',
  '.ends BADREG',
].join('\n');

async function checkModelFileUploads({ page, until, server }) {
  const root = '#tab-parts';
  const mode = `${root} select[aria-label="Model source"]`;
  const input = `${root} input[type="file"]`;
  const list = `${root} .model-list`;
  const shown = (level, text) => page.$$eval(`#toasts .toast.${level} p`, (rows, text) => rows.some((p) => p.textContent === text), text);
  const upload = async (name, text, message, level) => {
    const path = join(server.folder, name);
    writeFileSync(path, text);
    await (await page.waitForSelector(input)).uploadFile(path);
    const added = `Added ${name}.`;
    await until((message, added) => [...document.querySelectorAll('#toasts .toast p')].some((p) => p.textContent === message || p.textContent === added), message, added);
    assert(await shown(level, message), `Expected ${level} toast: ${message}`);
    if (level === 'warning') assert(!await shown('ok', added), `Unexpected success toast for ${name}`);
  };
  const bad = [
    ['vendor.lib', '* Synthetic encrypted model\n', 'This model file is encrypted and KiSpice cannot use it.'],
    ['page.lib', '<!doctype html><p>No download available.</p>\n', 'This file holds no SPICE model (.model or .subckt).'],
  ];

  await page.select(mode, 'file');
  for (const [name, text, reason] of bad) await upload(name, text, `${name}: ${reason}`, 'warning');
  await upload('good.lib', '.model test_diode D(Is=1e-14)\n', 'Added good.lib.', 'ok');
  await until((sel) => [...document.querySelectorAll(sel)].some((e) => e.textContent === 'good.lib'), `${list} .model-item small`);

  await page.select(mode, 'auto');
  await page.select(mode, 'file');
  const reasons = await page.$$eval(`${list} .hint`, (rows) => rows.map((r) => r.textContent));
  const choices = await page.$$eval(`${list} .model-item small`, (rows) => rows.map((r) => r.textContent));
  for (const [name, , reason] of bad) {
    assert(reasons.includes(`${name} ${reason}`), `Expected a persistent error for ${name}: ${reasons.join(' ')}`);
    assert(!choices.includes(name), `${name} should not offer a model`);
  }
  assert(choices.includes('good.lib'), 'good.lib should offer a model');
  await page.evaluate((sel) => [...document.querySelectorAll(sel)].find((b) => b.querySelector('small')?.textContent === 'good.lib').click(), `${list} .model-item`);
  await until(() => import('/js/core.js').then((c) => {
    const model = c.app.state.parts.find((p) => p.ref === 'D2')?.entry?.model;
    return model?.path === 'kispice-models/good.lib' && model.name === 'test_diode';
  }));
}

await bench('parts', async ({ page, until, api, click, server }) => {
  const openParts = async () => {
    await page.evaluate(() => document.querySelector('#for-parts').click());
    await until(() => document.querySelector('#tab-parts .parts-table'));
  };
  const openPart = async (ref) => {
    if (await page.$('#tab-parts .part-back')) await click('#tab-parts .part-back');
    await until((r) => document.querySelector(`#tab-parts tr[data-ref="${r}"]`), ref);
    await page.evaluate((r) => document.querySelector(`#tab-parts tr[data-ref="${r}"]`).click(), ref);
    await until((r) => document.querySelector('#tab-parts .part-head strong')?.textContent === r, ref);
  };
  const setFilter = async (mode) => {
    if (await page.$('#tab-parts .part-back')) await click('#tab-parts .part-back');
    await until(() => document.querySelector('#tab-parts .parts-table'));
    await page.select('#tab-parts select', mode);
    await new Promise((r) => setTimeout(r, 80));
  };

  await openParts();

  // M1: "No model" filter includes origin === 'open' parts (connectors / test points / holes).
  await setFilter('nomodel');
  const noModelRefs = await page.$$eval('#tab-parts tr[data-ref]', (rows) => rows.map((r) => r.dataset.ref));
  assert(noModelRefs.length > 0 && noModelRefs.includes('J1'), `M1: No model filter missed open parts: ${JSON.stringify(noModelRefs)}`);
  await setFilter('all');

  // F9: switching Model source scrolls newly revealed controls into view when out of view.
  await openPart('U2');
  const modeSel = '#tab-parts select[aria-label="Model source"]';
  await page.evaluate(() => {
    const root = document.querySelector('#tab-parts');
    const sel = root.querySelector('select[aria-label="Model source"]');
    const selBox = sel.getBoundingClientRect();
    const rootBox = root.getBoundingClientRect();
    root.scrollTop += selBox.bottom - rootBox.bottom + 4;
  });
  await page.select(modeSel, 'spice');
  await until(() => document.querySelector('#tab-parts textarea[aria-label="SPICE text"]'));
  const revealed = await page.evaluate(() => {
    const root = document.querySelector('#tab-parts').getBoundingClientRect();
    const sec = document.querySelector('#tab-parts .model-section').getBoundingClientRect();
    return sec.bottom <= root.bottom + 2 && sec.top >= root.top - 2;
  });
  assert(revealed, 'F9: newly revealed Model source controls are still out of view');

  // F10: "From the LTspice library" gives a next step when LTspice is missing or model is absent.
  const hasLtspice = await page.evaluate(() => import('/js/core.js').then((c) => Boolean(c.app.state.ltspice)));
  await page.select(modeSel, 'ltspice');
  if (hasLtspice) {
    await until(() => document.querySelector('#tab-parts input[aria-label="Search LTspice library"]'));
    await page.evaluate(() => {
      const box = document.querySelector('#tab-parts input[aria-label="Search LTspice library"]');
      box.value = 'ZZZ_NO_SUCH_MODEL_999';
      box.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await until(() => /No model has this name\./.test(document.querySelector('#tab-parts .model-list')?.textContent || ''));
    const text = await page.$eval('#tab-parts .model-list', (e) => e.textContent);
    assert(/shorter name/.test(text) && /From a file/.test(text), `F10 (absent): ${text}`);
  } else {
    await until(() => /KISPICE_LTSPICE/.test(document.querySelector('#tab-parts .model-section')?.textContent || ''));
    const text = await page.$eval('#tab-parts .model-section', (e) => e.textContent);
    assert(/From a file/.test(text) && /SPICE text/.test(text), `F10 (missing): ${text}`);
  }

  // M7: Touchstone RDC guess is amber warning and in "With a problem", cleared once RDC is set.
  await api('POST', '/api/upload', { name: 'bead.s2p', data: Buffer.from(beadFile()).toString('base64') });
  await api('POST', '/api/part', { ref: 'R7', changes: { model: { type: 'file', path: 'kispice-models/bead.s2p', name: 'series' } } });
  await openPart('R7');
  await until(() => Boolean(document.querySelector('#tab-parts .part-notes .note.warning')));
  const warnText = await page.$eval('#tab-parts .part-notes .note.warning', (e) => e.textContent);
  assert(/DC resistance \(RDC\) is a guess/.test(warnText), `M7 warning text: ${warnText}`);

  // M8: "Make a KiCad symbol" toast lists created files and sharing hint, without guess note.
  await page.evaluate(() => document.querySelectorAll('#toasts .toast').forEach((t) => t.remove()));
  await page.evaluate(() => [...document.querySelectorAll('#tab-parts button')].find((b) => b.textContent === 'Make a KiCad symbol').click());
  await until(() => /Symbol KiSpice:bead created\./.test(document.querySelector('#toasts')?.textContent || ''));
  const toastText = await page.$eval('#toasts', (e) => e.textContent);
  assert(/Files:/.test(toastText) && /Send them together with the project\./.test(toastText) && !/is a guess/.test(toastText), `M8 toast: ${toastText}`);

  await setFilter('problem');
  const problemRefs = await page.$$eval('#tab-parts tr[data-ref]', (rows) => rows.map((r) => r.dataset.ref));
  assert(problemRefs.includes('R7'), `M7: R7 missing from With a problem: ${JSON.stringify(problemRefs)}`);
  await api('POST', '/api/set', { changes: { 'R7.RDC': '0.5' } });
  await setFilter('all');
  await openPart('R7');
  await until(() => !document.querySelector('#tab-parts .part-notes .note.warning'));
  await setFilter('problem');
  const problemAfter = await page.$$eval('#tab-parts tr[data-ref]', (rows) => rows.map((r) => r.dataset.ref));
  assert(!problemAfter.includes('R7'), `M7: R7 still in With a problem after RDC set: ${JSON.stringify(problemAfter)}`);

  // M9: Missing .include names kispice-models/ and Add a file, and hides the trust checkbox.
  await api('POST', '/api/upload', { name: 'bad-include.lib', data: Buffer.from(badIncludeLib).toString('base64') });
  await api('POST', '/api/part', { ref: 'U1', changes: { model: { type: 'file', path: 'kispice-models/bad-include.lib', name: 'BADREG' } } });
  await openPart('U1');
  await until(() => /kispice-models\//.test(document.querySelector('#tab-parts .note.warning')?.textContent || ''));
  const m9Text = await page.$eval('#tab-parts .note.warning', (e) => e.textContent);
  assert(/kispice-models\//.test(m9Text) && /Add a file/.test(m9Text), `M9 error text: ${m9Text}`);
  const trustShown = await page.evaluate(() => /I compared this model/.test(document.querySelector('#tab-parts')?.textContent || ''));
  assert(!trustShown, 'M9: trust checkbox should be hidden when the model is broken');

  // R4/UI: "Use automatic model" button state & hint, and "No model. The pins are open." sentence.
  await setFilter('all');
  await openPart('R1');
  await page.select(modeSel, 'auto');
  await until(() => /already uses the automatic model/.test(document.querySelector('#tab-parts .model-section')?.textContent || ''));
  const autoDisabled = await page.$eval('#tab-parts .model-actions button', (b) => b.disabled);
  assert(autoDisabled, 'Use automatic model should be disabled when part has no own model');
  await page.select(modeSel, 'short');
  await page.evaluate(() => [...document.querySelectorAll('#tab-parts .model-actions button')].find((b) => b.textContent === 'Set short').click());
  await until(() => /Replaced by a short\./.test(document.querySelector('#tab-parts .model-section')?.textContent || ''));
  await page.select(modeSel, 'auto');
  await until(() => document.querySelector('#tab-parts .model-actions button')?.disabled === false);
  await page.$eval('#tab-parts .model-actions button', (b) => b.click());
  await until(() => document.querySelector('#tab-parts .model-actions button')?.disabled === true);

  await api('POST', '/api/part', { ref: 'R1', changes: { value: 'notanumber' } });
  await page.evaluate(() => import('/js/core.js').then((c) => c.readState()));
  await until(() => /No model\. The pins are open\./.test(document.querySelector('#tab-parts .model-section')?.textContent || ''));
  const issueHint = await page.$eval('#tab-parts .model-section', (e) => e.textContent);
  assert(/KiSpice has no automatic model for this part\. Choose From a file or SPICE text\./.test(issueHint), `issue hint: ${issueHint}`);
  await api('POST', '/api/part', { ref: 'R1', changes: { value: null } });
  await page.evaluate(() => import('/js/core.js').then((c) => c.readState()));
  await until(() => import('/js/core.js').then((c) => c.app.state.parts.find((p) => p.ref === 'R1')?.origin === 'ideal'));

  // The pin table of an op amp with five pins shows all its columns in the panel.
  await api('POST', '/api/part', { ref: 'U2', changes: { model: { type: 'spice', text: '.subckt op 1 2 3 4 5\nE1 5 0 value={limit(1e4*v(1,2),v(4),v(3))}\n.ends' } } });
  await page.evaluate(() => import('/js/core.js').then((c) => c.readState()));
  await openPart('U2');
  await until(() => document.querySelectorAll('#tab-parts .pin-map tr:last-child select').length === 5);
  const cut = await page.$eval('#tab-parts .pin-map', (e) => e.scrollWidth - e.clientWidth);
  assert(cut <= 1, `the pin table is cut by ${cut} px`);
  await api('POST', '/api/part', { ref: 'U2', changes: { model: null } });
  await page.evaluate(() => import('/js/core.js').then((c) => c.readState()));

  // A click on a row selects the part, also for the drawings and for "Show in KiCad". The list marks it on the way back.
  await openPart('R4');
  await until(() => import('/js/core.js').then((c) => c.app.sel?.kind === 'part' && c.app.sel.ref === 'R4'));
  await click('#tab-parts .part-back');
  await until(() => document.querySelector('#tab-parts tr[data-ref="R4"].marked') && document.querySelectorAll('#tab-parts tr.marked').length === 1);

  await openPart('D2');
  await checkModelFileUploads({ page, until, server });

  // Heat tab before first calculation lists all fitted parts (including ideal passives).
  await page.evaluate(() => document.querySelector('#for-heat').click());
  await until(() => document.querySelector('#tab-heat .heat-table'));
  const fittedCount = await page.evaluate(() => import('/js/core.js').then((c) => c.app.state.parts.filter((p) => !p.open).length));
  // Find and click in one step: the table can be drawn again between two calls.
  await page.evaluate(() => document.querySelector('#tab-heat .heat-show-all')?.click());
  await until((n) => document.querySelectorAll('#tab-heat .heat-table tbody tr.link').length === n, fittedCount);

  console.log('pass');
});
