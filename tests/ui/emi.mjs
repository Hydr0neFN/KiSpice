// End-to-end test for the EMI tab and PCB magnetic field map in light and dark themes.
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { bench } from './harness.mjs';

const FIXTURE = JSON.parse(readFileSync(join(dirname(fileURLToPath(import.meta.url)), 'fixtures/emi.json'), 'utf8'));

const assert = (ok, message) => {
  if (!ok) throw new Error(message);
};

const jsonResponse = (data, status = 200) => ({
  status,
  contentType: 'application/json',
  body: JSON.stringify(data),
});

const scenario = (theme) => async ({ page, shot, until, click, fill }) => {
  const posts = [];
  const refPosts = [];
  let jobSeq = 0;
  let state = { ready: false };

  await page.setRequestInterception(true);
  page.on('request', (req) => {
    const url = new URL(req.url());
    const path = url.pathname;
    if (path === '/api/emi' && req.method() === 'GET') {
      return req.respond(jsonResponse(state));
    }
    if (path === '/api/emi' && req.method() === 'POST') {
      const body = JSON.parse(req.postData() || '{}');
      posts.push(body);
      jobSeq++;
      const id = `emi-job-${jobSeq}`;
      const base = structuredClone(FIXTURE);
      const keepRef = Boolean(state.reference);
      state = {
        ...base,
        run: body.run ?? base.run,
        side: body.side ?? base.side,
        height: body.height ?? base.height,
        reference: keepRef ? state.reference : null,
        change: keepRef ? base.change : null,
      };
      return req.respond(jsonResponse({ id, kind: 'emi', status: 'running', text: 'Calculating field...', done: 0, total: 1 }));
    }
    if (path.startsWith('/api/jobs/emi-job-') && req.method() === 'GET') {
      const id = path.split('/').at(-1);
      return req.respond(jsonResponse({ id, kind: 'emi', status: 'done', text: 'Done', done: 1, total: 1, result: { ready: true } }));
    }
    if (path === '/api/emi/reference' && req.method() === 'POST') {
      const body = JSON.parse(req.postData() || '{}');
      refPosts.push(body);
      if (body.keep) {
        state = { ...state, reference: structuredClone(FIXTURE.reference), change: structuredClone(FIXTURE.change) };
      } else {
        state = { ...state, reference: null, change: null };
      }
      return req.respond(jsonResponse(state));
    }
    return req.continue();
  });

  // Hand check of the dBµA/m conversion formula: 20 log10(H / sqrt(2) / 1e-6).
  const dbCheck = await page.evaluate(async () => {
    const core = await import('/js/core.js');
    return { actual: core.hToDbua(0.22), expected: 20 * Math.log10(0.22 / Math.SQRT2 / 1e-6) };
  });
  assert(Math.abs(dbCheck.actual - dbCheck.expected) < 1e-9, `hToDbua(0.22) mismatch: ${dbCheck.actual} vs ${dbCheck.expected}`);

  // Switch to Both view so the PCB canvas and EMI button are visible.
  await page.evaluate(() => [...document.querySelectorAll('#top .seg button')].find((b) => b.textContent === 'Both')?.click());
  await until(() => document.querySelector('#board canvas.board-canvas'));

  // Open EMI tab with no transient run yet: button must be disabled and hint shown.
  await click('#for-emi');
  await until(() => document.querySelector('#tab-emi .emi-field-group'));
  const calcBtnDisabled = await page.$eval('#tab-emi .emi-field-group button.primary', (b) => b.disabled);
  assert(calcBtnDisabled, 'Expected Calculate the field button to be disabled without a transient');
  const hintText = await page.$eval('#tab-emi .emi-need-tran', (el) => el.textContent.trim());
  assert(hintText === 'Run a transient first. The map uses its currents.', `Unexpected hint: ${hintText}`);

  // Run a transient so the button enables with a finished transient of the present circuit.
  await page.select('#analysis select', 'tran');
  await until(() => document.querySelector('#analysis input.number'));
  await click('#run');
  await until(() => import('/js/core.js').then((c) => {
    const r = c.currentRun();
    return Boolean(r && r.analysis?.type === 'tran' && r.steps?.some((s) => s.ok));
  }));
  const runId = await page.evaluate(() => import('/js/core.js').then((c) => c.currentRun().id));
  await until(() => !document.querySelector('#tab-emi .emi-field-group button.primary')?.disabled);

  // Calculate with default settings and inspect POST body.
  await page.evaluate(() => [...document.querySelectorAll('#tab-emi button')].find((b) => b.textContent === 'Calculate the field')?.click());
  await until(() => import('/js/core.js').then((c) => c.app.emi?.ready === true));
  await until(() => document.querySelector('#tab-emi .emi-lines-table tbody tr'));

  assert(posts.length === 1, `Expected 1 POST /api/emi, got ${posts.length}`);
  assert(posts[0].run === runId, `Expected run=${runId}, got ${posts[0].run}`);
  assert(posts[0].height === 5, `Expected default height=5, got ${posts[0].height}`);
  assert(posts[0].side === 'front', `Expected default side=front, got ${posts[0].side}`);
  assert(posts[0].plane === 'auto', `Expected default plane=auto, got ${posts[0].plane}`);
  assert(posts[0].frequency === null, `Expected default frequency=null, got ${posts[0].frequency}`);
  assert(posts[0].lines === null, `Expected default lines=null, got ${posts[0].lines}`);

  // Verify no EMC test words in the EMI tab text.
  const tabText = await page.$eval('#tab-emi', (el) => el.textContent || '');
  for (const word of [/\bpass\b/i, /\bfail\b/i, /\bgood\b/i, /\bbad\b/i, /\bcompliant\b/i, /\blimit line\b/i]) {
    assert(!word.test(tabText), `Forbidden word ${word} found in EMI tab`);
  }

  // Lines table: 3 rows, including the refused line with its reason.
  const lineRows = await page.$$eval('#tab-emi .emi-lines-table tbody tr', (trs) => trs.map((tr) => ({
    text: tr.textContent.trim(),
    refused: tr.classList.contains('emi-refused'),
    marked: tr.classList.contains('marked'),
  })));
  assert(lineRows.length === 3, `Expected 3 line rows, got ${lineRows.length}`);
  assert(lineRows[0].marked, 'Expected largest non-refused line (500 kHz) selected first');
  assert(/104\s*dBµA\/m/.test(lineRows[0].text), `Expected 104 dBµA/m in first row, got: ${lineRows[0].text}`);
  assert(lineRows[2].refused && lineRows[2].text.includes('Time step too coarse for 30 MHz.'), `Expected refused reason, got: ${lineRows[2].text}`);

  // Map button & scale text.
  await until(() => !document.querySelector('#board .emi-toggle')?.hidden);
  const emiPressed = await page.$eval('#board .emi-toggle', (b) => b.getAttribute('aria-pressed'));
  assert(emiPressed === 'true', 'Expected EMI map button to be pressed on first result');
  await until(() => !document.querySelector('#board .emi-scale')?.hidden);
  const scaleText = await page.$eval('#board .emi-scale', (el) => el.textContent.trim());
  const voltages = () => page.evaluate(async () => ({
    chips: (await import('/js/board.js')).labels().chips.length,
    scale: !document.querySelector('#board .volt-scale').hidden,
  }));
  const underMap = await voltages();
  assert(underMap.chips === 0 && !underMap.scale, `Expected no voltages on the field map, got ${JSON.stringify(underMap)}`);
  assert(/500\s*kHz/.test(scaleText) && /5\s*mm/.test(scaleText) && /dBµA\/m/.test(scaleText), `Unexpected EMI scale text: ${scaleText}`);

  // Clicking a loop row draws its path on the PCB canvas and does not select a net/part.
  const canvasPixels = () => page.$eval('#board canvas.board-canvas', (c) => c.toDataURL());
  const beforeLoop = await canvasPixels();
  await page.evaluate(() => document.querySelector('#tab-emi .emi-loops-table tbody tr')?.click());
  await until(() => import('/js/core.js').then((c) => c.app.emiLoop === 0));
  await new Promise((r) => setTimeout(r, 150));
  const afterLoop = await canvasPixels();
  assert(beforeLoop !== afterLoop, 'Expected clicking a loop row to draw on the PCB canvas');
  const selAfterLoop = await page.evaluate(() => import('/js/core.js').then((c) => c.app.sel));
  assert(selAfterLoop === null, `Expected loop click not to change app.sel, got ${JSON.stringify(selAfterLoop)}`);

  // Open terminal pad picker writes bench.heat.pads.
  await page.evaluate(() => {
    const sel = document.querySelector('#tab-emi .emi-pads select[data-end="PSU1-"]');
    sel.value = 'J1.2';
    sel.dispatchEvent(new Event('change', { bubbles: true }));
  });
  await until(() => import('/js/core.js').then((c) => c.app.state.bench.heat?.pads?.['PSU1-'] === 'J1.2'));

  // Keep as reference -> shows Remove the reference & Now/Change toggle; switch to Change map.
  await page.evaluate(() => [...document.querySelectorAll('#tab-emi button')].find((b) => b.textContent === 'Keep as reference')?.click());
  await until(() => document.querySelector('#tab-emi [aria-label="Field map view"]'));
  assert(refPosts.length === 1 && refPosts[0].keep === true, `Expected keep:true reference post, got ${JSON.stringify(refPosts)}`);
  const beforeChange = await canvasPixels();
  await page.evaluate(() => [...document.querySelectorAll('#tab-emi [aria-label="Field map view"] button')].find((b) => b.textContent === 'Change')?.click());
  await until(() => import('/js/core.js').then((c) => c.app.emiView === 'change'));
  await new Promise((r) => setTimeout(r, 150));
  const changeScale = await page.$eval('#board .emi-scale', (el) => el.textContent.trim());
  assert(/−20\s*dB/.test(changeScale) && /\+20\s*dB/.test(changeScale), `Expected change scale −20 dB to +20 dB, got: ${changeScale}`);
  const afterChange = await canvasPixels();
  assert(beforeChange !== afterChange, 'Expected switching to Change map to change PCB canvas pixels');

  await shot(`emi-${theme}`);

  // Remove the reference.
  await page.evaluate(() => [...document.querySelectorAll('#tab-emi button')].find((b) => b.textContent === 'Remove the reference')?.click());
  await until(() => !document.querySelector('#tab-emi [aria-label="Field map view"]'));
  assert(refPosts.length === 2 && refPosts[1].keep === false, `Expected keep:false reference post, got ${JSON.stringify(refPosts)}`);

  // Calculate with own values and verify POST body.
  const set = async (selector, text) => {
    await fill(selector, text);
    await page.keyboard.press('Enter');
    await page.evaluate(() => document.activeElement?.blur?.());
    await new Promise((r) => setTimeout(r, 50));
  };
  await set('#tab-emi input[title="Height (mm)"]', '10');
  await page.evaluate(() => [...document.querySelectorAll('#tab-emi [aria-label="Side"] button')].find((b) => b.textContent === 'Back')?.click());
  await page.evaluate(() => {
    const sel = document.querySelector('#tab-emi select[aria-label="Reference plane"]');
    sel.value = 'B.Cu';
    sel.dispatchEvent(new Event('change', { bubbles: true }));
  });
  await set('#tab-emi input[title="Switching frequency"]', '500k');
  await set('#tab-emi input[aria-label="Frequencies"]', '500k, 5M, 30M');
  await page.evaluate(() => [...document.querySelectorAll('#tab-emi button')].find((b) => b.textContent === 'Calculate the field')?.click());
  await until(() => import('/js/core.js').then((c) => c.app.emi?.height === 10 && c.app.emi?.side === 'back'));
  assert(posts.length === 2, `Expected 2 POST /api/emi, got ${posts.length}`);
  assert(posts[1].height === 10, `Expected height=10, got ${posts[1].height}`);
  assert(posts[1].side === 'back', `Expected side=back, got ${posts[1].side}`);
  assert(posts[1].plane === 'B.Cu', `Expected plane=B.Cu, got ${posts[1].plane}`);
  assert(posts[1].frequency === 500000, `Expected frequency=500000, got ${posts[1].frequency}`);
  assert(JSON.stringify(posts[1].lines) === JSON.stringify([500000, 5000000, 30000000]), `Unexpected lines: ${JSON.stringify(posts[1].lines)}`);

  // Toggle EMI map off and back on, verifying pixels change.
  const mapOnPixels = await canvasPixels();
  await click('#board .emi-toggle');
  await until(() => document.querySelector('#board .emi-scale')?.hidden);
  await new Promise((r) => setTimeout(r, 150));
  const mapOffPixels = await canvasPixels();
  assert(mapOnPixels !== mapOffPixels, 'Expected toggling EMI map off to change PCB canvas pixels');
  const withoutMap = await voltages();
  assert(withoutMap.chips > 0 && withoutMap.scale, `Expected the voltages back without the map, got ${JSON.stringify(withoutMap)}`);

  // No horizontal overflow at 360 px side width.
  await page.evaluate(() => document.documentElement.style.setProperty('--side', '360px'));
  await new Promise((r) => setTimeout(r, 150));
  const overflow = await page.evaluate(() => {
    const tabs = document.getElementById('tabs');
    const panel = document.getElementById('tab-emi');
    return {
      tabs: tabs.scrollWidth - tabs.clientWidth,
      panel: panel.scrollWidth - panel.clientWidth,
    };
  });
  assert(overflow.tabs <= 1, `Expected tabs to fit at 360 px, overflow: ${overflow.tabs}px`);
  assert(overflow.panel <= 1, `Expected EMI panel to have no horizontal overflow at 360 px, overflow: ${overflow.panel}px`);
};

await bench('emi light', scenario('light'), { width: 1440, height: 900 });
await bench('emi dark', scenario('dark'), { theme: 'dark', width: 1440, height: 900 });
