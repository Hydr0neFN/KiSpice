// The frame of the page: meter, modes, analysis, run, banner, tabs, menu, dialog, undo.
import { bench } from './harness.mjs';

const equal = (a, b, what) => {
  if (a !== b) throw new Error(`${what}: ${JSON.stringify(a)} is not ${JSON.stringify(b)}`);
};

const scenario = (theme) => async ({ page, shot, until, api, click }) => {
  const text = (selector) => page.$eval(selector, (e) => e.textContent);
  const core = (fn, ...args) => page.evaluate(new Function('args', `return import('/js/core.js').then((core) => (${fn})(core, ...args))`), args);
  await until(() => document.querySelector('#top .project').textContent === 'sensor-board');
  await core((c) => c.select({ kind: 'net', net: '+5V' }));
  equal(await text('#reading'), '4.9999\u00a0V', 'meter');
  equal(await text('#subject code'), 'V(+5V)', 'expression');
  await page.keyboard.press('i');
  await core((c) => c.select({ kind: 'part', ref: 'R1' }));
  equal(await text('#subject code'), 'I(R1)', 'current of a part');
  await page.keyboard.press('v');

  // numbers
  const pairs = [['4k7', 4700], ['100n', 1e-7], ['1M', 1e6], ['1m', 1e-3], ['4.7 kΩ', 4700], ['2R2', 2.2], ['3V3', 3.3], ['1e-6', 1e-6], ['-5 V', -5], ['10uF', 1e-5], ['2,5', 2.5], ['1meg', 1e6], ['50 %', 50], ['13 V/µs', 13]];
  for (const [t, v] of pairs) equal(await core((c, x) => Number(c.parseNumber(x).toPrecision(9)), t), v, `parseNumber ${t}`);
  equal(await core((c) => String(c.parseNumber('abc'))), 'NaN', 'parseNumber abc');
  for (const t of ['1e999', '-1e999', '1e308k']) equal(await core((c, x) => c.checkNumber(x, 'V').error, t), 'This number is too large.', `checkNumber ${t}`);
  const shown = [[4700, 'ohm', '4.7\u00a0kΩ'], [1e-7, 'F', '100\u00a0nF'], [999.96, 'V', '1\u00a0kV'], [0, 'V', '0\u00a0V'], [-12, 'V', '−12\u00a0V'], [27, 'degC', '27\u00a0°C'], [0.5, '', '0.5'], [47000, '', '47k'], [45, 'deg', '45°'], [1.23456e-5, 'A', '12.35\u00a0µA'], [2.5e15, 'ohm', '2500\u00a0TΩ'], [0.5, 'V/us', '0.5\u00a0V/µs']];
  for (const [v, u, t] of shown) equal(await core((c, x, y) => c.fmt(x, y), v, u), t, `fmt ${v}`);

  // the bench: add a generator with the menu of a net, run a transient, undo
  await core((c) => c.netMenu('/SENSE_IN', 300, 200));
  await shot(`frame-menu-${theme}`);
  await page.evaluate(() => [...document.querySelectorAll('.menu button')].find((b) => /generator/.test(b.textContent)).click());
  await until(() => import('/js/core.js').then((c) => c.app.state.bench.sources.length === 2));
  await page.select('#analysis select', 'tran');
  await until(() => document.querySelector('#analysis input.number'));
  await core((c) => c.pick({ kind: 'net', net: '/OUT' }));
  await until(() => import('/js/core.js').then((c) => c.app.runs.length === 1 && c.app.traces.length === 1));
  await core((c) => c.pick({ kind: 'net', net: '/SENSE_IN' }, { shiftKey: true }));
  await until(() => import('/js/core.js').then((c) => c.app.state.bench.probes.join() === 'V(/OUT),V(/SENSE_IN)'));
  await core((c) => c.pick({ kind: 'net', net: '/VIN' }));
  await until(() => import('/js/core.js').then((c) => c.app.state.bench.probes.join() === 'V(/OUT),V(/VIN)'));
  await click('#run');
  await until(() => import('/js/core.js').then((c) => c.app.runs.length === 2));
  equal((await api('GET', '/api/state')).bench.analysis.type, 'tran', 'analysis');
  await shot(`frame-${theme}`);
  // a button of the top bar keeps the focus when the bar is drawn again
  await page.focus('#top [data-key=live]');
  for (const pressed of ['true', 'false']) {
    await page.keyboard.press('Enter');
    await until((p) => document.querySelector('#top [data-key=live]').getAttribute('aria-pressed') === p, pressed);
    equal(await page.evaluate(() => document.activeElement.dataset.key), 'live', 'focus');
  }
  await page.evaluate(() => document.activeElement.blur());
  await page.keyboard.press('?');
  await until(() => document.querySelector('dialog[open]'));
  await shot(`frame-help-${theme}`);
  await page.keyboard.press('Escape');
  await until(() => !document.querySelector('dialog'));
  await page.keyboard.down('Control');
  await page.keyboard.press('z');
  await page.keyboard.up('Control');
  await until(() => import('/js/core.js').then((c) => c.app.state.bench.analysis.type === 'op'));
  for (const key of ['2', '3', '4', '5', '1']) {
    await page.keyboard.press(key);
    await until((n) => document.querySelectorAll('#tabs button')[n - 1].getAttribute('aria-selected') === 'true', Number(key));
  }

  // Space opens the focused row of the parts table and does not start a simulation as well
  await click('#for-parts');
  await until(() => document.querySelector('#tab-parts .part-back, #tab-parts .parts-table'));
  await page.evaluate(() => document.querySelector('#tab-parts .part-back')?.click()); // R1 is still selected
  await until(() => document.querySelector('#tab-parts .parts-table tr[data-ref=R1]'));
  const posts = [];
  page.on('request', (r) => r.method() === 'POST' && posts.push(r.url()));
  await page.focus('#tab-parts .parts-table tr[data-ref=R1]');
  await page.keyboard.press('Space');
  await until(() => document.querySelector('#tab-parts .part-back'));
  await new Promise((r) => setTimeout(r, 300));
  equal(posts.join(), '', 'requests after Space on a row');

  // Space sets a check box and opens a closed box, and does not start a simulation as well
  await page.evaluate(() => document.getElementById('tab-parts').insertAdjacentHTML('afterbegin', '<div id="space-test"><input type="checkbox"><details><summary>Notes</summary>Text</details></div>'));
  for (const [selector, state] of [['input', 'checked'], ['summary', 'open']]) {
    await page.evaluate((s) => document.querySelector(`#space-test ${s}`).focus(), selector);
    await page.keyboard.press('Space');
    equal(await page.evaluate((s) => { const el = document.querySelector(`#space-test ${s}`); return el.checked ?? el.parentElement.open; }, selector), true, `${state} after Space on ${selector}`);
  }
  await new Promise((r) => setTimeout(r, 300));
  equal(posts.join(), '', 'requests after Space on a check box and a closed box');

  // Accuracy "Fast" shows the ripple/losses hint inside Settings of the run
  if (theme === 'light') {
    await click('button[title="More settings of the run"]');
    await until(() => document.querySelector('dialog[open] select'));
    const hiddenBefore = await page.evaluate(() => {
      const p = [...document.querySelectorAll('dialog p.hint')].find((el) => el.textContent.includes('check ripple and losses'));
      return p ? p.hidden : null;
    });
    equal(hiddenBefore, true, 'Fast hint hidden on Normal');
    await page.select('dialog select', 'fast');
    await until(() => {
      const p = [...document.querySelectorAll('dialog p.hint')].find((el) => el.textContent.includes('check ripple and losses'));
      return p && !p.hidden;
    });
    await page.select('dialog select', 'normal');
    await until(() => {
      const p = [...document.querySelectorAll('dialog p.hint')].find((el) => el.textContent.includes('check ripple and losses'));
      return p && p.hidden;
    });
    await click('dialog footer button.primary');
    await until(() => !document.querySelector('dialog'));
  }
};

await bench('frame light', scenario('light'));
await bench('frame dark', scenario('dark'), { theme: 'dark', width: 1180, height: 720 });

await bench('offline run state', async ({ page, until }) => {
  const core = (fn, ...args) => page.evaluate(new Function('args', `return import('/js/core.js').then((core) => (${fn})(core, ...args))`), args);
  await until(() => document.querySelector('#top .project').textContent === 'sensor-board');
  const readBtn = () => page.$eval('#run', (b) => ({ text: b.textContent, disabled: b.disabled, title: b.title }));
  const hiddenBar = () => page.$eval('#progress', (p) => p.hidden);
  const posts = [];
  page.on('request', (r) => r.method() === 'POST' && posts.push(r.url()));

  // Mid-run disconnect: Stop disabled with offline message, bar hidden, job retained.
  await core((c) => {
    const job = { id: 'j1', kind: 'run', title: 'Transient', status: 'running', done: 1, total: 2 };
    c.app.jobs.set('j1', job);
    c.emit('job', job);
  });
  await until(() => !document.querySelector('#progress').hidden && document.querySelector('#run').textContent === 'Stop');
  await core((c) => {
    c.app.online = false;
    c.emit('online', false);
  });
  await until(() => document.querySelector('#run').disabled && document.querySelector('#progress').hidden);
  equal(JSON.stringify(await readBtn()), JSON.stringify({ text: 'Stop', disabled: true, title: 'The connection to KiSpice is lost.' }), 'offline Stop button');
  equal(await hiddenBar(), true, 'progress hidden while offline');
  equal(await core((c) => c.app.jobs.has('j1')), true, 'job kept for reconnection');

  // Reconnect with active job: Stop enabled and bar visible again.
  await core((c) => {
    c.app.online = true;
    c.emit('online', true);
  });
  await until(() => !document.querySelector('#run').disabled && !document.querySelector('#progress').hidden);
  equal((await readBtn()).text, 'Stop', 'reconnected active Stop button');

  // Disconnect with finished job: Run disabled, Space/Ctrl+Enter guarded.
  await core((c) => {
    c.app.jobs.clear();
    c.emit('job', { id: 'j1', kind: 'run', status: 'done' });
    c.app.online = false;
    c.emit('online', false);
  });
  await until(() => document.querySelector('#run').disabled && document.querySelector('#run').textContent === 'Run');
  equal((await readBtn()).title, 'The connection to KiSpice is lost.', 'offline Run title');
  await page.evaluate(() => document.activeElement.blur());
  await page.keyboard.press('Space');
  await page.keyboard.down('Control');
  await page.keyboard.press('Enter');
  await page.keyboard.up('Control');
  await new Promise((r) => setTimeout(r, 200));
  equal(posts.join(), '', 'no run requests while offline');

  // Reconnect with finished job: Run enabled and bar hidden.
  await core((c) => {
    c.app.online = true;
    c.emit('online', true);
  });
  await until(() => !document.querySelector('#run').disabled && document.querySelector('#run').textContent === 'Run');
  equal(await hiddenBar(), true, 'progress hidden after finished reconnect');
});
