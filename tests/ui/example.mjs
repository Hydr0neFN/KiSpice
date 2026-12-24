// The example opens with its own bench: supply, signal, probes and checks are ready.
import { bench } from './harness.mjs';

const equal = (a, b, what) => {
  if (a !== b) throw new Error(`${what}: ${JSON.stringify(a)} is not ${JSON.stringify(b)}`);
};

const scenario = (theme) => async ({ page, shot, until, click }) => {
  const core = (fn, ...args) => page.evaluate(new Function('args', `return import('/js/core.js').then((core) => (${fn})(core, ...args))`), args);
  equal(await core((c) => c.app.state.bench.sources.map((s) => s.id).join()), 'PSU1,SIG1', 'sources');
  equal(await core((c) => c.app.traces.length), 4, 'traces');
  await click('#run');
  await page.mouse.move(2, 2); // a hover on a button does not belong in the pictures
  await until(() => import('/js/core.js').then((c) => c.app.runs.length === 1));
  await shot(`example-${theme}`);

  // checks: all in range, but they depend on typical models
  await page.keyboard.press('5');
  await page.evaluate(() => [...document.querySelectorAll('button')].find((b) => b.textContent.trim() === 'Run all').click());
  await until(() => import('/js/core.js').then((c) => c.app.checks?.length === 5 && c.app.checks.every((r) => r.status !== 'error' && r.value !== null)));
  equal(await core((c) => c.app.checks.map((r) => r.status).join()), 'unverified,unverified,unverified,unverified,unverified', 'checks');
  await shot(`example-checks-${theme}`);

  // trust one model
  await core((c) => c.openTab('parts', { ref: 'U1' }));
  await page.waitForSelector('.part-head');
  await page.evaluate(() => [...document.querySelectorAll('label.tick')].find((l) => /data sheet/.test(l.textContent)).querySelector('input').click());
  await until(() => import('/js/core.js').then((c) => c.partOf('U1').entry.accept === true));
  await shot(`example-trust-${theme}`);
};

await bench('example light', scenario('light'), { keepBench: true });
await bench('example dark', scenario('dark'), { theme: 'dark', width: 1280, height: 800, keepBench: true });
