// The browser remembers the theme and part values starred in Tune when a project reopens.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { bench, ROOT, serve } from './harness.mjs';

await bench('origin', async ({ page, server, until, click }) => {
  const first = new URL(server.url);
  const theme = () => page.$eval('html', (e) => getComputedStyle(e).colorScheme);
  const initialTheme = await theme();
  const chosenTheme = initialTheme === 'dark' ? 'light' : 'dark';
  await click('button[title="Light or dark"]');
  assert.equal(await theme(), chosenTheme);

  const openR4 = async () => {
    await click('#for-parts');
    await click('#tab-parts tr[data-ref="R4"]');
    await until(() => document.querySelector('#tab-parts .part-head strong')?.textContent === 'R4');
  };
  const star = '#tab-parts .tune[data-path="R4.R"] + .star-btn';
  const pressed = () => page.$eval(star, (e) => e.getAttribute('aria-pressed'));
  const slider = '#tab-tune .tune[data-path="R4.R"] input[type="range"]';
  const hasSlider = async () => Boolean(await page.$(slider));
  await openR4();
  const initialStar = await pressed();
  const chosenStar = initialStar === 'true' ? 'false' : 'true';
  await click(star);
  assert.equal(await pressed(), chosenStar);
  await click('#for-tune');
  assert.equal(await hasSlider(), chosenStar === 'true');

  await page.goto('about:blank');
  const reopened = new URL(await server.restart());
  await page.goto(reopened.href);
  await until(() => document.body.dataset.ready === 'true');
  assert.notEqual(reopened.search, first.search, 'Expected a new server token');
  assert(Number(first.port) >= 17431 && Number(first.port) <= 17440, `Expected a preferred port, got ${first.port}`);
  assert.equal(reopened.origin, first.origin, 'Reopening should use the same origin');
  assert.equal(await theme(), chosenTheme, 'The theme was lost when reopening');
  await openR4();
  assert.equal(await pressed(), chosenStar, 'The star was lost when reopening');
  await click('#for-tune');
  assert.equal(await hasSlider(), chosenStar === 'true', 'The Tune slider does not match the saved star');
}, { theme: null });

await bench('same-origin project switch', async ({ page, server, until, api, forgive }) => {
  // Lose the last event, and hold reconnects until the other tab has set its cookie.
  await page.evaluateOnNewDocument(() => {
    const Stream = window.EventSource;
    window.EventSource = class extends Stream {
      constructor(...args) {
        super(...args);
        this.addEventListener('closed', (event) => event.stopImmediatePropagation());
      }
    };
  });
  await page.reload();
  await until(() => document.body.dataset.ready === 'true');
  const oldRev = await page.evaluate(async () => (await import('/js/core.js')).app.state.rev);
  const origin = new URL(server.url).origin;
  let resume;
  const replaced = new Promise((resolve) => { resume = resolve; });
  await page.setRequestInterception(true);
  page.on('request', async (request) => {
    if (request.resourceType() === 'eventsource') await replaced;
    return request.continue();
  });

  await server.stop();
  const other = await serve(join(ROOT, 'examples/buck-converter'), true);
  try {
    assert.equal(new URL(other.url).origin, origin);
    const fresh = await page.browser().newPage();
    await fresh.goto(other.url);
    await fresh.waitForFunction(() => document.body.dataset.ready === 'true');
    assert((await api('GET', '/api/info')).root.endsWith('buck-converter.kicad_sch'));
    const before = await api('GET', '/api/state');
    assert.equal(before.rev, oldRev, 'The stale edit must not be stopped by the bench revision');
    const path = join(other.folder, 'buck-converter.kispice.json');
    const saved = readFileSync(path, 'utf8');

    const status = await page.evaluate(async () => {
      const { editBench } = await import('/js/core.js');
      try {
        await editBench((bench) => { bench.temperature = 42; });
        return 200;
      } catch (error) {
        return error.status;
      }
    });
    forgive(/^403 PUT \/api\/bench$|^console: Failed to load resource: the server responded with a status of 403(?: \([^)]+\))?$|net::ERR_CONNECTION_RESET$/); // the reset: Windows, where the first server ends at once
    assert.equal(status, 403, 'The stale tab could write to the new project');
    assert.deepEqual((await api('GET', '/api/state')).bench, before.bench);
    assert.equal(readFileSync(path, 'utf8'), saved);

    const missing = await fresh.evaluate(async ({ rev, bench }) => {
      const answer = await fetch('/api/bench', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ rev, bench: { ...bench, temperature: 42 } }),
      });
      return answer.status;
    }, before);
    assert.equal(missing, 403, 'The server accepted a cookie write without a page ID');
    resume();
    await until(() => document.querySelector('#ended h2')?.textContent === 'KiSpice has ended');
    await fresh.close();
  } finally {
    resume();
    await other.stop();
  }
});
