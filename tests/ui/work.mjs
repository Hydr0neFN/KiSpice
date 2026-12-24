// End-to-end test for work that overlaps: a redraw while the user types or clicks, a job that starts, ends or stops, old answers.
import { bench } from './harness.mjs';

const assert = (ok, message) => {
  if (!ok) throw new Error(message);
};
const pause = (ms) => new Promise((r) => setTimeout(r, ms));

await bench('work', async ({ page, until, api, click, forgive }) => {
  const core = (fn, ...args) => page.evaluate(new Function('args', `return import('/js/core.js').then((core) => (${fn})(core, ...args))`), args);
  const press = (text) => click(`#tab-tune button::-p-text(${text})`);
  const fill = async (selector, text) => {
    await click(selector);
    await page.$eval(selector, (e) => e.select());
    await page.type(selector, text);
  };

  await core((c) => c.editBench((b) => {
    b.sources.push({ id: 'SIG1', type: 'generator', plus: '/SENSE_IN', minus: '', shape: 'sine', offset: 0.2, amplitude: 0.05, frequency: 100, on: true });
    b.analysis = { type: 'tran', stop: '50m', step: null, start: 0, max_step: null, uic: false };
  }));
  await click('#for-tune');

  // A click counts when the text before it makes a new drawing of the panel. A person holds the button for about 0.1 s.
  await fill('#tab-tune input[aria-label="Measurement to reach"]', 'avg(V(/OUT))');
  const find = await page.waitForSelector('#tab-tune button::-p-text(Find it)');
  await find.scrollIntoView();
  const box = await find.boundingBox();
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await page.mouse.down();
  await pause(300);
  await page.mouse.up();
  await until(() => /avg\(V\(\/OUT\)\) for each/.test(document.querySelector('#tab-tune').textContent) && !document.querySelector('#tab-tune .progress-row'));
  assert(await page.$eval('#tab-tune input[aria-label="Measurement for the tolerances"]', (e) => e.value === 'avg(V(/OUT))'), 'the two boxes of the measurement differ');
  assert(/V$/.test(await page.$eval('#tab-tune input[title="Target"]', (e) => e.value)), 'the target has no unit');

  // A study that runs does not take the focus or the text.
  await fill('#tab-tune input[title="Number of steps"]', '400');
  await page.keyboard.press('Enter');
  await press('Run the sweep');
  await until(() => document.querySelector('#tab-tune .progress-row'));
  await click('#tab-tune input[title="Target"]');
  await page.keyboard.type('3.');
  const before = await page.$eval('#tab-tune .progress-row span', (e) => e.textContent);
  await until((t) => document.querySelector('#tab-tune .progress-row span')?.textContent !== t, before);
  assert(await page.$eval('#tab-tune input[title="Target"]', (e) => e === document.activeElement && e.value.endsWith('3.')), 'the running study took the typed text');

  // Stop ends the job.
  await page.keyboard.press('Escape');
  await click('#tab-tune .progress-row button:not(:disabled)');
  await until(() => !document.querySelector('#tab-tune .progress-row'));
  await until(() => import('/js/core.js').then((c) => ![...c.app.jobs.values()].some((j) => j.status === 'running')));
  assert(!(await page.$('#tab-tune .error-inline')), 'Stop is not an error');

  // Stop right after the start: the line of the study has a button Stop that waits for the name of the job.
  await press('Run the sweep');
  await click('#tab-tune .progress-row button:not(:disabled)');
  await until(() => !document.querySelector('#tab-tune .progress-row'));

  // Two clicks on Remove take one variable away. A new name goes into the formulas.
  for (const n of [1, 2, 3]) {
    await press('Add a variable');
    await until((name) => document.querySelector(`#tab-tune button[title="Remove ${name}"]`), `K${n}`);
  }
  await page.$eval('#tab-tune button[title="Remove K1"]', (b) => { b.click(); b.click(); });
  await until(() => !document.querySelector('#tab-tune button[title="Remove K1"]'));
  await pause(300);
  assert((await api('GET', '/api/state')).bench.vars.map((v) => v.name).join() === 'K2,K3', 'two clicks removed two variables');
  await core((c) => c.setValue('PSU1.volts', '{12*K2}'));
  await fill('#tab-tune input[aria-label="Name of the variable K2"]', 'GAIN');
  await page.keyboard.press('Enter');
  await page.evaluate(() => document.activeElement.blur());
  await until(() => document.querySelector('#tab-tune button[title="Remove GAIN"]'));
  const renamed = (await api('GET', '/api/state')).bench;
  assert(renamed.sources[0].volts === '{12*GAIN}', `the formula kept the old name: ${renamed.sources[0].volts}`);
  assert(!(await page.$('#tab-tune .error-inline')), 'the new name gave an error');

  // An answer that comes late does not bring an old state back.
  const old = await core(async (c) => {
    const real = window.fetch;
    let held = true;
    window.fetch = async (...args) => {
      const answer = await real(...args);
      if (held && String(args[0]).includes('/api/state')) {
        held = false;
        await new Promise((r) => setTimeout(r, 600));
      }
      return answer;
    };
    const late = c.readState();
    await new Promise((r) => setTimeout(r, 200));
    await c.editBench((b) => { b.temperature = 55; });
    await late;
    window.fetch = real;
    return c.app.state.bench.temperature;
  });
  assert(old === 55, `a late answer brought ${old} degC back`);

  // A job that runs is there again after a new load of the page.
  await core((c) => { c.api('POST', '/api/sweep', { path: 'R4', low: 1e4, high: 1e5, count: 400 }); });
  await pause(200);
  await page.reload();
  await until(() => document.body.dataset.ready === 'true');
  assert(await core((c) => [...c.app.jobs.values()].some((j) => j.status === 'running')), 'the running job is not shown after a reload');
  await core((c) => Promise.all([...c.app.jobs.keys()].map((id) => c.stopJob(id))));

  // Names and numbers.
  const texts = await core((c) => [c.netLabel('/OUT'), c.netLabel('Net-(U2A--)'), c.netLabel('Net-(D1-K)'), c.fmtVolts(-1e-8), c.fmtVolts(null, 4, false, 'floating')]);
  assert(JSON.stringify(texts) === JSON.stringify(['OUT', 'U2A (−)', 'D1 (K)', '0\u00a0V', 'floating']), `names and numbers: ${JSON.stringify(texts)}`);

  // The menu of a signal net offers the generator first, the menu of a supply net the supply.
  for (const [net, first] of [['/SENSE_IN', /generator/i], ['/VIN', /supply/i]]) {
    await core((c, n) => c.netMenu(n, 300, 300), net);
    const names = await page.$$eval('.menu button', (all) => all.map((b) => b.textContent));
    assert(first.test(names.find((n) => /attach/i.test(n)) || ''), `first entry for ${net}: ${names.join(' | ')}`);
    await page.keyboard.press('Escape');
  }
  forgive();
});
