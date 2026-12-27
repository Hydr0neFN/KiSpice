// End-to-end test for the EMI tab and PCB magnetic field map in light and dark themes.
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { bench } from './harness.mjs';

const FIXTURE = JSON.parse(readFileSync(join(dirname(fileURLToPath(import.meta.url)), 'fixtures/emi.json'), 'utf8'));

const assert = (ok, message) => {
  if (!ok) throw new Error(message);
};

const waitNode = async (fn, message = 'Timed out waiting for condition', timeout = 20000) => {
  const end = Date.now() + timeout;
  while (Date.now() < end) {
    if (await fn()) return;
    await new Promise((r) => setTimeout(r, 50));
  }
  throw new Error(message);
};

const jsonResponse = (data, status = 200) => ({
  status,
  contentType: 'application/json',
  body: JSON.stringify(data),
});

const scenario = (theme) => async ({ page, shot, until, click, fill }) => {
  const posts = [];
  const refPosts = [];
  let getCount = 0;
  let jobSeq = 0;
  let state = { ready: false };

  await page.setRequestInterception(true);
  page.on('request', (req) => {
    const url = new URL(req.url());
    const path = url.pathname;
    if (path === '/api/emi' && req.method() === 'GET') {
      getCount++;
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
        height: Number((body.height ?? base.height).toPrecision(4)), // the server gives 4 digits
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

  // Hand check of the dBµA/m conversion formula, fmtField, and fmtDbChange.
  const dbCheck = await page.evaluate(async () => {
    const core = await import('/js/core.js');
    return {
      actual: core.hToDbua(0.22),
      expected: 20 * Math.log10(0.22 / Math.SQRT2 / 1e-6),
      field: core.fmtField(5.2),
      zeroPos: core.fmtDbChange(0.04),
      zeroNeg: core.fmtDbChange(-0.04),
      zeroExact: core.fmtDbChange(0),
      neg: core.fmtDbChange(-0.2),
      pos: core.fmtDbChange(0.2),
      lengths: ['5', '5 mm', '12,5mm', '5 cm', '5V'].map((t) => core.parseNumber(t, 'mm')),
    };
  });
  assert(Math.abs(dbCheck.actual - dbCheck.expected) < 1e-9, `hToDbua(0.22) mismatch: ${dbCheck.actual} vs ${dbCheck.expected}`);
  assert(/\d+\s*dBµA\/m RMS \(5\.2\s*A\/m peak\)/.test(dbCheck.field), `Unexpected fmtField(5.2): ${dbCheck.field}`);
  assert(JSON.stringify(dbCheck.lengths) === '[5,5,12.5,null,null]', `Unexpected lengths: ${JSON.stringify(dbCheck.lengths)}`);
  assert(dbCheck.zeroPos === '0.0\u00a0dB' && dbCheck.zeroNeg === '0.0\u00a0dB' && dbCheck.zeroExact === '0.0\u00a0dB', `Expected unsigned 0.0 dB, got ${JSON.stringify(dbCheck)}`);
  assert(dbCheck.neg === '−0.2\u00a0dB' && dbCheck.pos === '+0.2\u00a0dB', `Unexpected signed fmtDbChange: ${JSON.stringify(dbCheck)}`);

  // Start in Schematic view to verify first calculation switches to PCB view.
  await page.evaluate(() => [...document.querySelectorAll('#top .seg button')].find((b) => b.textContent === 'Schematic')?.click());
  await until(() => import('/js/core.js').then((c) => c.app.view === 'schematic'));

  // Open EMI tab with no transient run yet: button must be disabled and hint shown.
  await click('#for-emi');
  await until(() => document.querySelector('#tab-emi .emi-field-group'));
  const calcBtnDisabled = await page.$eval('#tab-emi .emi-field-group button.primary', (b) => b.disabled);
  assert(calcBtnDisabled, 'Expected Calculate the field button to be disabled without a transient');
  const hintText = await page.$eval('#tab-emi .emi-need-tran', (el) => el.textContent.trim());
  assert(hintText === 'Run a transient first, long enough for the circuit to settle. The map uses its currents.', `Unexpected hint: ${hintText}`);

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
  await until(() => import('/js/core.js').then((c) => c.app.view === 'pcb'));
  await until(() => document.querySelector('#tab-emi .emi-lines-table tbody tr'));
  await page.evaluate(() => [...document.querySelectorAll('#top .seg button')].find((b) => b.textContent === 'Both')?.click());
  await until(() => document.querySelector('#board canvas.board-canvas'));

  // No settings changed badge with matching defaults.
  const hasChangedBadge = () => page.evaluate(() => [...document.querySelectorAll('#tab-emi .emi-summary .badge.warn')].find((el) => el.textContent.trim() === 'settings changed')?.getAttribute('title') ?? null);
  assert((await hasChangedBadge()) === null, 'Did not expect settings changed badge right after calculation');
  await fill('#tab-emi input[title="Height (mm)"]', '10');
  await page.keyboard.press('Tab');
  await waitNode(async () => (await hasChangedBadge()) === 'Click Calculate the field for a map with the new settings.', 'Expected settings changed badge for height');
  await fill('#tab-emi input[title="Height (mm)"]', '5');
  await page.keyboard.press('Tab');
  await waitNode(async () => (await hasChangedBadge()) === null, 'Expected badge cleared after restoring height');
  await page.evaluate(() => [...document.querySelectorAll('#tab-emi [aria-label="Side"] button')].find((b) => b.textContent === 'Back')?.click());
  await waitNode(async () => (await hasChangedBadge()) !== null, 'Expected settings changed badge for side');
  await page.evaluate(() => [...document.querySelectorAll('#tab-emi [aria-label="Side"] button')].find((b) => b.textContent === 'Front')?.click());
  await waitNode(async () => (await hasChangedBadge()) === null, 'Expected badge cleared after restoring side');
  await page.evaluate(() => {
    const sel = document.querySelector('#tab-emi select[aria-label="Reference plane"]');
    sel.value = 'B.Cu';
    sel.dispatchEvent(new Event('change', { bubbles: true }));
  });
  await waitNode(async () => (await hasChangedBadge()) !== null, 'Expected settings changed badge for plane');
  await page.evaluate(() => {
    const sel = document.querySelector('#tab-emi select[aria-label="Reference plane"]');
    sel.value = 'auto';
    sel.dispatchEvent(new Event('change', { bubbles: true }));
  });
  await waitNode(async () => (await hasChangedBadge()) === null, 'Expected badge cleared after restoring plane');
  await fill('#tab-emi input[title="Switching frequency"]', '500k');
  await page.keyboard.press('Tab');
  await waitNode(async () => (await hasChangedBadge()) !== null, 'Expected settings changed badge for switching frequency');
  await fill('#tab-emi input[title="Switching frequency"]', '');
  await page.keyboard.press('Backspace');
  await page.keyboard.press('Tab');
  await waitNode(async () => (await hasChangedBadge()) === null, 'Expected badge cleared after restoring switching frequency');
  await fill('#tab-emi input[aria-label="Frequencies"]', '500k, 5M');
  await page.keyboard.press('Tab');
  await waitNode(async () => (await hasChangedBadge()) !== null, 'Expected settings changed badge for frequencies list');
  await fill('#tab-emi input[aria-label="Frequencies"]', '');
  await page.keyboard.press('Backspace');
  await page.keyboard.press('Tab');
  await waitNode(async () => (await hasChangedBadge()) === null, 'Expected badge cleared after restoring frequencies list');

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
  const compareText = await page.$eval('#tab-emi .emi-compare-group', (el) => el.textContent || '');
  assert(compareText.includes('Negative (blue): the field is smaller than in the reference.'), `Missing change hint in compare group: ${compareText}`);
  const expectedRefTime = await page.evaluate((iso) => {
    const d = new Date(iso);
    const p = (n) => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  }, FIXTURE.reference.time);
  assert(compareText.includes(expectedRefTime), `Expected reference time ${expectedRefTime} in: ${compareText}`);
  const beforeChange = await canvasPixels();
  await page.evaluate(() => [...document.querySelectorAll('#tab-emi [aria-label="Field map view"] button')].find((b) => b.textContent === 'Change')?.click());
  await until(() => import('/js/core.js').then((c) => c.app.emiView === 'change'));
  await new Promise((r) => setTimeout(r, 150));
  const changeScale = await page.$eval('#board .emi-scale', (el) => el.textContent.trim());
  assert(/−20\s*dB/.test(changeScale) && /\+20\s*dB/.test(changeScale), `Expected change scale −20 dB to +20 dB, got: ${changeScale}`);
  const afterChange = await canvasPixels();
  assert(beforeChange !== afterChange, 'Expected switching to Change map to change PCB canvas pixels');

  await shot(`emi-${theme}`);

  // Report A m2: lines without comparison show their reason beside the line.
  state = {
    ...state,
    newer_run: true,
    change: {
      ...state.change,
      left: [
        { harmonic: 60, freq: 30000000, side: 'now', reason: 'Refused in now: Time step too coarse for 30 MHz.' },
        { harmonic: 99, freq: 49500000, side: 'before', reason: 'Only in the before layout.' },
      ],
    },
  };
  await page.evaluate(async () => (await import('/js/core.js')).readEmi());
  await until(() => document.querySelector('#tab-emi .emi-summary')?.textContent.includes('older run'));
  const refusedLeftText = await page.$eval('#tab-emi .emi-lines-table tr.emi-refused', (tr) => tr.textContent.trim());
  assert(refusedLeftText.includes('Refused in now: Time step too coarse for 30 MHz.'), `Expected left reason beside line, got: ${refusedLeftText}`);
  const leftUnder = await page.$eval('#tab-emi .emi-left', (el) => el.textContent.trim());
  assert(leftUnder.includes('Only in the before layout.'), `Expected before-only left reason under table, got: ${leftUnder}`);

  // The label "older run" goes when the newer run is deleted.
  state = { ...state, newer_run: false };
  await page.evaluate(async () => (await import('/js/core.js')).emit('runs'));
  await until(() => !document.querySelector('#tab-emi .emi-summary')?.textContent.includes('older run'));

  // Notes sorting: important and unknown notes stand above the tables; below notes stay in the footer.
  const aboveNotes = ['The circuit is not settled.', 'A new warning note.'];
  const belowNotes = [
    'Bench equipment (V1): pads.',
    'Layer heights are assumed.',
    'The currents repeat near 500 kHz.',
    'Tracks lie in the plane layer.',
    '2 edges are too near to the next edge.',
    'Only 1 time step.',
    'At 500 kHz the field over the plane is about 1 % exact.',
  ];
  state = { ...state, notes: [...aboveNotes, ...belowNotes] };
  await page.evaluate(async () => (await import('/js/core.js')).readEmi());
  await until(() => document.querySelector('#tab-emi .emi-field-group .emi-notes')?.textContent.includes('A new warning note.'));
  const placedNotes = await page.evaluate(() => ({
    above: [...document.querySelectorAll('#tab-emi .emi-field-group .emi-notes .note')].map((el) => el.textContent.trim()),
    below: [...document.querySelectorAll('#tab-emi .emi-footer-group .emi-notes .note')].map((el) => el.textContent.trim()),
  }));
  assert(JSON.stringify(placedNotes.above) === JSON.stringify(aboveNotes), `Unexpected notes above tables: ${JSON.stringify(placedNotes.above)}`);
  assert(JSON.stringify(placedNotes.below) === JSON.stringify(belowNotes), `Unexpected notes below tables: ${JSON.stringify(placedNotes.below)}`);

  // m4: keyboard navigation on Frequencies, Hot loops, and Tracks over a gap.
  // page.focus() finds the row and gives it the focus in two steps. A new drawing between them takes the row away.
  const focusRow = (row) => until((s) => {
    const el = document.querySelector(s);
    el?.focus();
    return el !== null && document.activeElement === el;
  }, row);
  const firstLineRow = '#tab-emi .emi-lines-table tbody tr:first-child';
  const secondLineRow = '#tab-emi .emi-lines-table tbody tr:nth-child(2)';
  assert((await page.$eval(firstLineRow, (el) => el.getAttribute('tabindex'))) === '0', 'Expected tabindex=0 on line row');
  assert((await page.$eval(firstLineRow, (el) => el.getAttribute('aria-selected'))) === 'true', 'Expected aria-selected=true on first line row');
  await focusRow(secondLineRow);
  await page.keyboard.press('Enter');
  await until(() => import('/js/core.js').then((c) => c.app.emiLine === 1));
  assert((await page.$eval(secondLineRow, (el) => el.getAttribute('aria-selected'))) === 'true', 'Expected aria-selected=true on second line row');
  await focusRow(firstLineRow);
  const runPosts = [];
  page.on('request', (r) => r.method() === 'POST' && runPosts.push(r.url()));
  await page.keyboard.press(' ');
  await until(() => import('/js/core.js').then((c) => c.app.emiLine === 0));
  await new Promise((r) => setTimeout(r, 300));
  assert(runPosts.length === 0, `Expected Space on a row to start nothing, got ${runPosts}`);

  const firstLoopRow = '#tab-emi .emi-loops-table tbody tr:first-child';
  assert((await page.$eval(firstLoopRow, (el) => el.getAttribute('tabindex'))) === '0', 'Expected tabindex=0 on loop row');
  await focusRow(firstLoopRow);
  await page.keyboard.press('Enter');
  await until(() => import('/js/core.js').then((c) => c.app.emiLoop === null));
  assert((await page.$eval(firstLoopRow, (el) => el.getAttribute('aria-pressed'))) === 'false', 'Expected aria-pressed=false after toggle');
  await focusRow(firstLoopRow);
  await page.keyboard.press(' ');
  await until(() => import('/js/core.js').then((c) => c.app.emiLoop === 0));
  assert((await page.$eval(firstLoopRow, (el) => el.getAttribute('aria-pressed'))) === 'true', 'Expected aria-pressed=true after Space');

  const firstGapRow = '#tab-emi .emi-gaps-table tbody tr:first-child';
  assert((await page.$eval(firstGapRow, (el) => el.getAttribute('tabindex'))) === '0', 'Expected tabindex=0 on gap row');
  await page.evaluate(async () => {
    const core = await import('/js/core.js');
    window.__gapFocusCount = 0;
    window.__loopAtGapFocus = [];
    core.on('board-focus', () => {
      window.__gapFocusCount++;
      window.__loopAtGapFocus.push(core.app.emiLoop);
    });
  });
  await focusRow(firstGapRow);
  await page.keyboard.press('Enter');
  await until(() => window.__gapFocusCount >= 1);
  const gapState = await page.evaluate(async () => ({
    seen: window.__loopAtGapFocus[0],
    now: (await import('/js/core.js')).app.emiLoop,
  }));
  assert(gapState.seen === null && gapState.now === null, `Expected setEmiLoop(null) before board-focus, got ${JSON.stringify(gapState)}`);
  await focusRow(firstGapRow);
  await page.keyboard.press(' ');
  await until(() => window.__gapFocusCount >= 2);

  // m2: job completion and reconnect (online) refresh /api/emi.
  const getsBeforeJob = getCount;
  await page.evaluate(async () => {
    const core = await import('/js/core.js');
    core.emit('job', { id: 'other-tab-emi', kind: 'emi', status: 'done' });
  });
  await waitNode(() => getCount > getsBeforeJob, 'Expected readEmi() after emi job finished');
  const getsBeforeOnline = getCount;
  await page.evaluate(async () => {
    const core = await import('/js/core.js');
    core.emit('online', true);
  });
  await waitNode(() => getCount > getsBeforeOnline, 'Expected readEmi() after reconnect');

  // m5: scale must not overlap the view-controls buttons at 900 px and 1440 px.
  const checkScaleNoOverlap = async (label) => {
    const boxes = await page.evaluate(() => {
      const s = document.querySelector('#board .emi-scale')?.getBoundingClientRect();
      const c = document.querySelector('#board .view-controls')?.getBoundingClientRect();
      return {
        scale: s ? { left: s.left, right: s.right, top: s.top, bottom: s.bottom } : null,
        ctrl: c ? { left: c.left, right: c.right, top: c.top, bottom: c.bottom } : null,
      };
    });
    assert(boxes.scale && boxes.ctrl, `Missing scale or controls at ${label}`);
    const overlapX = boxes.scale.right > boxes.ctrl.left + 1 && boxes.scale.left < boxes.ctrl.right - 1;
    const overlapY = boxes.scale.bottom > boxes.ctrl.top + 1 && boxes.scale.top < boxes.ctrl.bottom - 1;
    assert(!(overlapX && overlapY), `EMI scale overlaps view-controls at ${label}: ${JSON.stringify(boxes)}`);
  };
  await checkScaleNoOverlap(`1440-${theme}`);
  if (theme === 'light') await shot('emi-1440');
  await page.setViewport({ width: 900, height: 700 });
  await new Promise((r) => setTimeout(r, 200));
  await checkScaleNoOverlap(`900-${theme}`);
  if (theme === 'light') await shot('emi-900');
  await page.setViewport({ width: 1440, height: 900 });
  await new Promise((r) => setTimeout(r, 150));

  // Remove the reference.
  await page.evaluate(() => [...document.querySelectorAll('#tab-emi button')].find((b) => b.textContent === 'Remove the reference')?.click());
  await until(() => !document.querySelector('#tab-emi [aria-label="Field map view"]'));
  assert(refPosts.length === 2 && refPosts[1].keep === false, `Expected keep:false reference post, got ${JSON.stringify(refPosts)}`);

  // M1 & m3: first real mouse click on Calculate the field works after editing each of the 3 fields,
  // and Tab keeps focus on the next control.
  const fieldChecks = [
    { selector: '#tab-emi input[title="Height (mm)"]', value: '10', nextLabel: 'Front' },
    { selector: '#tab-emi input[title="Switching frequency"]', value: '500k', nextAria: 'Frequencies' },
    { selector: '#tab-emi input[aria-label="Frequencies"]', value: '500k, 5M, 30M', nextText: 'Calculate the field' },
  ];
  for (const fc of fieldChecks) {
    await fill(fc.selector, fc.value);
    await page.keyboard.press('Tab');
    await new Promise((r) => setTimeout(r, 120));
    const focused = await page.evaluate(() => {
      const el = document.activeElement;
      return {
        tag: el?.tagName || '',
        text: (el?.textContent || '').trim(),
        aria: el?.getAttribute('aria-label') || '',
      };
    });
    if (fc.nextLabel) assert(focused.text === fc.nextLabel, `Expected focus on ${fc.nextLabel} after Tab from ${fc.selector}, got ${JSON.stringify(focused)}`);
    if (fc.nextAria) assert(focused.aria === fc.nextAria, `Expected focus on ${fc.nextAria} after Tab from ${fc.selector}, got ${JSON.stringify(focused)}`);
    if (fc.nextText) assert(focused.text === fc.nextText, `Expected focus on ${fc.nextText} after Tab from ${fc.selector}, got ${JSON.stringify(focused)}`);
  }
  await page.evaluate(() => [...document.querySelectorAll('#tab-emi [aria-label="Side"] button')].find((b) => b.textContent === 'Back')?.click());
  await page.evaluate(() => {
    const sel = document.querySelector('#tab-emi select[aria-label="Reference plane"]');
    sel.value = 'B.Cu';
    sel.dispatchEvent(new Event('change', { bubbles: true }));
  });
  await new Promise((r) => setTimeout(r, 80));
  // Real mouse click on Calculate the field immediately after editing each of the 3 fields without Enter/Tab.
  const firstClicks = [
    { selector: '#tab-emi input[title="Height (mm)"]', value: '12.345', check: (p) => p.height === 12.345, label: 'height=12.345' },
    { selector: '#tab-emi input[title="Switching frequency"]', value: '600k', check: (p) => p.frequency === 600000, label: 'frequency=600k' },
    { selector: '#tab-emi input[aria-label="Frequencies"]', value: '500k, 5M', check: (p) => JSON.stringify(p.lines) === JSON.stringify([500000, 5000000]), label: 'lines=[500k,5M]' },
  ];
  for (const fc of firstClicks) {
    const before = posts.length;
    await fill(fc.selector, fc.value);
    await click('#tab-emi .emi-field-group button.primary');
    await waitNode(() => posts.length === before + 1, `Expected POST /api/emi for ${fc.label}`);
    assert(fc.check(posts.at(-1)), `Expected ${fc.label} from first click, got ${JSON.stringify(posts.at(-1))}`);
    await until(() => !document.querySelector('#tab-emi .emi-field-group button.primary')?.disabled);
    await waitNode(async () => (await hasChangedBadge()) === null, `Expected no settings changed badge after the calculation with ${fc.label}`, 5000);
  }
  await fill('#tab-emi input[aria-label="Frequencies"]', '5M, 500k');
  await page.keyboard.press('Tab');
  await new Promise((r) => setTimeout(r, 300));
  assert((await hasChangedBadge()) === null, 'Expected no settings changed badge for the same frequencies in another order');
  await fill('#tab-emi input[title="Height (mm)"]', '10');
  await fill('#tab-emi input[title="Switching frequency"]', '500k');
  await fill('#tab-emi input[aria-label="Frequencies"]', '500k, 5M, 30M');
  await click('#tab-emi .emi-field-group button.primary');
  await until(() => import('/js/core.js').then((c) => c.app.emi?.height === 10 && c.app.emi?.side === 'back'));
  assert(posts.at(-1).height === 10, `Expected height=10, got ${posts.at(-1).height}`);
  assert(posts.at(-1).side === 'back', `Expected side=back, got ${posts.at(-1).side}`);
  assert(posts.at(-1).plane === 'B.Cu', `Expected plane=B.Cu, got ${posts.at(-1).plane}`);
  assert(posts.at(-1).frequency === 500000, `Expected frequency=500000, got ${posts.at(-1).frequency}`);
  assert(JSON.stringify(posts.at(-1).lines) === JSON.stringify([500000, 5000000, 30000000]), `Unexpected lines: ${JSON.stringify(posts.at(-1).lines)}`);

  // Toggle EMI map off and back on, verifying pixels change.
  const mapOnPixels = await canvasPixels();
  await click('#board .emi-toggle');
  await until(() => document.querySelector('#board .emi-scale')?.hidden);
  await new Promise((r) => setTimeout(r, 150));
  const mapOffPixels = await canvasPixels();
  assert(mapOnPixels !== mapOffPixels, 'Expected toggling EMI map off to change PCB canvas pixels');
  const withoutMap = await voltages();
  assert(withoutMap.chips > 0 && withoutMap.scale, `Expected the voltages back without the map, got ${JSON.stringify(withoutMap)}`);

  // Later calculation from Schematic view must not switch the view.
  await page.evaluate(() => [...document.querySelectorAll('#top .seg button')].find((b) => b.textContent === 'Schematic')?.click());
  await until(() => import('/js/core.js').then((c) => c.app.view === 'schematic'));
  const beforeLater = posts.length;
  await click('#tab-emi .emi-field-group button.primary');
  await waitNode(() => posts.length === beforeLater + 1, 'Expected POST /api/emi for later calculation');
  await until(() => !document.querySelector('#tab-emi .emi-field-group button.primary')?.disabled);
  const viewAfterLater = await page.evaluate(() => import('/js/core.js').then((c) => c.app.view));
  assert(viewAfterLater === 'schematic', `Expected later calculation to keep schematic view, got ${viewAfterLater}`);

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
