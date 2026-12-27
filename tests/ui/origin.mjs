// The browser remembers the theme and part values starred in Tune when a project reopens.
import assert from 'node:assert/strict';
import { bench } from './harness.mjs';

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
