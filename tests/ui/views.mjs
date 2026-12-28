// Schematic and PCB views: overlays, probing, modes, pan/zoom, menus, board canvas, both view and fit.
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { bench } from './harness.mjs';

const assert = (ok, what) => {
  if (!ok) throw new Error(what);
};

const equal = (a, b, what) => {
  if (a !== b) throw new Error(`${what}: ${JSON.stringify(a)} is not ${JSON.stringify(b)}`);
};

const scenario = (theme) => async ({ page, shot, until }) => {
  const core = (fn, ...args) => page.evaluate(new Function('args', `return import('/js/core.js').then((core) => (${fn})(core, ...args))`), args);
  const sheet = (fn, ...args) => page.evaluate(new Function('args', `return import('/js/sheet.js').then((s) => (${fn})(s, ...args))`), args);
  const board = (fn, ...args) => page.evaluate(new Function('args', `return import('/js/board.js').then((b) => (${fn})(b, ...args))`), args);

  await until(() => document.querySelector('#top .project').textContent === 'sensor-board');
  await until(() => document.querySelectorAll('#sheet .sheet-wires path.wire-v').length > 0);

  // Initial schematic screenshot
  await shot(`views-sheet-${theme}`);

  // 1. Overlay has a path for +5V with voltColor(4.9999)
  const wireColor = await page.evaluate(() => {
    const p = document.querySelector('#sheet .sheet-wires path[data-net="+5V"]');
    return p ? p.getAttribute('stroke') : null;
  });
  const expectedColor = await core((c) => c.voltColor(4.9999));
  equal(wireColor, expectedColor, '+5V wire colour');

  // 2. Pointer over a wire of /OUT shows tooltip with "OUT" and changes #reading
  const outPt = await sheet((s) => s.screenOf({ kind: 'net', net: '/OUT' }));
  assert(outPt, 'screenOf /OUT returned null');
  await page.mouse.move(outPt.x, outPt.y);
  await until(() => {
    const t = document.querySelector('.tip.view-tip');
    return t && !t.hidden && /OUT/.test(t.textContent);
  });
  // Nothing drives the input of this new bench, so the output has no value
  const tip = () => page.$eval('.tip.view-tip', (e) => e.textContent);
  equal(await page.$eval('#reading', (e) => e.textContent), 'unknown', '#reading of /OUT');
  assert((await tip()).includes('It depends on SENSE_F and SENSE_IN, which float.'), `tip of /OUT: ${await tip()}`);
  const inPt = await sheet((s) => s.screenOf({ kind: 'net', net: '/SENSE_IN' }));
  await page.mouse.move(inPt.x, inPt.y);
  await until(() => document.querySelector('#reading').textContent === 'floating');
  assert((await tip()).includes('Nothing sets the voltage of this net.'), `tip of /SENSE_IN: ${await tip()}`);
  assert(/current not computed/.test(await page.$eval('#tab-power .entry[data-id="PSU1"]', (e) => e.textContent)), 'PSU1 shows a current');
  await page.mouse.move(outPt.x, outPt.y);

  // 3. Real mouse click on /OUT adds trace V(/OUT) and selects the net
  await page.mouse.click(outPt.x, outPt.y);
  await until(() => import('/js/core.js').then((c) => c.app.sel?.net === '/OUT' && c.app.traces.some((t) => t.expr === 'V(/OUT)')));
  if (theme === 'light') await shot('views-selected');

  // 4. Shift + click on another net (+5V) gives two traces
  const v5Pt = await sheet((s) => s.screenOf({ kind: 'net', net: '+5V' }));
  assert(v5Pt, 'screenOf +5V returned null');
  await page.keyboard.down('Shift');
  await page.mouse.click(v5Pt.x, v5Pt.y);
  await page.keyboard.up('Shift');
  await until(() => import('/js/core.js').then((c) => c.app.traces.length === 2));
  const twoExprs = await core((c) => c.app.traces.map((t) => t.expr));
  assert(twoExprs.includes('V(/OUT)') && twoExprs.includes('V(+5V)'), `Expected V(/OUT) and V(+5V), got ${twoExprs.join(', ')}`);

  // 5. Mode I: click on pin 1 of U2 adds I(U2.1)
  await page.keyboard.press('i');
  await until(() => import('/js/core.js').then((c) => c.app.mode === 'I'));
  if (theme === 'light') await shot('views-sheet-i');
  const u2p1 = await sheet((s) => s.screenOf({ kind: 'pin', ref: 'U2', num: '1' }));
  assert(u2p1, 'screenOf U2.1 returned null');
  await page.mouse.click(u2p1.x, u2p1.y);
  await until(() => import('/js/core.js').then((c) => c.app.traces.some((t) => t.expr === 'I(U2.1)')));

  // 6. Mode P: click on U1 adds P(U1)
  await page.keyboard.press('p');
  await until(() => import('/js/core.js').then((c) => c.app.mode === 'P'));
  if (theme === 'light') await shot('views-sheet-p');
  const u1Pt = await sheet((s) => s.screenOf({ kind: 'part', ref: 'U1' }));
  assert(u1Pt, 'screenOf U1 returned null');
  await page.mouse.click(u1Pt.x, u1Pt.y);
  await until(() => import('/js/core.js').then((c) => c.app.traces.some((t) => t.expr === 'P(U1)')));

  // Back to mode V for pan/zoom tests
  await page.keyboard.press('v');
  await until(() => import('/js/core.js').then((c) => c.app.mode === 'V'));

  // 7. Drag of 200 px moves the view and does not add a trace
  const firstFitPt = await sheet((s) => s.screenOf({ kind: 'net', net: '/OUT' }));
  const firstRefPt = await sheet((s) => s.screenOf({ kind: 'part', ref: 'U1' }));
  const beforeTraces = await core((c) => c.app.traces.map((t) => t.expr).join(','));
  const sheetRect = await page.$eval('#sheet', (e) => {
    const r = e.getBoundingClientRect();
    return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
  });
  await page.mouse.move(sheetRect.x, sheetRect.y);
  await page.mouse.down();
  await page.mouse.move(sheetRect.x + 200, sheetRect.y + 40, { steps: 10 });
  await page.mouse.up();
  await new Promise((r) => setTimeout(r, 150));
  const afterDragPt = await sheet((s) => s.screenOf({ kind: 'net', net: '/OUT' }));
  assert(Math.hypot(afterDragPt.x - firstFitPt.x, afterDragPt.y - firstFitPt.y) > 150, `Drag did not move view: ${JSON.stringify(firstFitPt)} -> ${JSON.stringify(afterDragPt)}`);
  equal(await core((c) => c.app.traces.map((t) => t.expr).join(',')), beforeTraces, 'Drag must not change traces');

  // Fit restores the first view
  await page.keyboard.press('f');
  await new Promise((r) => setTimeout(r, 150));
  const restoredPt = await sheet((s) => s.screenOf({ kind: 'net', net: '/OUT' }));
  assert(Math.hypot(restoredPt.x - firstFitPt.x, restoredPt.y - firstFitPt.y) <= 1.5, `Fit did not restore view: ${JSON.stringify(firstFitPt)} -> ${JSON.stringify(restoredPt)}`);

  // 8. Wheel changes the scale and keeps the point under the pointer in place (<= 1 px)
  const wheelTarget = await sheet((s) => s.screenOf({ kind: 'net', net: '/OUT' }));
  const refBefore = await sheet((s) => s.screenOf({ kind: 'part', ref: 'U1' }));
  await page.mouse.move(wheelTarget.x, wheelTarget.y);
  await page.mouse.wheel({ deltaY: -400 });
  await new Promise((r) => setTimeout(r, 180));
  const wheelAfter = await sheet((s) => s.screenOf({ kind: 'net', net: '/OUT' }));
  const refAfter = await sheet((s) => s.screenOf({ kind: 'part', ref: 'U1' }));
  assert(Math.hypot(wheelAfter.x - wheelTarget.x, wheelAfter.y - wheelTarget.y) <= 1.0, `Wheel anchor drifted: ${JSON.stringify(wheelTarget)} -> ${JSON.stringify(wheelAfter)}`);
  assert(Math.hypot(refAfter.x - refBefore.x, refAfter.y - refBefore.y) > 5, 'Wheel did not change scale');

  // Fit after zoom restores the first view back
  await page.keyboard.press('f');
  await new Promise((r) => setTimeout(r, 150));
  const refRestored = await sheet((s) => s.screenOf({ kind: 'part', ref: 'U1' }));
  assert(Math.hypot(refRestored.x - firstRefPt.x, refRestored.y - firstRefPt.y) <= 1.5, 'Fit after zoom did not restore view');

  // 9. Double click on R4 opens the tab parts
  const r4Pt = await sheet((s) => s.screenOf({ kind: 'part', ref: 'R4' }));
  assert(r4Pt, 'screenOf R4 returned null');
  await page.mouse.click(r4Pt.x, r4Pt.y, { count: 2 });
  await until(() => import('/js/core.js').then((c) => c.app.tab === 'parts'));

  // 10. Right click on /SENSE_IN opens the menu
  const sensePt = await sheet((s) => s.screenOf({ kind: 'net', net: '/SENSE_IN' }));
  assert(sensePt, 'screenOf /SENSE_IN returned null');
  await page.mouse.click(sensePt.x, sensePt.y, { button: 'right' });
  await until(() => {
    const m = document.querySelector('.menu');
    return m && /SENSE_IN/.test(m.textContent);
  });
  await page.keyboard.press('Escape');
  await until(() => !document.querySelector('.menu'));

  const clickView = (n) => page.$eval(`#top .seg button:nth-child(${n})`, (b) => b.click());
  // 11. PCB view draws (> 3 distinct colours)
  await core((c) => c.select(null));
  await clickView(2);
  await until(() => import('/js/core.js').then((c) => c.app.view === 'pcb' && Boolean(c.app.board)));
  await new Promise((r) => setTimeout(r, 200));
  await shot(`views-board-${theme}`);
  const colourCount = await page.evaluate(() => {
    const c = document.querySelector('#board canvas');
    const ctx = c.getContext('2d');
    const data = ctx.getImageData(0, 0, c.width, c.height).data;
    const seen = new Set();
    const step = 4 * 16;
    for (let i = 0; i < data.length; i += step) {
      if (data[i + 3] === 0) continue;
      seen.add(`${data[i]},${data[i + 1]},${data[i + 2]}`);
      if (seen.size > 32) break;
    }
    return seen.size;
  });
  assert(colourCount > 3, `PCB canvas drew only ${colourCount} colours`);

  // 12. Click on pad J1.1 selects /VIN
  const j1p1 = await board((b) => b.screenOf({ kind: 'pin', ref: 'J1', num: '1' }));
  assert(j1p1, 'board screenOf J1.1 returned null');
  await page.mouse.click(j1p1.x, j1p1.y);
  await until(() => import('/js/core.js').then((c) => c.app.sel?.kind === 'net' && c.app.sel?.net === '/VIN'));

  // 13. "Both" shows the two views
  await clickView(3);
  await until(() => import('/js/core.js').then((c) => c.app.view === 'both'));
  const bothVisible = await page.evaluate(() => !document.getElementById('sheet').hidden && !document.getElementById('board').hidden);
  assert(bothVisible, 'Both view did not show #sheet and #board');
  if (theme === 'light') await shot('views-both');
};

/** What lies over the two views: chips, colours and words. */
const overlays = async ({ page, shot, until }) => {
  const board = (fn) => page.evaluate(new Function(`return import('/js/board.js').then(${fn})`));
  const edit = (fn, ...args) => page.evaluate(new Function('args', `return import('/js/core.js').then((c) => c.editBench((b) => { (${fn})(b, ...args); }))`), args);
  const cross = (a, b) => a.x1 < b.x2 && a.x2 > b.x1 && a.y1 < b.y2 && a.y2 > b.y1;
  const within = (a, b) => a.x1 >= b.x1 && a.y1 >= b.y1 && a.x2 <= b.x2 && a.y2 <= b.y2;
  const boxes = (selector) => page.$$eval(selector, (els) => els.map((e) => {
    const r = e.getBoundingClientRect();
    return { text: e.textContent, x1: r.left, y1: r.top, x2: r.right, y2: r.bottom };
  }));
  /** The texts and the symbols of the sheet in pixels of the window. Two pins give the scale. */
  const drawn = () => page.evaluate(async () => {
    const [c, s] = await Promise.all([import('/js/core.js'), import('/js/sheet.js')]);
    const data = await c.sheetData(c.app.state.pages[0].index);
    const a = data.pins[0];
    const b = data.pins.find((p) => Math.abs(p.x - a.x) > 50);
    const [pa, pb] = [a, b].map((p) => s.screenOf({ ...p, kind: 'pin' }));
    const k = (pb.x - pa.x) / (b.x - a.x);
    const box = ([x1, y1, x2, y2], text) => ({ text, x1: pa.x + (x1 - a.x) * k, y1: pa.y + (y1 - a.y) * k, x2: pa.x + (x2 - a.x) * k, y2: pa.y + (y2 - a.y) * k });
    return { texts: data.texts.map((t) => box(t, t[4])), symbols: data.symbols.map((t) => box(t.box, t.ref)) };
  });

  await until(() => document.querySelectorAll('#sheet .view-chip.volt').length > 3);
  let { texts, symbols } = await drawn();
  const noCross = (some, others, what) => {
    for (const a of some) for (const b of others) assert(!cross(a, b), `${what}: ${a.text} covers ${b.text}`);
  };
  noCross(await boxes('#sheet .view-chip.volt'), texts.filter((t) => t.text !== 'VIN'), 'voltage'); // the wire of VIN is shorter than its value
  noCross(await boxes('#sheet .volt-scale'), symbols, 'voltage scale');
  assert(/floating/.test((await boxes('#sheet .volt-scale'))[0].text), 'The scale does not explain the dashed nets');

  // The text of a label belongs to its net
  const label = texts.find((t) => t.text === 'SENSE_F');
  await page.mouse.move((label.x1 + label.x2) / 2, (label.y1 + label.y2) / 2);
  await until(() => import('/js/core.js').then((c) => c.app.hover?.net === '/SENSE_F'));

  /** A new result can move the sheet between two questions to the page, so ask again for three seconds. */
  const soon = async (test, message) => {
    for (let tries = 0; !(await test()); tries++) {
      assert(tries < 60, message);
      await new Promise((r) => setTimeout(r, 50));
    }
  };

  // The value on the bench covers the value of the schematic. A part that is out has a word.
  await edit((b) => { b.parts.R4 = { params: { R: 75e3 } }; });
  await until(() => document.querySelector('#sheet .view-chip.own-value')?.textContent === '75k');
  await soon(async () => {
    ({ texts, symbols } = await drawn());
    const r4 = symbols.find((s) => s.text === 'R4');
    const written = texts.filter((t) => t.text === '100k').sort((a, b) => Math.hypot(a.x1 - r4.x1, a.y1 - r4.y1) - Math.hypot(b.x1 - r4.x1, b.y1 - r4.y1))[0];
    return cross((await boxes('#sheet .view-chip.own-value'))[0], written);
  }, 'The value 75k is not on the value of R4');
  await edit((b) => { b.parts.R4 = { model: { type: 'open' } }; });
  await until(() => document.querySelector('#sheet .view-chip.own-value')?.textContent === 'open');
  await soon(async () => cross((await boxes('#sheet .view-chip.own-value'))[0], (await drawn()).symbols.find((s) => s.text === 'R4')), 'The word open is not on R4');

  // A new source is visible in the first view, also beside the PCB
  await edit((b) => { b.sources.push({ id: 'SIG1', type: 'generator', shape: 'sine', plus: '/SENSE_IN', minus: 'GND', amplitude: 0.1, frequency: 1000, offset: 2.5, points: [], file: '' }); });
  await until(() => document.querySelectorAll('#sheet .view-chip.bench').length === 2);
  const chipText = (id) => page.evaluate((target) => [...document.querySelectorAll('#sheet .view-chip.bench')].find((el) => el.querySelector('b')?.textContent === target)?.textContent || '', id);
  const chipTitle = (id) => page.evaluate((target) => [...document.querySelectorAll('#sheet .view-chip.bench')].find((el) => el.querySelector('b')?.textContent === target)?.title || '', id);
  assert(/1\s*kHz/.test(await chipText('SIG1')), `sine chip text: ${await chipText('SIG1')}`);
  await edit((b) => { b.sources.find((s) => s.id === 'SIG1').shape = 'csv'; });
  await until(() => [...document.querySelectorAll('#sheet .view-chip.bench')].some((el) => el.querySelector('b')?.textContent === 'SIG1' && el.textContent.includes('CSV')));
  assert(!/Hz/.test(await chipText('SIG1')), `csv chip kept frequency: ${await chipText('SIG1')}`);
  await edit((b) => { b.sources.find((s) => s.id === 'SIG1').shape = 'pwl'; });
  await until(() => [...document.querySelectorAll('#sheet .view-chip.bench')].some((el) => el.querySelector('b')?.textContent === 'SIG1' && el.textContent.includes('PWL')));
  await edit((b) => { b.sources.find((s) => s.id === 'SIG1').shape = 'dc'; });
  await until(() => [...document.querySelectorAll('#sheet .view-chip.bench')].some((el) => el.querySelector('b')?.textContent === 'SIG1' && /2\.5\s*V/.test(el.textContent)));
  await edit((b) => { b.sources.find((s) => s.id === 'SIG1').shape = 'sine'; });
  await until(() => [...document.querySelectorAll('#sheet .view-chip.bench')].some((el) => el.querySelector('b')?.textContent === 'SIG1' && /1\s*kHz/.test(el.textContent)));

  // A pulsed load chip shows low / high current in OP without changing the solved current
  const beforeLoad = await page.evaluate(() => import('/js/core.js').then((c) => c.app.op?.supplies?.PSU1?.amps));
  await edit((b) => { b.loads.push({ id: 'LOAD1', type: 'step', plus: '+5V', minus: 'GND', on: true, low: 2e-6, high: 8e-3, width: 1e-3, period: 10e-3 }); });
  await until(() => [...document.querySelectorAll('#sheet .view-chip.bench')].some((el) => el.querySelector('b')?.textContent === 'LOAD1'));
  const loadText = await chipText('LOAD1');
  const loadTitle = await chipTitle('LOAD1');
  assert(/2\s*µA\s*\/\s*8\s*mA/.test(loadText), `pulsed load chip text: ${loadText}`);
  assert(loadTitle.includes('Low / high current'), `pulsed load chip title: ${loadTitle}`);
  await page.evaluate(() => import('/js/core.js').then((c) => c.readOp()));
  const afterLoad = await page.evaluate(() => import('/js/core.js').then((c) => c.app.op?.supplies?.PSU1?.amps));
  if (typeof beforeLoad === 'number' && typeof afterLoad === 'number') {
    assert(Math.abs((afterLoad - beforeLoad) - 2e-6) < 1e-6, `pulsed load OP current delta: ${afterLoad - beforeLoad}`);
  }
  await edit((b) => { b.loads = b.loads.filter((l) => l.id !== 'LOAD1'); });
  await until(() => document.querySelectorAll('#sheet .view-chip.bench').length === 2);
  const seen = (what) => soon(async () => {
    const [view] = await boxes('#sheet');
    return (await boxes('#sheet .view-chip.bench')).every((chip) => within(chip, view));
  }, `${what}: a source is outside the view`);
  await seen('schematic');
  await page.$eval('#top .seg button:nth-child(3)', (b) => b.click());
  await until(() => import('/js/core.js').then((c) => c.app.view === 'both' && Boolean(c.app.board)));
  await new Promise((r) => setTimeout(r, 300));
  await seen('both views');
  await shot('views-bench');

  // Values on the PCB stay off the references
  await page.$eval('#top .seg button:nth-child(2)', (b) => b.click());
  await new Promise((r) => setTimeout(r, 300));
  for (const [key, least] of [['v', 6], ['p', 3]]) {
    await page.keyboard.press(key);
    await new Promise((r) => setTimeout(r, 150));
    const { chips, refs } = await board((b) => b.labels());
    assert(chips.length >= least && refs.length > 30, `mode ${key}: ${chips.length} values and ${refs.length} references`);
    noCross(chips, refs.map((r) => ({ ...r, text: r.ref })), `PCB mode ${key}`);
    for (const [i, chip] of chips.entries()) noCross([chip], chips.slice(i + 1), `PCB mode ${key}`);
    await shot(`views-board-${key}`);
  }
};

const sharedSheets = async ({ page, until }) => {
  await until(() => import('/js/core.js').then((c) => c.app.state?.pages?.length === 3 && Boolean(c.sheetData)));
  const data = await page.evaluate(() => import('/js/core.js').then((c) => c.sheetData(0)));
  equal(data.sheets?.length, 2, 'expected two child sheet boxes on root');
  const byName = Object.fromEntries(data.sheets.map((s) => [s.name, s]));
  assert(byName.Low && byName.High && byName.Low.index !== byName.High.index, 'Low and High must map to different sheet indices');
  const centerOf = (box, view) => page.evaluate(([b, v]) => {
    const r = document.querySelector('#sheet .sheet-stage').getBoundingClientRect();
    const mx = (b[0] + b[2]) / 2;
    const my = (b[1] + b[3]) / 2;
    return [r.left + ((mx - v[0]) / v[2]) * r.width, r.top + ((my - v[1]) / v[3]) * r.height];
  }, [box, view]);
  for (const name of ['Low', 'High']) {
    await page.evaluate(() => import('/js/core.js').then((c) => c.setSheet(0)));
    await until(() => import('/js/core.js').then((c) => c.app.sheet === 0));
    await new Promise((r) => setTimeout(r, 150));
    const [x, y] = await centerOf(byName[name].box, data.view);
    await page.mouse.click(x, y, { count: 2 });
    await until((want) => import('/js/core.js').then((c) => c.app.sheet === want), byName[name].index);
  }
};

function makeSharedSheetProject() {
  const dir = mkdtempSync(join(tmpdir(), 'kispice-sheets-'));
  const rootUuid = '11111111-0000-4000-8000-000000000000';
  const lowUuid = 'aaaaaaaa-0000-4000-8000-000000000001';
  const highUuid = 'bbbbbbbb-0000-4000-8000-000000000002';
  const subUuid = 'cccccccc-0000-4000-8000-000000000001';
  writeFileSync(join(dir, 'root.kicad_pro'), '{}');
  writeFileSync(join(dir, 'sub.kicad_sch'), `(kicad_sch (version 20250114) (generator "eeschema") (uuid "${subUuid}") (paper "A4")
    (lib_symbols (symbol "R" (symbol "R_1_1"
      (pin passive line (at 0 3.81 270) (length 1.27) (name "") (number "1"))
      (pin passive line (at 0 -3.81 90) (length 1.27) (name "") (number "2")))))
    (symbol (lib_id "R") (at 50 50 0) (unit 1) (uuid "dddddddd-0000-4000-8000-000000000001")
      (property "Reference" "R?") (property "Value" "1k")
      (instances (project "root"
        (path "/${rootUuid}/${lowUuid}" (reference "R1") (unit 1))
        (path "/${rootUuid}/${highUuid}" (reference "R2") (unit 1)))))
    (sheet_instances (path "/" (page "2"))))`);
  writeFileSync(join(dir, 'root.kicad_sch'), `(kicad_sch (version 20250114) (generator "eeschema") (uuid "${rootUuid}") (paper "A4")
    (sheet (at 20 30) (size 40 20) (uuid "${lowUuid}") (property "Sheetname" "Low") (property "Sheetfile" "sub.kicad_sch"))
    (sheet (at 80 30) (size 40 20) (uuid "${highUuid}") (property "Sheetname" "High") (property "Sheetfile" "sub.kicad_sch"))
    (sheet_instances (path "/" (page "1"))))`);
  return dir;
}

await bench('views light', scenario('light'), { width: 1440, height: 900 });
await bench('views dark', scenario('dark'), { theme: 'dark', width: 1440, height: 900 });
await bench('views overlays', overlays, { width: 1440, height: 900 });
const sharedDir = makeSharedSheetProject();
try {
  await bench('views shared sheets', sharedSheets, { width: 1440, height: 900, project: sharedDir });
} finally {
  rmSync(sharedDir, { recursive: true, force: true });
}
