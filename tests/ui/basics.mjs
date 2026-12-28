// Regression tests for the basics of the page: F1, F3, F4, F5, F6, F12, F13, M2, M5, H1, H2, H5, H7.
import { bench } from './harness.mjs';

const assert = (ok, message) => {
  if (!ok) throw new Error(message);
};

const tuneTarget = async ({ page, until, api, click, fill, forgive }) => {
  await page.evaluate(() => import('/js/core.js').then((c) => c.editBench((b) => {
    b.analysis = { type: 'ac', source: 'SIG1', start: 10, stop: '100k', points: 20 };
  })));
  await click('#plot-toggle');
  await click('#for-tune');
  await fill('#tab-tune input[aria-label="Value to find"]', 'C5');
  await click('.picker-list [role="option"] ::-p-text(C5)');

  const measure = '#tab-tune input[aria-label="Measurement to reach"]';
  const target = '#tab-tune input[aria-label="Target"]';
  const find = '#tab-tune button::-p-text(Find it)';
  const posts = [];
  const isSolve = (req) => req.method() === 'POST' && new URL(req.url()).pathname === '/api/solve';
  const countSolve = (req) => { if (isSolve(req)) posts.push(JSON.parse(req.postData())); };
  page.on('request', countSolve);

  for (const delayed of [false, true]) {
    if (delayed) {
      await fill(measure, 'max(V(/OUT))');
      await page.evaluate(() => document.activeElement.blur());
      await until((sel) => document.querySelector(sel)?.value.endsWith('V'), target);
      await fill(target, '2');
      await page.keyboard.press('Enter');
      await page.evaluate(() => {
        const real = window.fetch;
        const held = new Promise((resolve) => {
          window.releaseExplain = () => { window.fetch = real; resolve(); };
        });
        window.fetch = async (url, opts) => {
          const answer = await real(url, opts);
          if (url.startsWith('/api/explain?expr=bw(')) await held;
          return answer;
        };
      });
    }
    await fill(measure, 'bw(V(/OUT))');
    await fill(target, '1 kHz'); // Clicking Is commits So that. Do not wait for a redraw.
    await page.keyboard.press('Enter');
    const count = posts.length;
    const reply = page.waitForResponse((r) => isSolve(r.request()));
    await click(find);
    if (delayed) {
      await new Promise((r) => setTimeout(r, 250)); // Keep the reply held through a redraw check.
      assert(await page.$eval(target, (e) => e.value === '1 kHz' && !e.hasAttribute('aria-invalid')), 'Pending explanation lost the Target draft');
      assert(posts.length === count, 'Find it ran before the measurement unit was known');
      await page.evaluate(() => window.releaseExplain());
    }
    const { id } = await (await reply).json();
    assert(posts.length === count + 1 && posts.at(-1).path === 'C5' && posts.at(-1).target === 1000, `Wrong solve request: ${JSON.stringify(posts.at(-1))}`);
    await until((sel) => document.querySelector(sel)?.value.replace('\u00a0', ' ') === '1 kHz'
      && [...document.querySelectorAll('#tab-tune .chart-name')].some((el) => el.textContent === 'bw(V(/OUT)) for each C5. Dashed: the target.')
      && !document.querySelector('#tab-tune .progress-row'), target);
    const job = await api('GET', `/api/jobs/${id}`);
    assert(job.result?.target === 1000, `Wrong solve result target: ${job.result?.target}`);
  }

  await fill(target, '1 V');
  await page.keyboard.press('Enter');
  await click(find);
  await until((sel) => {
    const el = document.querySelector(sel);
    const error = document.getElementById(el?.getAttribute('aria-describedby') || '');
    return document.activeElement === el && el?.getAttribute('aria-invalid') === 'true'
      && error?.textContent === '1 V is a voltage. This box needs Hz.';
  }, target);
  assert(posts.length === 2, 'Find it submitted a solve with an invalid Target');

  // Review 3: delayed Tab from Target to Find it preserves the draft across redraws.
  await fill(measure, 'max(V(/OUT))');
  await page.evaluate(() => document.activeElement.blur());
  await until((sel) => document.querySelector(sel)?.value.endsWith('V'), target);
  await fill(target, '2');
  await page.keyboard.press('Enter');
  await page.evaluate(() => {
    const real = window.fetch;
    const held = new Promise((resolve) => {
      window.releaseExplain = () => { window.fetch = real; resolve(); };
    });
    window.fetch = async (url, opts) => {
      const answer = await real(url, opts);
      if (url.startsWith('/api/explain?expr=bw(')) await held;
      return answer;
    };
  });
  await fill(measure, 'bw(V(/OUT))');
  await fill(target, '1 kHz');
  await page.keyboard.press('Enter');
  await page.keyboard.press('Tab');
  await until(() => document.activeElement?.textContent?.trim() === 'Find it');
  await new Promise((r) => setTimeout(r, 350));
  assert(await page.$eval(target, (e) => e.value === '1 kHz'), 'Tab to Find it lost the pending Target draft');
  const beforeTabSolve = posts.length;
  const tabReply = page.waitForResponse((r) => isSolve(r.request()));
  await page.evaluate(() => window.releaseExplain());
  await page.keyboard.press('Enter');
  await tabReply;
  assert(posts.length === beforeTabSolve + 1 && posts.at(-1).target === 1000, `Delayed Tab-then-Enter wrong target: ${JSON.stringify(posts.at(-1))}`);
  await until(() => !document.querySelector('#tab-tune .progress-row'));

  // Review 6: direct click on Find it with invalid Target (no preceding Enter) returns focus to Target.
  const beforeDirect = posts.length;
  await fill(target, '1 V');
  await click(find);
  await until((sel) => {
    const el = document.querySelector(sel);
    const error = document.getElementById(el?.getAttribute('aria-describedby') || '');
    return document.activeElement === el && el?.getAttribute('aria-invalid') === 'true'
      && error?.textContent === '1 V is a voltage. This box needs Hz.';
  }, target);
  assert(posts.length === beforeDirect, 'Direct click on Find it submitted a solve with an invalid Target');
  await page.keyboard.press('Escape');

  // Review 5: delayed same-unit (V to V) measurement change restores unit without clicking Find it.
  await fill(measure, 'max(V(/OUT))');
  await page.evaluate(() => document.activeElement.blur());
  await until((sel) => document.querySelector(sel)?.value.endsWith('V'), target);
  await fill(target, '2');
  await page.keyboard.press('Enter');
  await page.evaluate(() => document.activeElement.blur());
  await until((sel) => document.querySelector(sel)?.value.replace('\u00a0', ' ') === '2 V', target);
  await page.evaluate(() => {
    const real = window.fetch;
    const held = new Promise((resolve) => {
      window.releaseExplain = () => { window.fetch = real; resolve(); };
    });
    window.fetch = async (url, opts) => {
      const answer = await real(url, opts);
      if (url.startsWith('/api/explain?expr=avg(')) await held;
      return answer;
    };
  });
  await fill(measure, 'avg(V(/OUT))');
  await click('#tab-tune h3::-p-text(Find a value)');
  await until((sel) => document.querySelector(sel)?.value === '2', target);
  await page.evaluate(() => window.releaseExplain());
  await until((sel) => document.querySelector(sel)?.value.replace('\u00a0', ' ') === '2 V', target);

  // Review 4: switching bench analysis invalidates the old unit and rejects old-unit text.
  await page.evaluate(() => import('/js/core.js').then((c) => c.editBench((b) => {
    b.analysis = { type: 'tran', stop: '5m' };
  })));
  await fill(measure, 'xmax(V(/OUT))');
  await page.evaluate(() => document.activeElement.blur());
  await until((sel) => document.querySelector(sel)?.value.endsWith('s'), target);
  await page.evaluate(() => import('/js/core.js').then((c) => c.editBench((b) => {
    b.analysis = { type: 'ac', source: 'SIG1', start: 10, stop: '100k', points: 20 };
  })));
  await until((sel) => document.querySelector(sel)?.value.endsWith('Hz'), target);
  await fill(target, '1 ms');
  await page.keyboard.press('Enter');
  await until((sel) => {
    const el = document.querySelector(sel);
    const error = document.getElementById(el?.getAttribute('aria-describedby') || '');
    return el?.getAttribute('aria-invalid') === 'true' && error?.textContent === '1 ms is a time. This box needs Hz.';
  }, target);
  await fill(target, '1 kHz');
  await page.keyboard.press('Enter');
  await page.evaluate(() => document.activeElement.blur());
  await until((sel) => !document.querySelector(sel)?.hasAttribute('aria-invalid') && document.querySelector(sel)?.value.endsWith('Hz'), target);
  const beforeSwitch = posts.length;
  await page.evaluate(() => import('/js/core.js').then((c) => c.editBench((b) => {
    b.analysis = { type: 'tran', stop: '5m' };
  })));
  await until((sel) => document.querySelector(sel)?.value.endsWith('s'), target);
  await click(find);
  await until((sel) => {
    const el = document.querySelector(sel);
    const error = document.getElementById(el?.getAttribute('aria-describedby') || '');
    return el?.getAttribute('aria-invalid') === 'true' && error?.textContent === '1 kHz is a frequency. This box needs s.';
  }, target);
  assert(posts.length === beforeSwitch, 'Find it submitted Target accepted under the old analysis unit');

  // A measurement that KiSpice cannot read: Find it gives the reason, not only a red border.
  await page.keyboard.press('Escape');
  await fill(measure, 'nosuch(V(/OUT))');
  await click(find);
  await until(() => [...document.querySelectorAll('#tab-tune .group')].some((g) => g.querySelector('h3')?.textContent === 'Find a value' && /nosuch/.test(g.querySelector('.error-inline')?.textContent || '')));
  assert(posts.length === beforeSwitch, 'Find it submitted an invalid measurement');
  forgive(/4\d\d|Failed to load resource/);

  page.off('request', countSolve);
};

const scenario = async ({ page, shot, until, api, click, fill, forgive }) => {
  const core = (fn, ...args) => page.evaluate(new Function('args', `return import('/js/core.js').then((core) => (${fn})(core, ...args))`), args);

  await until(() => document.querySelector('#top .project')?.textContent === 'sensor-board');
  await until(() => document.querySelector('#tab-power .entry[data-id="PSU1"]'));

  // ---- F12: fresh project without a bench file ----
  await until(() => /current not computed/.test(document.querySelector('#tab-power .entry[data-id="PSU1"] .entry-read')?.textContent || ''));
  const psuText = await page.$eval('#tab-power .entry[data-id="PSU1"] .entry-read', (e) => e.textContent);
  assert(/12\s*V, current not computed \(check floating nets\)/.test(psuText), `PSU1 text: ${psuText}`);
  assert(!/unknown current/.test(psuText), `PSU1 still says unknown current: ${psuText}`);
  const signalHint = await page.$eval('#tab-power .signal-hint', (e) => ({ hidden: e.hidden, text: e.textContent.trim() }));
  assert(!signalHint.hidden && signalHint.text === 'Inputs without a signal: right-click a net to attach one.', `signal hint: ${JSON.stringify(signalHint)}`);
  await shot('basics-F12');

  // ---- F3 & F13: Help wording and / shortcut ----
  await page.evaluate(() => document.activeElement?.blur?.());
  await page.keyboard.press('?');
  await until(() => document.querySelector('dialog[open] .help'));
  const helpText = await page.$eval('dialog[open] .help', (e) => e.textContent);
  assert(helpText.includes('Open the plot and add a trace.'), `help missing / shortcut: ${helpText}`);
  assert(helpText.includes('Select it and plot it (replaces the last unpinned trace).'), `help click wording: ${helpText}`);
  assert(!/the meter/i.test(helpText) && !/free probe/i.test(helpText), `help keeps old wording: ${helpText}`);
  await shot('basics-F3-F13');
  await page.keyboard.press('Escape');
  await until(() => !document.querySelector('dialog[open]'));

  // / opens the plot and focuses .plot-add
  assert(await page.$eval('#plot', (e) => e.hidden), 'plot should start hidden');
  await page.keyboard.press('/');
  await until(() => !document.querySelector('#plot').hidden && document.activeElement?.classList.contains('plot-add'));

  // / must not fire while typing in a field
  await page.evaluate(() => {
    document.querySelector('#plot').hidden = true;
  });
  await page.click('#tab-power input[title="PSU1 volts"]');
  await page.evaluate(() => {
    const el = document.activeElement;
    el.value = '';
  });
  await page.keyboard.type('5/');
  assert(await page.$eval('#plot', (e) => e.hidden), '/ opened plot while typing in a field');
  assert((await page.$eval('#tab-power input[title="PSU1 volts"]', (e) => e.value)) === '5/', '/ was swallowed while typing');
  await page.keyboard.press('Escape');
  await page.evaluate(() => document.activeElement?.blur?.());

  // ---- F4, M5, H5, H2: number validation ----
  const checks = await core((c) => [
    ['ohm ex', c.numberExamples('ohm'), '4.7k, 100, 1M'],
    ['F ex', c.numberExamples('F'), '100n, 10u'],
    ['s ex', c.numberExamples('s'), '10m, 2u'],
    ['Hz ex', c.numberExamples('Hz'), '1k, 10M'],
    ['degC ex', c.numberExamples('degC'), '25, 85'],
    ['W ex', c.numberExamples('W'), '0.5, 250m'],
    ['V ex', c.numberExamples('V'), '3.3, 500m'],
    ['A ex', c.numberExamples('A'), '20m, 1.5'],
    ['other ex', c.numberExamples(''), '4.7k, 100n, 1M'],
    ['5V in ohm', c.checkNumber('5V', 'ohm').error, '5V is a voltage. This box needs ohm.'],
    ['10F in ohm', c.checkNumber('10F', 'ohm').error, '10F is a capacitance. This box needs ohm.'],
    ['500K in W', c.checkNumber('500K', 'W').error, '500K: write 500k for kilo, or 500 without a letter.'],
    ['500K in degC', c.checkNumber('500K', 'degC').error, '500K: write 500k for kilo, or 500 without a letter.'],
    ['4K7 in ohm', c.checkNumber('4K7', 'ohm').value, 4700],
    ['4K7 in Hz', c.checkNumber('4K7', 'Hz').value, 4700],
    ['4K7 unitless', c.checkNumber('4K7', '').value, 4700],
  ]);
  for (const [label, got, want] of checks) {
    assert(got === want, `${label}: got ${JSON.stringify(got)}, want ${JSON.stringify(want)}`);
  }

  // Toolbar "for" shows floating alert without changing #top height
  await page.select('#analysis select[aria-label="Analysis"]', 'tran');
  const forSel = '#analysis input[aria-label="Length of the run"]';
  await until((sel) => document.querySelector(sel), forSel);
  const topHeightBefore = await page.$eval('#top', (e) => e.getBoundingClientRect().height);
  await fill(forSel, 'abc');
  await page.keyboard.press('Enter');
  await until(() => document.querySelector('.number-error.floating[role="alert"]'));
  const topHeightAfter = await page.$eval('#top', (e) => e.getBoundingClientRect().height);
  assert(Math.abs(topHeightAfter - topHeightBefore) <= 0.5, `toolbar height moved: ${topHeightBefore} -> ${topHeightAfter}`);
  const forInvalid = await page.$eval(forSel, (e) => e.getAttribute('aria-invalid'));
  assert(forInvalid === 'true', `expected aria-invalid="true" on for, got ${forInvalid}`);
  const forErr = await page.$eval('.number-error.floating[role="alert"]', (e) => e.textContent);
  assert(forErr.includes('10m, 2u'), `for error missing s examples: ${forErr}`);
  // ltspice P6: clicking Run with an invalid #analysis input keeps it focused without starting a run.
  const runsBeforeBad = await core((c) => c.app.runs.length);
  await page.click('#run');
  await until(() => document.activeElement?.matches('#analysis input[aria-invalid="true"]'));
  assert((await core((c) => c.app.runs.length)) === runsBeforeBad, 'Run started with invalid analysis input');
  await shot('basics-F4');
  await fill(forSel, '50m');
  await page.keyboard.press('Enter');
  await until(() => !document.querySelector('.number-error.floating[role="alert"]'));
  assert((await page.$eval(forSel, (e) => e.getAttribute('aria-invalid'))) === null, 'aria-invalid not cleared');
  // ltspice P6 without Enter: typing invalid text then clicking Run validates and keeps focus.
  await fill(forSel, 'xyz');
  await page.click('#run');
  await until((sel) => document.querySelector(sel)?.getAttribute('aria-invalid') === 'true', forSel);
  assert(await page.evaluate((sel) => document.activeElement === document.querySelector(sel), forSel), 'invalid for box not refocused without Enter');
  assert((await core((c) => c.app.runs.length)) === runsBeforeBad, 'Run started with invalid analysis input (no Enter)');
  await fill(forSel, '50m');
  await page.keyboard.press('Enter');
  await until(() => !document.querySelector('.number-error.floating[role="alert"]'));

  // Tune R4 box rejects xyz, 5V, -1 with inline role="alert"
  await click('#for-tune');
  await until(() => document.querySelector('#tab-tune .group'));
  await core(async (c) => {
    const r4 = c.app.state.parts.find((p) => p.ref === 'R4');
    const tune = await import('/js/tune.js');
    if (r4?.params[0] && !tune.starred().includes(r4.params[0].path)) tune.toggleStar(r4.params[0].path);
  });
  await until(() => document.querySelector('#tab-tune .tune input.number[aria-label^="R4"]'));
  const r4Sel = '#tab-tune .tune input.number[aria-label^="R4"]';
  for (const [bad, expected] of [['xyz', '4.7k, 100, 1M'], ['5V', '5V is a voltage. This box needs ohm.'], ['-1', 'The value must be 0 or more.']]) {
    await fill(r4Sel, bad);
    await page.keyboard.press('Enter');
    await until((sel, msg) => {
      const el = document.querySelector(sel);
      const err = document.getElementById(el?.getAttribute('aria-describedby') || '');
      return el?.getAttribute('aria-invalid') === 'true' && err?.getAttribute('role') === 'alert' && err.textContent.includes(msg);
    }, r4Sel, expected);
  }
  await page.keyboard.press('Escape');
  await page.evaluate(() => document.activeElement?.blur?.());

  // Heat tab: 500K in Power (W) and abc in Ambient (°C)
  await click('#for-heat');
  await until(() => document.querySelector('#tab-heat input[aria-label="Ambient (°C)"]'));
  await fill('#tab-heat input[aria-label="Ambient (°C)"]', 'abc');
  await page.keyboard.press('Enter');
  await until(() => {
    const el = document.querySelector('#tab-heat input[aria-label="Ambient (°C)"]');
    const err = document.getElementById(el?.getAttribute('aria-describedby') || '');
    return el?.getAttribute('aria-invalid') === 'true' && err?.textContent.includes('25, 85');
  });
  await until(() => [...document.querySelectorAll('#tab-heat .heat-table tbody tr.link')].some((tr) => tr.dataset.ref === 'U1'));
  await page.evaluate(() => [...document.querySelectorAll('#tab-heat .heat-table tbody tr.link')].find((tr) => tr.dataset.ref === 'U1')?.click());
  await until(() => document.querySelector('#tab-heat input[aria-label="U1 power (W)"]'));
  await fill('#tab-heat input[aria-label="U1 power (W)"]', '500K');
  await page.keyboard.press('Enter');
  await until(() => {
    const el = document.querySelector('#tab-heat input[aria-label="U1 power (W)"]');
    const err = document.getElementById(el?.getAttribute('aria-describedby') || '');
    return el?.getAttribute('aria-invalid') === 'true' && err?.textContent.includes('500K: write 500k for kilo, or 500 without a letter.');
  });
  await shot('basics-H2');
  await page.keyboard.press('Escape');
  await page.evaluate(() => document.activeElement?.blur?.());

  // ---- F5 & H7: Checks header wraps, heading not clipped ----
  await click('#for-checks');
  await until(() => document.querySelector('#tab-checks .group > header h3'));
  const checksHead = await page.$eval('#tab-checks .group > header', (header) => {
    const h3 = header.querySelector('h3');
    return {
      flexWrap: getComputedStyle(header).flexWrap,
      clipped: h3.scrollWidth > h3.clientWidth + 1,
      text: h3.textContent,
    };
  });
  assert(checksHead.flexWrap === 'wrap', `Checks header flexWrap: ${checksHead.flexWrap}`);
  assert(!checksHead.clipped, `Checks heading clipped: ${JSON.stringify(checksHead)}`);
  await shot('basics-F5');

  // ---- H1: dialogs stay open on invalid input ----
  await page.evaluate(() => [...document.querySelectorAll('#tab-checks button')].find((b) => b.textContent.includes('Add a temperature limit')).click());
  await until(() => document.querySelector('dialog[open] input[aria-label="Highest temperature (degC)"]'));
  await fill('dialog[open] input[aria-label="Highest temperature (degC)"]', 'abc');
  await page.evaluate(() => [...document.querySelectorAll('dialog[open] footer button')].find((b) => b.textContent === 'Add').click());
  await new Promise((r) => setTimeout(r, 100));
  const heatDlg = await page.evaluate(() => {
    const d = document.querySelector('dialog[open]');
    const input = d?.querySelector('input[aria-label="Highest temperature (degC)"]');
    const err = input ? document.getElementById(input.getAttribute('aria-describedby') || '') : null;
    return {
      open: Boolean(d),
      focused: document.activeElement === input,
      invalid: input?.getAttribute('aria-invalid'),
      err: err?.textContent || '',
    };
  });
  assert(heatDlg.open && heatDlg.focused && heatDlg.invalid === 'true' && heatDlg.err.includes('25, 85'), `temperature limit dialog: ${JSON.stringify(heatDlg)}`);
  await shot('basics-H1');
  await page.keyboard.press('Escape'); // reverts and blurs the focused numberBox
  await page.keyboard.press('Escape'); // closes the dialog
  await until(() => !document.querySelector('dialog[open]'));

  await page.evaluate(() => [...document.querySelectorAll('#tab-checks button')].find((b) => b.textContent.includes('Add a check')).click());
  await until(() => document.querySelector('dialog[open] input[aria-label="Expression"]'));
  await page.evaluate(() => [...document.querySelectorAll('dialog[open] footer button')].find((b) => b.textContent === 'Add').click());
  await new Promise((r) => setTimeout(r, 100));
  const chkDlg = await page.evaluate(() => {
    const d = document.querySelector('dialog[open]');
    const input = d?.querySelector('input[aria-label="Expression"]');
    return { open: Boolean(d), focused: document.activeElement === input, invalid: input?.getAttribute('aria-invalid') };
  });
  assert(chkDlg.open && chkDlg.focused && chkDlg.invalid === 'true', `add check dialog: ${JSON.stringify(chkDlg)}`);
  await page.keyboard.press('Escape');
  await until(() => !document.querySelector('dialog[open]'));

  // ---- M2: toasts sit left of side panel, never cover side panel or plot measurements ----
  await core((c) => c.toast('ok', 'Added logic.ibs.'));
  await until(() => document.querySelector('#toasts .toast'));
  const toastNoPlot = await page.evaluate(() => {
    const t = document.querySelector('#toasts .toast').getBoundingClientRect();
    const side = document.querySelector('#side').getBoundingClientRect();
    return { toastRight: t.right, sideLeft: side.left };
  });
  assert(toastNoPlot.toastRight <= toastNoPlot.sideLeft + 1, `toast covers #side: ${JSON.stringify(toastNoPlot)}`);
  await shot('basics-M2');
  await page.evaluate(() => document.querySelectorAll('#toasts .toast').forEach((t) => t.remove()));

  // ---- F1: signal source + Find a value -> inline Write to the schematic ----
  const st = await api('GET', '/api/state');
  const next = structuredClone(st.bench);
  next.sources.push({
    id: 'SIG1', type: 'generator', plus: '/SENSE_IN', minus: '', on: true, shape: 'sine',
    offset: 0.2, amplitude: 0.05, frequency: 100, phase: 0, duty: 0.5, edge: 0, delay: 0, rout: 50, points: [], file: '',
  });
  next.analysis = { type: 'tran', stop: '50m', step: null, start: 0, max_step: null, uic: false };
  await api('PUT', '/api/bench', { rev: st.rev, bench: next });
  await core(async (c) => {
    await c.readState();
    await c.readOp();
    await c.startRun();
    await c.probe('V(/OUT)', { add: true });
    await c.probe('V(/SENSE_IN)', { add: true });
    await c.probe('I(D3)', { add: true });
  });
  await until(() => document.querySelector('#tab-power .signal-hint')?.hidden === true);

  await click('#for-tune');
  await fill('#tab-tune input[title="Value to find"]', 'R4');
  await until(() => [...document.querySelectorAll('.picker-list [role="option"] span')].some((o) => o.textContent === 'R4'));
  await page.evaluate(() => [...document.querySelectorAll('.picker-list [role="option"]')].find((o) => o.querySelector('span').textContent === 'R4').dispatchEvent(new PointerEvent('pointerdown', { bubbles: true })));
  await fill('#tab-tune input[aria-label="Measurement to reach"]', 'max(V(/OUT))');
  await page.keyboard.press('Enter');
  await fill('#tab-tune input[title="Target"]', '2');
  await page.keyboard.press('Enter');
  await page.evaluate(() => [...document.querySelectorAll('#tab-tune button')].find((b) => b.textContent === 'Find it').click());
  await until(() => [...document.querySelectorAll('#tab-tune .study-result button')].some((b) => /^Use /.test(b.textContent)));
  await page.evaluate(() => [...document.querySelectorAll('#tab-tune .study-result button')].find((b) => /^Use /.test(b.textContent)).click());
  await until(() => document.querySelector('#tab-tune .wb-inline'));
  const wbText = await page.$eval('#tab-tune .wb-inline', (e) => e.textContent);
  assert(/R4 is .+ on the bench\. The schematic still has its old value\./.test(wbText) && wbText.includes('Write to the schematic'), `wb-inline text: ${wbText}`);
  await shot('basics-F1');

  // Inline button uses the shared writeBack dialog
  await page.evaluate(() => document.querySelector('#tab-tune .wb-inline button').click());
  await until(() => document.querySelector('dialog[open]')?.getAttribute('aria-label') === 'Write to the schematic');
  await page.keyboard.press('Escape');
  await until(() => !document.querySelector('dialog[open]'));

  // tuning P6: invalid Target marks the previous .study-result as stale.
  await fill('#tab-tune input[title="Target"]', 'badvalue');
  await page.evaluate(() => [...document.querySelectorAll('#tab-tune button')].find((b) => b.textContent === 'Find it').click());
  await until(() => document.querySelector('#tab-tune .study-result')?.classList.contains('stale'));

  // ---- M2 with plot open ----
  await until(() => !document.querySelector('#plot').hidden);
  await core((c) => c.toast('ok', 'Added logic.ibs.'));
  await until(() => document.querySelector('#toasts .toast'));
  const toastWithPlot = await page.evaluate(() => {
    const t = document.querySelector('#toasts .toast').getBoundingClientRect();
    const plot = document.querySelector('#plot').getBoundingClientRect();
    return { toastBottom: t.bottom, plotTop: plot.top };
  });
  assert(toastWithPlot.toastBottom <= toastWithPlot.plotTop + 1, `toast covers #plot: ${JSON.stringify(toastWithPlot)}`);
  await page.evaluate(() => document.querySelectorAll('#toasts .toast').forEach((t) => t.remove()));

  // ---- F6: 1100 x 700 plot chips readable, error above curves, run button tooltip complete ----
  await page.setViewport({ width: 1100, height: 700, deviceScaleFactor: 2 });
  await until(() => document.querySelectorAll('.plot-chip').length >= 3);
  await new Promise((r) => setTimeout(r, 200));
  const f6 = await page.evaluate(() => {
    const head = document.querySelector('.plot-head').getBoundingClientRect();
    const chips = [...document.querySelectorAll('.plot-chip')].map((c) => {
      const r = c.getBoundingClientRect();
      return { text: c.textContent, clipped: r.right > head.right + 1 || r.left < head.left - 1 };
    });
    const runBtn = document.querySelector('.plot-run-btn');
    return { chips, runTitle: runBtn?.title || '' };
  });
  assert(f6.chips.every((c) => !c.clipped), `clipped plot chips: ${JSON.stringify(f6.chips)}`);
  assert(/Transient/.test(f6.runTitle) && /\d{2}:\d{2}:\d{2}/.test(f6.runTitle), `run button title: ${f6.runTitle}`);

  await page.type('.plot-add', 'V(/NOPE)');
  await page.keyboard.press('Enter');
  await until(() => document.querySelector('.plot-add-error.bad'));
  const errPos = await page.evaluate(() => {
    const err = document.querySelector('.plot-add-error').getBoundingClientRect();
    const canvas = document.querySelector('.plot-canvas').getBoundingClientRect();
    return { errBottom: err.bottom, canvasTop: canvas.top };
  });
  assert(errPos.errBottom <= errPos.canvasTop + 4, `add error covers curves: ${JSON.stringify(errPos)}`);
  await shot('basics-F6');
  forgive();

  // A small laptop (1366 x 768 at 150 %): a long reading does not push the buttons of the meter under the side panel
  await page.setViewport({ width: 911, height: 512, deviceScaleFactor: 1.5 });
  await core((c) => c.select({ kind: 'net', net: '/AMP_OUT' }, 'link'));
  await until(() => document.querySelector('#subject code'));
  const covered = await page.evaluate(() => [...document.querySelectorAll('#meter button')].filter((b) => b.offsetParent).filter((b) => {
    const r = b.getBoundingClientRect();
    return !b.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
  }).map((b) => b.textContent || b.title));
  assert(covered.length === 0, `covered buttons of the meter: ${covered}`);
  await page.setViewport({ width: 1100, height: 700, deviceScaleFactor: 2 });

  // A screen reader hears the end of a run
  await click('#run');
  await until(() => document.querySelector('#said').textContent === 'Run finished.');

  // Narrow viewport toast stays at right: 14px
  await core((c) => c.toast('ok', 'Narrow check.'));
  await until(() => document.querySelector('#toasts .toast'));
  const narrowRight = await page.$eval('#toasts', (e) => getComputedStyle(e).right);
  assert(narrowRight === '14px', `narrow #toasts right: ${narrowRight}`);

  // ---- Remove KiSpice dialog: open, see lists, Cancel (no removal) ----
  await page.evaluate(() => document.activeElement?.blur?.());
  await page.keyboard.press('?');
  await until(() => [...document.querySelectorAll('dialog[open] footer button')].some((b) => b.textContent === 'Remove KiSpice...'));
  await page.evaluate(() => [...document.querySelectorAll('dialog[open] footer button')].find((b) => b.textContent === 'Remove KiSpice...').click());
  await until(() => document.querySelector('dialog[open] .remove-dialog'));
  const removeDlg = await page.$eval('dialog[open] .remove-dialog', (e) => e.textContent);
  assert(removeDlg.includes('What goes') && removeDlg.includes('What stays'), `remove dialog missing lists: ${removeDlg}`);
  await shot('basics-remove');
  const checkedBoxes = await page.$$eval('dialog[open] .remove-dialog input[type="checkbox"]', (els) => els.filter((el) => el.checked).length);
  assert(checkedBoxes === 0, `expected all remove checkboxes unchecked, got ${checkedBoxes}`);
  await page.evaluate(() => [...document.querySelectorAll('dialog[open] footer button')].find((b) => b.textContent === 'Cancel').click());
  await until(() => !document.querySelector('dialog[open]'));

  // ---- CSV file field hint explains first two columns and hold behavior ----
  const stCsv = await api('GET', '/api/state');
  const nextCsv = structuredClone(stCsv.bench);
  const sig = nextCsv.sources.find((s) => s.id === 'SIG1');
  if (sig) sig.shape = 'csv';
  await api('PUT', '/api/bench', { rev: stCsv.rev, bench: nextCsv });
  await core((c) => c.readState());
  await click('#for-power');
  await until(() => document.querySelector('#tab-power input[aria-label="SIG1 CSV file"]'));
  const csvHint = await page.evaluate(() => document.querySelector('#tab-power input[aria-label="SIG1 CSV file"]')?.closest('.field')?.textContent || '');
  assert(csvHint.includes('Reads the first two columns: time, voltage; holds the last value.'), `CSV hint missing: ${csvHint}`);
  const stRestore = await api('GET', '/api/state');
  await api('PUT', '/api/bench', { rev: stRestore.rev, bench: stCsv.bench });
  await core((c) => c.readState());
};

await bench('basics', async (context) => {
  await scenario(context);
  await tuneTarget(context);
}, { keepBench: false });
