// End-to-end test for the Heat tab and PCB heat map in light and dark themes.
import { bench } from './harness.mjs';

const assert = (ok, message) => {
  if (!ok) throw new Error(message);
};

const scenario = (theme) => async ({ page, shot, until, click, fill }) => {
  const set = async (selector, text, enter = true) => {
    await fill(selector, text);
    if (enter) await page.keyboard.press('Enter');
    await page.evaluate(() => document.activeElement?.blur?.());
    await new Promise((r) => setTimeout(r, 50));
  };

  // Switch to Both view so the PCB canvas and Heat toggle are visible.
  await page.evaluate(() => [...document.querySelectorAll('#top .seg button')].find((b) => b.textContent === 'Both')?.click());
  await until(() => document.querySelector('#board canvas.board-canvas'));

  // Open Heat tab.
  await click('#for-heat');
  await until(() => document.querySelector('#tab-heat .heat-table'));

  // Select U1 and set its power to 1 W.
  await page.evaluate(() => [...document.querySelectorAll('#tab-heat .heat-table tbody tr.link')].find((tr) => tr.dataset.ref === 'U1')?.click());
  await until(() => document.querySelector('#tab-heat input[title="U1 power (W)"]'));
  await set('#tab-heat input[title="U1 power (W)"]', '1');
  await until(() => import('/js/core.js').then((c) => c.app.state.bench.heat?.parts?.U1?.power === 1));

  // Run temperature study.
  await page.evaluate(() => [...document.querySelectorAll('#tab-heat button')].find((b) => b.textContent === 'Work out temperatures').click());
  await until(() => import('/js/core.js').then((c) => c.app.heat?.ready === true && !c.app.heat.stale));
  await until(() => document.querySelector('#tab-heat .heat-table tbody tr.link')?.dataset.ref === 'U1');

  const firstRow = await page.$eval('#tab-heat .heat-table tbody tr.link', (tr) => ({
    ref: tr.dataset.ref,
    temp: tr.querySelector('.heat-temp')?.textContent || '',
  }));
  const firstTemp = parseFloat(firstRow.temp.replace('−', '-'));
  assert(firstRow.ref === 'U1', `Expected U1 first, got ${firstRow.ref}`);
  assert(firstTemp > 65, `Expected U1 temperature > 65 °C, got ${firstRow.temp}`);

  // Toggle heat map on PCB and check that canvas pixels change and legend shows two temperatures.
  const canvasPixels = () => page.$eval('#board canvas.board-canvas', (c) => c.toDataURL());
  const beforeMap = await canvasPixels();
  await until(() => !document.querySelector('#board .heat-toggle')?.hidden);
  await click('#board .heat-toggle');
  await until(() => !document.querySelector('#board .heat-scale')?.hidden);
  await new Promise((r) => setTimeout(r, 150));
  const afterMap = await canvasPixels();
  assert(beforeMap !== afterMap, 'Expected heat map toggle to change PCB canvas pixels');

  const legend = await page.$eval('#board .heat-scale', (el) => el.textContent);
  assert(/°C.*°C/.test(legend), `Expected legend with two temperatures, got: ${legend}`);

  await shot(`heat-${theme}`);

  // A change that the heat does not depend on keeps the answer valid. An expression reaches the bench.
  await page.evaluate(() => import('/js/core.js').then((c) => c.editBench((b) => { b.probes = []; })));
  await new Promise((r) => setTimeout(r, 400));
  assert(!/out of date/.test(await page.$eval('#tab-heat', (el) => el.textContent)), 'A change of the probes must not make the heat out of date');
  await set('#tab-heat input[title="U1 limit (°C)"]', '{100+20}');
  await until(() => import('/js/core.js').then((c) => c.app.state.bench.heat?.parts?.U1?.limit === '{100+20}'));

  // Change ambient to 50 °C -> "out of date" appears.
  await set('#tab-heat input[title="Ambient (°C)"]', '50');
  await until(() => /out of date/.test(document.querySelector('#tab-heat')?.textContent || ''));

  // Run again -> U1 is about 23 degrees hotter (27 -> 50).
  await page.evaluate(() => [...document.querySelectorAll('#tab-heat button')].find((b) => b.textContent === 'Work out temperatures').click());
  await until(() => import('/js/core.js').then((c) => c.app.heat?.ready === true && !c.app.heat.stale && c.app.heat.ambient === 50));
  await until(() => !/out of date/.test(document.querySelector('#tab-heat')?.textContent || ''));
  const secondTempText = await page.$eval('#tab-heat .heat-table tbody tr.link .heat-temp', (td) => td.textContent || '');
  const secondTemp = parseFloat(secondTempText.replace('−', '-'));
  const diff = secondTemp - firstTemp;
  assert(diff > 18 && diff < 28, `Expected U1 to be about 23 °C hotter, got ${diff.toFixed(1)} °C (${firstTemp} -> ${secondTemp})`);

  // Network text "5 1m; 10 100m" is stored as pairs.
  if (!await page.$('#tab-heat input[aria-label="U1 network"]')) {
    await page.evaluate(() => [...document.querySelectorAll('#tab-heat .heat-table tbody tr.link')].find((tr) => tr.dataset.ref === 'U1')?.click());
    await until(() => document.querySelector('#tab-heat input[aria-label="U1 network"]'));
  }
  await set('#tab-heat input[aria-label="U1 network"]', '5 1m; 10 100m');
  await until(() => import('/js/core.js').then((c) => {
    const pairs = c.app.state.bench.heat?.parts?.U1?.pairs;
    return Array.isArray(pairs) && pairs.length === 2 && pairs[0][0] === 5 && pairs[0][1] === 0.001 && pairs[1][0] === 10 && pairs[1][1] === 0.1;
  }));

  // Side width of 360 px has no horizontal overflow.
  await page.evaluate(() => document.documentElement.style.setProperty('--side', '360px'));
  await new Promise((r) => setTimeout(r, 100));
  const overflow = await page.evaluate(() => {
    const tabs = document.getElementById('tabs');
    const panel = document.getElementById('tab-heat');
    return {
      tabs: tabs.scrollWidth - tabs.clientWidth,
      panel: panel.scrollWidth - panel.clientWidth,
    };
  });
  assert(overflow.tabs <= 1, `Expected tabs to fit at 360 px, overflow: ${overflow.tabs}px`);
  assert(overflow.panel <= 1, `Expected Heat panel to have no horizontal overflow at 360 px, overflow: ${overflow.panel}px`);
};

await bench('heat light', scenario('light'), { width: 1440, height: 900 });
await bench('heat dark', scenario('dark'), { theme: 'dark', width: 1440, height: 900 });
