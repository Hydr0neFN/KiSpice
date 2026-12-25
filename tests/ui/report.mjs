// End-to-end test for the problem report dialog in light and dark themes at 1100 px width.
import { bench } from './harness.mjs';

const assert = (ok, message) => {
  if (!ok) throw new Error(message);
};

const ISSUE_URL = 'https://github.com/Hydr0neFN/KiSpice/issues/new/choose';

const scenario = (theme) => async ({ page, shot, until, click }) => {
  // Open Help dialog with '?' and open the report from it.
  await page.keyboard.press('?');
  await until(() => document.querySelector('dialog[open]'));
  const helpButton = await page.evaluate(() => {
    const btn = [...document.querySelectorAll('dialog[open] button')].find((b) => b.textContent.trim() === 'Report a problem');
    if (!btn) return false;
    btn.click();
    return true;
  });
  assert(helpButton, 'Expected "Report a problem" button in the Help dialog');

  // Wait for report.txt to load and show version lines.
  await until(() => [...document.querySelectorAll('dialog[open] .report-file code')].some((el) => el.textContent === 'report.txt'));
  const reportText = await page.$eval('dialog[open] .report-file pre.log', (el) => el.textContent);
  assert(/KiSpice\s+\S+/.test(reportText), `Expected KiSpice version in report.txt, got:\n${reportText}`);
  assert(/Python\s+\S+/.test(reportText), `Expected Python version in report.txt, got:\n${reportText}`);
  assert(/System\s+\S+/.test(reportText), `Expected System line in report.txt, got:\n${reportText}`);

  // Check options, licence note and issue page link.
  const dialogText = await page.$eval('dialog[open]', (el) => el.textContent);
  assert(dialogText.includes('Add the schematic and the board'), 'Missing files tick box label');
  assert(dialogText.includes('Add model text of part makers'), 'Missing models tick box label');
  assert(/licence of the maker/i.test(dialogText), 'Missing maker licence sentence');

  const link = await page.$eval('dialog[open] a[href]', (a) => ({
    href: a.getAttribute('href'),
    target: a.getAttribute('target'),
    rel: a.getAttribute('rel'),
  }));
  assert(link.href === ISSUE_URL, `Expected exact issue URL ${ISSUE_URL}, got ${link.href}`);
  assert(link.target === '_blank', `Expected target _blank, got ${link.target}`);
  assert(link.rel === 'noopener', `Expected rel noopener, got ${link.rel}`);

  // Tick "Add the schematic and the board" and verify a schematic file appears.
  await click('dialog[open] .report-options label.tick:first-child input[type="checkbox"]');
  await until(() => [...document.querySelectorAll('dialog[open] .report-file code')].some((el) => el.textContent.endsWith('.kicad_sch')));

  // Save zip and verify the server answer is a real zip archive.
  // Read the bytes in the page, as the page itself gets them.
  await page.evaluate(() => {
    const real = window.fetch;
    window.fetch = async (...args) => {
      const answer = await real(...args);
      if (answer.url.includes('/api/report/zip')) {
        window.fetch = real;
        const bytes = new Uint8Array(await answer.clone().arrayBuffer());
        window.zipSeen = { status: answer.status, url: answer.url, type: answer.headers.get('content-type') || '', size: bytes.length, start: [...bytes.slice(0, 4)] };
      }
      return answer;
    };
    [...document.querySelectorAll('dialog[open] button')].find((b) => b.textContent.trim() === 'Save zip')?.click();
  });
  await until(() => window.zipSeen);
  const zip = await page.evaluate(() => window.zipSeen);
  assert(zip.status === 200, `Expected 200 from zip route, got ${zip.status}`);
  assert(zip.url.includes('files=1'), `Expected zip URL to include files=1, got ${zip.url}`);
  assert(zip.type.includes('application/zip'), `Expected application/zip content type, got ${zip.type}`);
  assert(zip.start.join() === '80,75,3,4', `Zip answer does not start with PK\\x03\\x04: ${zip.size} bytes, start ${zip.start}`);

  // Check there is no horizontal overflow in the dialog at 1100 px width.
  const overflow = await page.$eval('dialog[open]', (el) => el.scrollWidth - el.clientWidth);
  assert(overflow <= 1, `Expected report dialog to fit at 1100 px, overflow: ${overflow}px`);

  await shot(`report-${theme}`);

  // A save without a server says so in plain words.
  const gone = await page.evaluate(async () => {
    const real = window.fetch;
    window.fetch = () => Promise.reject(new TypeError('Failed to fetch'));
    [...document.querySelectorAll('dialog[open] button')].find((b) => b.textContent.trim() === 'Save zip').click();
    await new Promise((done) => setTimeout(done, 200));
    window.fetch = real;
    return document.querySelector('dialog[open] [role=status]').textContent;
  });
  assert(gone.includes('KiSpice does not answer'), `Expected a plain message without a server, got: ${gone}`);

  // Close the report dialog.
  await page.keyboard.press('Escape');
  await until(() => !document.querySelector('dialog[open]'));

  // An ApiError with a code gets "Report a problem" in its toast; a normal 400 error does not.
  const checkToasts = await page.evaluate(async () => {
    const core = await import('/js/core.js');
    const plain = new core.ApiError(400, 'Bad input.');
    const fault = new core.ApiError(500, 'KiSpice has a fault (E-123456).', [], { code: 'E-123456' });
    const jobFault = new core.ApiError(422, 'KiSpice has a fault in this step (E-abcdef).');
    core.report(plain);
    core.report(fault);
    const toasts = [...document.querySelectorAll('#toasts .toast')];
    const hasButton = (text) => Boolean(toasts.find((t) => t.dataset.text === text)?.querySelector('button.btn.small'));
    return {
      plainCode: plain.code,
      faultCode: fault.code,
      jobFaultCode: jobFault.code,
      plainHasButton: hasButton('Bad input.'),
      faultHasButton: hasButton('KiSpice has a fault (E-123456).'),
    };
  });
  assert(checkToasts.plainCode === '', `Expected empty code for plain error, got ${checkToasts.plainCode}`);
  assert(checkToasts.faultCode === 'E-123456', `Expected E-123456, got ${checkToasts.faultCode}`);
  assert(checkToasts.jobFaultCode === 'E-abcdef', `Expected E-abcdef, got ${checkToasts.jobFaultCode}`);
  assert(!checkToasts.plainHasButton, 'Plain 400 error must not show Report a problem button');
  assert(checkToasts.faultHasButton, 'Unexpected 500 error must show Report a problem button');

  // Clicking the toast button opens the report dialog again.
  await page.evaluate(() => [...document.querySelectorAll('#toasts .toast button.btn.small')].find((b) => b.textContent === 'Report a problem')?.click());
  await until(() => [...document.querySelectorAll('dialog[open] .report-file code')].some((el) => el.textContent === 'report.txt'));
  await page.keyboard.press('Escape');
  await until(() => !document.querySelector('dialog[open]'));
};

await bench('report light', scenario('light'), { width: 1100, height: 760 });
await bench('report dark', scenario('dark'), { theme: 'dark', width: 1100, height: 760 });
