// End-to-end test for the "How far can it go" group in the Heat tab.
import { bench } from './harness.mjs';

const assert = (ok, message) => {
  if (!ok) throw new Error(message);
};

const runAmbient = async ({ page, shot, until, click }) => {
  await click('#for-heat');
  await until(() => [...document.querySelectorAll('#tab-heat > .group h3')].some((h) => h.textContent === 'How far can it go'));

  // Start the search for the ambient temperature.
  await page.evaluate(() => {
    const group = [...document.querySelectorAll('#tab-heat > .group')]
      .find((g) => g.querySelector('h3')?.textContent === 'How far can it go');
    [...group.querySelectorAll('button')].find((b) => b.textContent === 'Find the limit')?.click();
  });

  await until(() => {
    const group = [...document.querySelectorAll('#tab-heat > .group')]
      .find((g) => g.querySelector('h3')?.textContent === 'How far can it go');
    return Boolean(group?.querySelector('.heat-summary strong')?.textContent);
  });

  const summary = await page.evaluate(() => {
    const group = [...document.querySelectorAll('#tab-heat > .group')]
      .find((g) => g.querySelector('h3')?.textContent === 'How far can it go');
    return {
      sentence: group?.querySelector('.heat-summary strong')?.textContent || '',
      notes: [...(group?.querySelectorAll('.heat-notes .note') || [])].map((n) => n.textContent || ''),
      rows: group?.querySelectorAll('.heat-table tbody tr').length || 0,
    };
  });

  assert(summary.sentence.includes('ambient'), `Expected summary sentence to mention ambient, got: ${summary.sentence}`);
  assert(summary.notes.some((n) => /one direction/i.test(n)), `Expected assumption note, got: ${JSON.stringify(summary.notes)}`);
  assert(summary.rows > 0, 'Expected at least one trial row in the reach table');
  // H6: typing an unknown name refuses immediately without launching a job.
  await page.evaluate(() => {
    const input = document.querySelector('#tab-heat input[aria-label="Value to push to its limit"]');
    input.value = 'NOPE';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    const group = [...document.querySelectorAll('#tab-heat > .group')]
      .find((g) => g.querySelector('h3')?.textContent === 'How far can it go');
    [...group.querySelectorAll('button')].find((b) => b.textContent === 'Find the limit')?.click();
  });
  await until(() => {
    const group = [...document.querySelectorAll('#tab-heat > .group')]
      .find((g) => g.querySelector('h3')?.textContent === 'How far can it go');
    return /Unknown name 'NOPE'/.test(group?.querySelector('.error-inline')?.textContent || '');
  });
  await page.evaluate(() => {
    const input = document.querySelector('#tab-heat input[aria-label="Value to push to its limit"]');
    input.value = 'Ambient temperature';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.blur();
  });
  await shot('reach-ambient');

  // A change of the bench makes the result out of date, also when the tab stays open.
  const marked = () => {
    const group = [...document.querySelectorAll('#tab-heat > .group')]
      .find((g) => g.querySelector('h3')?.textContent === 'How far can it go');
    return [...group.querySelectorAll('.heat-summary .badge')].some((b) => b.textContent === 'out of date');
  };
  assert(!(await page.evaluate(marked)), 'A new result must not be out of date');
  await page.evaluate(() => import('/js/core.js').then((c) => c.editBench((b) => { b.heat = { ...b.heat, ambient: 31 }; })));
  await until(marked);

  // Cancel a running search: click Find the limit, then Stop once enabled.
  await page.evaluate(() => {
    const group = [...document.querySelectorAll('#tab-heat > .group')]
      .find((g) => g.querySelector('h3')?.textContent === 'How far can it go');
    [...group.querySelectorAll('button')].find((b) => b.textContent === 'Find the limit')?.click();
  });
  await until(() => {
    const group = [...document.querySelectorAll('#tab-heat > .group')]
      .find((g) => g.querySelector('h3')?.textContent === 'How far can it go');
    const stop = group?.querySelector('.progress-row button');
    return stop && !stop.disabled;
  });
  await page.evaluate(() => {
    const group = [...document.querySelectorAll('#tab-heat > .group')]
      .find((g) => g.querySelector('h3')?.textContent === 'How far can it go');
    group?.querySelector('.progress-row button')?.click();
  });
  await until(() => {
    const group = [...document.querySelectorAll('#tab-heat > .group')]
      .find((g) => g.querySelector('h3')?.textContent === 'How far can it go');
    const btn = [...(group?.querySelectorAll('button') || [])].find((b) => b.textContent === 'Find the limit');
    return btn && !btn.disabled && !group?.querySelector('.progress-row');
  });
};

const incompleteAnswer = async ({ page, until, click }) => {
  await page.evaluate(() => {
    const orig = window.fetch;
    window.fetch = async (url, opts) => {
      if (typeof url === 'string' && url.includes('/api/heat/reach') && (!opts || !opts.method || opts.method === 'GET')) {
        return new Response(JSON.stringify({
          ready: true,
          stale: false,
          what: 'ambient',
          unit: 'degC',
          start: 25,
          value: 95,
          first_bad: 96,
          good: true,
          complete: false,
          end: 'border',
          stopped: false,
          limits_by: { ref: 'U1', temperature: 126, limit: 125, typical: false },
          trials: [{ value: 95, state: 'settled', worst: 'U1', temperature: 125, limit: 125, typical: false }],
          summary: 'Not complete: All parts stay below their limits up to 95 degC ambient. U1 is the first at its limit (125 degC).',
          notes: ['Assumption: more is always worse in one direction.', 'Not complete: blind parts: Q1.'],
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return orig(url, opts);
    };
  });

  await click('#for-heat');
  await until(() => {
    const group = [...document.querySelectorAll('#tab-heat > .group')]
      .find((g) => g.querySelector('h3')?.textContent === 'How far can it go');
    return group?.querySelector('.heat-summary strong')?.textContent?.startsWith('Not complete:');
  });

  const shown = await page.evaluate(() => {
    const group = [...document.querySelectorAll('#tab-heat > .group')]
      .find((g) => g.querySelector('h3')?.textContent === 'How far can it go');
    return {
      sentence: group?.querySelector('.heat-summary strong')?.textContent || '',
      notes: [...(group?.querySelectorAll('.heat-notes .note') || [])].map((n) => n.textContent || ''),
    };
  });
  assert(shown.sentence.startsWith('Not complete:'), `Expected Not complete sentence, got: ${shown.sentence}`);
  assert(shown.notes.some((n) => n.includes('Q1')), `Expected notes to name Q1, got: ${JSON.stringify(shown.notes)}`);
};

// The line above the table names the state of a board only when the board did not settle.
const compareStates = async ({ page, until, click }) => {
  await page.evaluateOnNewDocument(() => {
    const orig = window.fetch;
    window.fetch = async (url, opts) => {
      if (typeof url === 'string' && url.includes('/api/heat/compare') && (!opts || !opts.method || opts.method === 'GET')) {
        return new Response(JSON.stringify({
          ready: true, stale: false, label_a: 'before', label_b: 'now', state_a: 'not settled', state_b: 'settled', hottest_a: null, hottest_b: null,
          copper_loss_a: null, copper_loss_b: null, copper_state_a: null, copper_state_b: null, unknown: [], blind: [], notes: [], rows: [],
          doubts: ['the circuit did not settle in the run'], low: null, high: null, map_a: null, map_b: null,
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return orig(url, opts);
    };
  });
  await page.reload(); // the page reads the comparison once, at its start
  await until(() => document.querySelector('#for-heat'));
  await click('#for-heat');
  await until(() => document.querySelector('#tab-heat .heat-compare-group .heat-summary strong'));
  const line = await page.$eval('#tab-heat .heat-compare-group .heat-summary', (el) => [...el.children].map((c) => c.textContent).join(' | '));
  assert(line === 'before (not settled) vs now | not complete', `Unexpected line above the comparison: ${line}`);
};

await bench('reach ambient and cancel', runAmbient, { width: 1440, height: 900 });
await bench('reach incomplete', incompleteAnswer, { width: 1440, height: 900 });
await bench('compare states', compareStates, { width: 1440, height: 900 });
