// End-to-end test for the Heat tab and PCB heat map in light and dark themes.
import { truncateSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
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

  // Copper currents switch: Off writes traces: false; On removes the key.
  await page.evaluate(() => [...document.querySelectorAll('#tab-heat [aria-label="Copper currents"] button')].find((b) => b.textContent === 'Off')?.click());
  await until(() => import('/js/core.js').then((c) => c.app.state.bench.heat?.traces === false));
  await page.evaluate(() => [...document.querySelectorAll('#tab-heat [aria-label="Copper currents"] button')].find((b) => b.textContent === 'On')?.click());
  await until(() => import('/js/core.js').then((c) => !Object.prototype.hasOwnProperty.call(c.app.state.bench.heat || {}, 'traces')));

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

  // Check "Where the heat comes from" breakdown in U1 details.
  if (!await page.$('#tab-heat .heat-shares')) {
    await page.evaluate(() => [...document.querySelectorAll('#tab-heat .heat-table tbody tr.link')].find((tr) => tr.dataset.ref === 'U1')?.click());
    await until(() => document.querySelector('#tab-heat .heat-shares'));
  }
  const shareText = await page.$eval('#tab-heat .heat-shares', (el) => el.textContent || '');
  assert(/Where the heat comes from/.test(shareText) && /Self/.test(shareText) && /%/.test(shareText) && /K/.test(shareText), `Unexpected shares section: ${shareText}`);

  // H4: after a run, Parts table comes before Board and notes are collapsed below Parts.
  const orderAfterRun = await page.evaluate(() => [...document.querySelectorAll('#tab-heat > .group h3')].map((el) => el.textContent));
  assert(orderAfterRun.indexOf('Parts') < orderAfterRun.indexOf('Board'), `Expected Parts before Board after run, got ${orderAfterRun}`);
  // Only the notes about the method go into the closed box. An important note and a note that the page does not know stand above the table.
  const boxed = ['No stackup in the file; assumed 35 um copper.', 'Part J1 has no body outline; heat spread over its pads.', '12 nets were left out of the copper heat (below 10 mA RMS on every pin).',
    'Air at 2 m/s: h = 18.1 W/m2K along a flat plate of 60 mm (estimate). A board with parts differs by a factor, tall parts shade others. RthJA and heatsink K/W stay as for still air.',
    'Heat shares were worked out for the 4 hottest parts only (time limit).', 'The power of U1 moved by more than 10 % when the parts got warm. The table shows the last run.'];
  const above = ['3 copper zones are unfilled; press B in the PCB editor to fill.', 'Net /SW was left out of the copper heat: its currents do not add up to zero (no model for U2).', 'No board outline found; using the board bounds.',
    '2 nets were left out of the copper heat: their currents have no defined value (N1, N2).', 'The run has less than 4 periods of the generator, so KiSpice cannot check that the circuit settled. Make the run longer.',
    'Box: the air in the box goes above 200 degC. The numbers here are for 180.0 degC inside, so the parts get hotter.', 'A note of a later version.'];
  const sorted = await page.evaluate((notes) => import('/js/heat_notes.js').then((m) => m.sortNotes(notes)), [...boxed, ...above]);
  assert(JSON.stringify(sorted) === JSON.stringify({ shown: above, boxed }), `Unexpected place of the notes: ${JSON.stringify(sorted)}`);
  const lost = Array.from({ length: 8 }, (_, i) => `Net N${i} was left out of the copper heat: the board has no net of this name. Update the PCB from the schematic.`);
  const many = await page.evaluate((notes) => import('/js/heat_notes.js').then((m) => m.sortNotes(notes)), lost);
  assert(many.boxed.length === 8 && many.shown.join() === '8 nets are not in the copper heat: N0, N1, N2, N3, N4, N5 and 2 more. The notes below the table give the reasons.', `Unexpected line for many nets: ${JSON.stringify(many)}`);

  // H4: inside U1, "Where the heat comes from" appears before the form inputs, and "More" starts closed.
  const detailCheck = await page.evaluate(() => {
    const detail = document.querySelector('#tab-heat .heat-detail');
    const shares = detail?.querySelector('.heat-shares');
    const form = detail?.querySelector(':scope > .panel-form');
    const more = detail?.querySelector('details.heat-part-more');
    return {
      sharesBeforeForm: Boolean(shares && form && (shares.compareDocumentPosition(form) & Node.DOCUMENT_POSITION_FOLLOWING)),
      moreExists: Boolean(more),
      moreClosed: more ? !more.open : false,
      marginText: document.querySelector('#tab-heat .heat-table tbody tr.link .heat-margin')?.textContent || '',
    };
  });
  assert(detailCheck.sharesBeforeForm, 'Expected shares before inputs in U1 details');
  assert(detailCheck.moreExists && detailCheck.moreClosed, 'Expected closed More <details> in U1 details');
  assert(/K/.test(detailCheck.marginText), `Expected Margin in K, got ${detailCheck.marginText}`);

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

  // Network text "5 1m; 10 100m" is stored as pairs (open More <details> first).
  await page.evaluate(() => {
    const more = document.querySelector('#tab-heat details.heat-part-more');
    if (more && !more.open) more.querySelector('summary')?.click();
  });
  await until(() => document.querySelector('#tab-heat details.heat-part-more[open] input[aria-label="U1 network"]'));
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

/** A load of 10 ohm on the board: the switch, the table, the choice of a pad and the currents on the PCB. */
const copper = (theme) => async ({ page, shot, until, click }) => {
  const run = async () => {
    await page.evaluate(() => [...document.querySelectorAll('#tab-heat button')].find((b) => b.textContent === 'Work out temperatures').click());
    await page.waitForFunction(() => import('/js/core.js').then((c) => c.app.heat?.ready === true && !c.app.heat.stale), { timeout: 120000, polling: 50 }); // the GND plane takes long
    await until(() => document.querySelector('#tab-heat .copper-table tbody tr.link'));
  };
  const choose = async (end, pad) => {
    await page.evaluate((e, p) => {
      const field = document.querySelector(`#tab-heat .copper-pads select[data-end="${e}"]`);
      field.value = p;
      field.dispatchEvent(new Event('change', { bubbles: true }));
    }, end, pad);
    await until((e, p) => import('/js/core.js').then((c) => (c.app.state.bench.heat?.pads?.[e] ?? '') === p), end, pad);
  };
  const answer = () => page.evaluate(() => import('/js/core.js').then((c) => c.app.heat.copper));
  const first = (end) => page.$eval(`#tab-heat .copper-pads select[data-end="${end}"]`, (s) => s.options[0].textContent);

  await page.evaluate(() => [...document.querySelectorAll('#top .seg button')].find((b) => b.textContent === 'Both')?.click());
  await until(() => document.querySelector('#board canvas.board-canvas'));
  await page.evaluate(() => import('/js/core.js').then((c) => c.editBench((b) => {
    Object.assign(b.sources[0], { volts: 9, limit: 3 });
    b.loads = [{ id: 'LOAD1', type: 'r', plus: '+5V', minus: 'GND', ohms: 10, on: true }];
    b.analysis = { type: 'op' };
    b.heat = { cell: 1 };
  })));
  await click('#for-heat');
  await until(() => document.querySelector('#tab-heat .heat-table'));
  await run();

  const groups = await page.$$eval('#tab-heat > .group h3', (all) => all.map((e) => e.textContent));
  assert(groups.indexOf('Copper') > groups.indexOf('Parts'), `Expected the group Copper below Parts, got ${groups}`);
  assert(await first('LOAD1+') === 'Automatic (J2.1)', `Expected the automatic pad of the load, got ${await first('LOAD1+')}`);
  assert(await first('PSU1-') === 'Automatic (J1.2)', `Expected the pad beside PSU1+, got ${await first('PSU1-')}`);
  const atJ2 = (await answer()).nets.find((n) => n.net === '+5V');

  // U2 is closer to the regulator than J2: a new pad makes the answer old, and the next one has a smaller drop on +5V.
  await choose('LOAD1+', 'U2.8');
  await until(() => /out of date/.test(document.querySelector('#tab-heat').textContent));
  await run();
  const atU2 = (await answer()).nets.find((n) => n.net === '+5V');
  assert(await first('LOAD1-') === 'Choose a pad', `Expected an open terminal on GND, got ${await first('LOAD1-')}`); // no connector beside LOAD1+
  assert(atU2.drop < atJ2.drop / 2 && atU2.loss < atJ2.loss / 2, `Expected a smaller drop with the load at U2, got ${atJ2.drop} -> ${atU2.drop}`);

  // A click on a net selects it and opens its tracks. The PCB shows the currents with their own scale.
  await page.evaluate(() => document.querySelector('#tab-heat .copper-table tr[data-net="+5V"]').click());
  await until(() => document.querySelector('#tab-heat .copper-detail-row .copper-sub-table'));
  assert(await page.evaluate(() => import('/js/core.js').then((c) => c.app.sel?.kind === 'net' && c.app.sel.net === '+5V')), 'Expected the net +5V to be selected');
  await until(() => !document.querySelector('#board .heat-toggle').hidden);
  await click('#board .heat-toggle');
  await until(() => !document.querySelector('#board .copper-scale').hidden);
  const legend = await page.$eval('#board .copper-scale', (el) => el.textContent);
  assert(/A\/mm².*A\/mm²/.test(legend), `Expected a scale in A/mm², got ${legend}`);
  await shot(`copper-${theme}`);
  await page.evaluate(() => document.documentElement.style.setProperty('--side', '360px'));
  await new Promise((r) => setTimeout(r, 200));
  const wide = await page.$eval('#tab-heat', (el) => el.scrollWidth - el.clientWidth);
  assert(wide <= 1, `Expected no horizontal overflow at 360 px, got ${wide}px`);
  await page.evaluate(() => document.querySelector('#tab-heat .copper-group').scrollIntoView());
  await shot(`copper-narrow-${theme}`);
  const pixels = () => page.$eval('#board canvas.board-canvas', (c) => c.toDataURL());
  const withCopper = await pixels();
  await page.evaluate(() => import('/js/core.js').then((c) => { c.app.heat.copper.nets.forEach((n) => { n.tracks = []; n.vias = []; }); c.app.heat.copper = { ...c.app.heat.copper }; c.emit('heat'); }));
  await until(() => document.querySelector('#board .copper-scale').hidden);
  await new Promise((r) => setTimeout(r, 150));
  assert(await pixels() !== withCopper, 'Expected the tracks with a current on the PCB');

  // The first option gives the pad back to KiSpice. Off removes the group.
  await choose('LOAD1+', '');
  const shown = (end) => page.$eval(`#tab-heat .copper-pads select[data-end="${end}"]`, (s) => s.selectedOptions[0].textContent);
  await until(() => /out of date/.test(document.querySelector('#tab-heat .copper-summary').textContent));
  assert(await shown('LOAD1+') === 'Automatic', `Expected Automatic before the next run, got ${await shown('LOAD1+')}`);
  assert(await page.evaluate(() => import('/js/core.js').then((c) => !('pads' in c.app.state.bench.heat))), 'Expected no empty pads in the bench');

  // A saved pad that is not on the net is shown as such, and the first option removes it.
  await page.evaluate(() => import('/js/core.js').then((c) => c.editBench((b) => { b.heat.pads = { 'LOAD1+': 'Z9.9' }; })));
  await until(() => document.querySelector('#tab-heat .copper-pads select[data-end="LOAD1+"]').value === 'Z9.9');
  assert(await shown('LOAD1+') === 'Z9.9 (not on this net)', `Expected a sign for the wrong pad, got ${await shown('LOAD1+')}`);
  await choose('LOAD1+', '');

  // A saved pad of a whole net has its own row, so that the user can remove a wrong one. Spaces around a pad do not count.
  await page.evaluate(() => import('/js/core.js').then((c) => c.editBench((b) => { b.heat.pads = { GND: 'Z9.9', 'LOAD1+': ' J2.1 ' }; })));
  await until(() => document.querySelector('#tab-heat .copper-pads select[data-net-pad="GND"]')?.value === 'Z9.9');
  assert(await shown('LOAD1+') === 'J2.1', `Expected the pad without spaces, got ${await shown('LOAD1+')}`);
  const rows = await page.$$eval('#tab-heat .copper-pads select[data-net-pad]', (all) => all.map((s) => s.selectedOptions[0].textContent));
  assert(rows.length === 1 && rows[0] === 'Z9.9 (not on this net)', `Expected one row for the net GND with a sign, got ${rows}`);
  await page.select('#tab-heat .copper-pads select[data-net-pad="GND"]', '');
  await until(() => import('/js/core.js').then((c) => !('GND' in (c.app.state.bench.heat?.pads || {}))));
  await until(() => !document.querySelector('#tab-heat .copper-pads select[data-net-pad]'));
  await choose('LOAD1+', '');
  await page.evaluate(() => [...document.querySelectorAll('#tab-heat [aria-label="Copper currents"] button')].find((b) => b.textContent === 'Off').click());
  await until(() => import('/js/core.js').then((c) => c.app.state.bench.heat?.traces === false));
  await page.evaluate(() => [...document.querySelectorAll('#tab-heat button')].find((b) => b.textContent === 'Work out temperatures').click());
  await until(() => import('/js/core.js').then((c) => c.app.heat?.ready === true && !c.app.heat.stale && c.app.heat.copper === null));
  await until(() => !document.querySelector('#tab-heat .copper-group'));
};

/** The group Cooling and the heatsink of a part: the fields write the bench, the result shows the air of the box and the heat of the heatsink. */
const cooling = async ({ page, shot, until, click, fill }) => {
  const set = async (title, text) => {
    await fill(`#tab-heat input[title="${title}"]`, text);
    if (!text) await page.keyboard.press('Backspace');
    await page.keyboard.press('Enter');
    await page.evaluate(() => document.activeElement?.blur?.());
    await new Promise((r) => setTimeout(r, 50));
  };
  const saved = (key, value) => until((k, v) => import('/js/core.js').then((c) => (c.app.state.bench.heat?.[k] ?? null) === v), key, value);
  const savedPart = (key, value) => until((k, v) => import('/js/core.js').then((c) => (c.app.state.bench.heat?.parts?.U1?.[k] ?? null) === v), key, value);
  const side = (name) => page.evaluate((n) => [...document.querySelectorAll('#tab-heat [aria-label="Cold plate side"] button')].find((b) => b.textContent === n).click(), name);
  const run = async () => {
    await page.evaluate(() => [...document.querySelectorAll('#tab-heat button')].find((b) => b.textContent === 'Work out temperatures').click());
    await until(() => import('/js/core.js').then((c) => c.app.heat?.ready === true && !c.app.heat.stale));
  };
  const text = () => page.$eval('#tab-heat', (el) => el.textContent);

  await page.evaluate(() => import('/js/core.js').then((c) => c.editBench((b) => { b.heat = { cell: 1 }; })));
  await click('#for-heat');
  await until(() => document.querySelector('#tab-heat .cooling-group'));
  const groups = await page.$$eval('#tab-heat > .group h3', (all) => all.map((e) => e.textContent));
  assert(groups.indexOf('Cooling') === groups.indexOf('Board') + 1, `Expected the group Cooling after Board, got ${groups}`);
  const fields = await page.$$eval('#tab-heat .cooling-group input', (all) => all.map((i) => `${i.getAttribute('aria-label')}=${i.value}`));
  assert(fields.join() === 'Air speed (m/s)=,Cold plate (°C)=,Box surface (m²)=', `Expected three empty fields, got ${fields}`);

  // The side and h of the plate show only with a plate.
  await set('Cold plate (°C)', '20');
  await saved('plate', 20);
  await until(() => document.querySelector('#tab-heat input[title="Plate h (W/m²K)"]'));
  await side('Top');
  await saved('plate_side', 'top');
  await side('Bottom');
  await saved('plate_side', null);
  await set('Cold plate (°C)', '');
  await saved('plate', null);
  await until(() => !document.querySelector('#tab-heat [aria-label="Cold plate side"]'));

  // Enter clears the air speed error when the value is restored without leaving the field.
  const air = '#tab-heat input[aria-label="Air speed (m/s)"]';
  await fill(air, '2');
  await page.keyboard.press('Enter');
  await saved('air', 2);
  const typeAir = async (value) => {
    await page.$eval(air, (el) => {
      if (document.activeElement !== el) throw new Error('Air speed lost focus');
      el.select();
    });
    await page.keyboard.type(value);
    await page.keyboard.press('Enter');
  };
  await typeAir('-5');
  await until((sel) => {
    const el = document.querySelector(sel);
    const error = document.getElementById(el?.getAttribute('aria-describedby') || '');
    return el?.getAttribute('aria-invalid') === 'true' && error?.textContent === 'The value must be 0 or more.';
  }, air);
  await typeAir('2');
  assert(await page.$eval(air, (el) => document.activeElement === el && el.value === '2'
    && !el.hasAttribute('aria-invalid') && !el.hasAttribute('aria-describedby') && !el.classList.contains('wrong')
    && !el.closest('.cooling-group').querySelector('.number-error')), 'Enter did not clear the air speed error in place');
  await saved('air', 2);
  await set('Box surface (m²)', '0.06');
  await saved('box', 0.06);
  await until(() => document.querySelector('#tab-heat input[title="Box U (W/m²K)"]'));
  await until(() => document.querySelector('#tab-heat .heat-table tbody tr[data-ref="U1"]'));
  await page.evaluate(() => document.querySelector('#tab-heat .heat-table tbody tr[data-ref="U1"]').click());
  await until(() => document.querySelector('#tab-heat details.heat-part-more'));
  await page.evaluate(() => {
    const more = document.querySelector('#tab-heat details.heat-part-more');
    if (more && !more.open) more.querySelector('summary')?.click();
  });
  await until(() => document.querySelector('#tab-heat details.heat-part-more[open] input[title="U1 Heatsink (K/W)"]'));
  await set('U1 power (W)', '1');
  await savedPart('power', 1);
  await set('U1 Heatsink (K/W)', '10');
  await savedPart('sink', 10);

  // The typical RthJC of U1 is to its tab on the board, so this heatsink does nothing yet. The details of the part say so.
  await run();
  await until(() => /The heatsink has no effect\. Its RthJC is to the side on the board\./.test(document.querySelector('#tab-heat .heat-detail')?.textContent || ''));
  await set('U1 RthJC to the top (K/W)', '3');
  await savedPart('jct', 3);

  await run();
  await until(() => /Air in the box: [\d.]+.°C \(estimate\)/.test(document.querySelector('#tab-heat').textContent));
  await until(() => /The heatsink takes [\d.]+.m?W/.test(document.querySelector('#tab-heat .heat-detail')?.textContent || ''));
  const answer = await page.evaluate(() => import('/js/core.js').then((c) => c.app.heat));
  const u1 = answer.parts.find((p) => p.ref === 'U1');
  assert(answer.inside > answer.ambient, `Expected warmer air in the box, got ${answer.inside} at ${answer.ambient}`);
  assert(u1.sink_power > 0.2 && u1.sink_power < 1, `Expected the heatsink to take a part of 1 W, got ${u1.sink_power}`);
  assert(/Sealed box of 0\.06 m2/.test(await text()), 'Expected a note about the box');

  await page.evaluate(() => document.documentElement.style.setProperty('--side', '360px'));
  await new Promise((r) => setTimeout(r, 200));
  const wide = await page.$eval('#tab-heat', (el) => el.scrollWidth - el.clientWidth);
  assert(wide <= 1, `Expected no horizontal overflow at 360 px, got ${wide}px`);
  await page.evaluate(() => document.querySelector('#tab-heat .cooling-group').scrollIntoView());
  await shot('cooling');

  // Empty fields remove the keys, and the box is gone from the next answer.
  await set('Air speed (m/s)', '');
  await saved('air', null);
  await set('Box surface (m²)', '');
  await saved('box', null);
  await set('U1 Heatsink (K/W)', '');
  await savedPart('sink', null);
  await run();
  await until(() => import('/js/core.js').then((c) => c.app.heat.inside === undefined));
  await until(() => !/Air in the box|The heatsink takes/.test(document.querySelector('#tab-heat').textContent));
};

const pcbError = (write, expected) => async ({ page, until, click, server }) => {
  write(join(server.folder, 'sensor-board.kicad_pcb'));
  await click('#for-heat');
  await page.evaluate(() => [...document.querySelectorAll('#tab-heat button')].find((b) => b.textContent === 'Work out temperatures').click());
  await until(() => document.querySelector('#tab-heat .error-inline'));
  const text = await page.$eval('#tab-heat .error-inline', (el) => el.textContent);
  assert(text === expected, `Expected ${JSON.stringify(expected)}, got ${JSON.stringify(text)}`);
};

await bench('heat light', scenario('light'), { width: 1440, height: 900 });
await bench('heat dark', scenario('dark'), { theme: 'dark', width: 1440, height: 900 });
await bench('copper light', copper('light'), { keepBench: true, width: 1440, height: 900 });
await bench('copper dark', copper('dark'), { keepBench: true, theme: 'dark', width: 1440, height: 900 });
await bench('cooling', cooling, { width: 1440, height: 900 });
await bench('heat oversized PCB', pcbError((pcb) => truncateSync(pcb, 64 * 1024 * 1024 + 1),
  'sensor-board.kicad_pcb is larger than 64 MiB.'));
await bench('heat malformed PCB', pcbError((pcb) => writeFileSync(pcb, '(kicad_pcb'),
  'KiSpice cannot read sensor-board.kicad_pcb: incomplete S-expression. Open it in KiCad and save it again.'));
