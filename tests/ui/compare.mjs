// End-to-end test for comparing temperatures in the Heat tab in light and dark themes.
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { bench } from './harness.mjs';

const assert = (ok, message) => {
  if (!ok) throw new Error(message);
};

const OTHER = resolve(dirname(fileURLToPath(import.meta.url)), '../../examples/sensor-board/sensor-board.kicad_pro');

const scenario = (theme) => async ({ page, shot, until, click, fill, forgive }) => {
  // Set power for U1 so the comparison has temperatures to show.
  await page.evaluate(() => import('/js/core.js').then((c) => c.editBench((b) => {
    b.heat = { cell: 2, parts: { U1: { power: 1 } } };
  })));
  await until(() => import('/js/core.js').then((c) => c.app.state.bench.heat?.parts?.U1?.power === 1));

  // Open Heat tab and wait for the Compare group.
  await click('#for-heat');
  await until(() => document.querySelector('#tab-heat .heat-compare-group'));

  // Switch compare source to Project.
  await page.evaluate(() => [...document.querySelectorAll('#tab-heat [aria-label="Compare source"] button')].find((b) => b.textContent === 'Project')?.click());
  await until(() => document.querySelector('#tab-heat input[aria-label="Other KiCad project path"]'));

  // Compare with the repo copy of sensor-board.
  await fill('#tab-heat input[aria-label="Other KiCad project path"]', OTHER);
  await page.evaluate(() => document.activeElement?.blur?.());
  await page.evaluate(() => [...document.querySelectorAll('#tab-heat .heat-compare-group button')].find((b) => b.textContent === 'Compare temperatures')?.click());
  await until(() => document.querySelector('#tab-heat .heat-compare-table tbody tr'));

  // The table shows only the first rows until "Show all" is clicked; expand it so U1 is listed.
  await page.evaluate(() => document.querySelector('#tab-heat .heat-compare-group .heat-show-all')?.click());
  await until(() => [...document.querySelectorAll('#tab-heat .heat-compare-table tbody tr')].some((r) => r.cells[0]?.textContent?.trim() === 'U1'));

  // Assert U1 row has Before and Now values.
  const u1 = await page.evaluate(() => {
    const tr = [...document.querySelectorAll('#tab-heat .heat-compare-table tbody tr')].find((r) => r.cells[0]?.textContent?.trim() === 'U1');
    if (!tr) return null;
    return {
      before: tr.cells[1]?.textContent?.trim() || '',
      now: tr.cells[2]?.textContent?.trim() || '',
    };
  });
  assert(u1, 'Expected a row for U1 in .heat-compare-table');
  assert(/°C/.test(u1.before), `Expected Before value for U1, got: ${u1.before}`);
  assert(/°C/.test(u1.now), `Expected Now value for U1, got: ${u1.now}`);

  // The notes come after the table: a long list must not push the answer out of the view.
  const order = await page.evaluate(() => [...document.querySelectorAll('#tab-heat .heat-compare-table, #tab-heat .heat-compare-group .heat-notes')].map((el) => el.className));
  assert(order.join() === 'heat-compare-table,heat-notes', `Expected the table before the notes, got: ${order}`);

  // Assert two canvases in .heat-compare-group and visible colour bar (H8) and K unit for Change (H13).
  const layout = await page.evaluate(() => {
    const canvases = [...document.querySelectorAll('#tab-heat .heat-compare-group canvas')];
    const bar = document.querySelector('#tab-heat .heat-compare-group [aria-hidden="true"]');
    const changeTd = document.querySelector('#tab-heat .heat-compare-table tbody tr td:nth-child(4)');
    return {
      canvasCount: canvases.length,
      barWidth: bar ? bar.getBoundingClientRect().width : 0,
      sideBySide: canvases.length === 2 && Math.abs(canvases[0].getBoundingClientRect().top - canvases[1].getBoundingClientRect().top) < 5,
      changeText: changeTd?.textContent?.trim() || '',
    };
  });
  assert(layout.canvasCount === 2, `Expected 2 canvases in .heat-compare-group, got ${layout.canvasCount}`);
  assert(layout.sideBySide, 'Expected Compare maps side by side at 1440 px');
  assert(layout.barWidth > 50, `Expected visible shared colour bar, got width ${layout.barWidth}px`);
  assert(/K$/.test(layout.changeText), `Expected Change in K, got ${layout.changeText}`);

  await shot(`compare-${theme}`);

  // Assert no horizontal overflow at 360 px side width.
  await page.evaluate(() => document.documentElement.style.setProperty('--side', '360px'));
  await new Promise((r) => setTimeout(r, 150));
  const overflow = await page.$eval('#tab-heat', (el) => el.scrollWidth - el.clientWidth);
  assert(overflow <= 1, `Expected no horizontal overflow at 360 px, got ${overflow}px`);

  // A wrong path shows an inline error in the group.
  const missing = join(dirname(OTHER), 'does-not-exist.kicad_pro');
  await fill('#tab-heat input[aria-label="Other KiCad project path"]', missing);
  await page.evaluate(() => document.activeElement?.blur?.());
  await page.evaluate(() => [...document.querySelectorAll('#tab-heat .heat-compare-group button')].find((b) => b.textContent === 'Compare temperatures')?.click());
  await until(() => document.querySelector('#tab-heat .heat-compare-group .error-inline'));
  const errText = await page.$eval('#tab-heat .heat-compare-group .error-inline', (el) => el.textContent.trim());
  assert(errText.length > 0, 'Expected non-empty error message in .error-inline');
  forgive(/400 POST \/api\/heat\/compare|console: Failed to load resource.*400/);
};

await bench('compare light', scenario('light'), { width: 1440, height: 900 });
await bench('compare dark', scenario('dark'), { theme: 'dark', width: 1440, height: 900 });
