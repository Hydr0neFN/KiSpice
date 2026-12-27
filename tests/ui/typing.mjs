// A panel that gets an answer of the server while the user is busy in it: the drawing waits, and it comes when the user is ready.
import { bench } from './harness.mjs';

const sleep = (ms) => new Promise((done) => setTimeout(done, ms));

await bench('typing', async ({ page }) => {
  await page.evaluate(async () => {
    const { numberBox, panel, picker } = await import('/js/controls.js');
    const root = document.createElement('div');
    root.style = 'position: fixed; inset: 0; z-index: 9; background: white; display: grid; place-content: start; gap: 20px';
    document.body.append(root);
    const make = (tag, title, more = {}) => Object.assign(document.createElement(tag), { title, ...more });
    const list = () => [{ value: 'a', label: 'Alpha' }, { value: 'b', label: 'Beta' }];
    const T = { draws: 0, seen: [], values: { list: 'a', free: '', number: 10, select: 'x', area: 'one' } };
    const keep = (name) => (value) => { T.values[name] = value; };
    T.panel = panel(root, () => {
      T.draws++;
      const select = make('select', 'select', { onchange: () => { T.values.select = select.value; } });
      select.append(...['x', 'y'].map((text) => make('option', '', { textContent: text, selected: text === T.values.select })));
      const area = make('textarea', 'area', { value: T.values.area, onchange: () => { T.values.area = area.value; } });
      return [
        make('h3', 'head', { textContent: 'Panel' }),
        picker({ value: T.values.list, options: list, title: 'list', onChange: keep('list') }),
        picker({ value: T.values.free, options: list, title: 'free', free: true, onChange: keep('free') }),
        numberBox({ value: T.values.number, unit: 'Hz', title: 'number', onChange: keep('number') }),
        select, area,
        make('button', 'button', { textContent: 'Press', onclick: () => { T.values.clicks = (T.values.clicks || 0) + 1; } }),
        make('button', 'more', { textContent: 'More', ariaExpanded: 'true' }),
      ];
    });
    T.panel.draw();
    window.T = T;
  });
  const at = (title) => `[title="${title}"]`;
  const press = (key) => page.keyboard.press(key);
  const type = (text) => page.keyboard.type(text);
  const option = async (n) => (await page.$$('.picker-list [role=option]'))[n].click();
  const out = () => page.click(at('head'));
  const middle = async (title) => {
    const box = await (await page.$(at(title))).boundingBox();
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  };

  // The next cases run as in a browser that does not know :open.
  const older = async () => { await page.evaluate(() => { CSS.supports = () => false; }); await sleep(100); };

  // name, field, what the user does before the answer, how the user ends it, the value then, the field that keeps the focus
  const cases = [
    ['a list, choice with the mouse', 'list', null, () => option(1), ['list', 'b'], 'list'],
    ['a list, the same choice with Enter', 'list', null, () => press('Enter'), ['list', 'b'], 'list'],
    ['a list, Escape', 'list', null, () => press('Escape'), ['list', 'b'], 'list'],
    ['a filter, Escape', 'list', () => type('Alp'), () => press('Escape'), ['list', 'b'], 'list'],
    ['a filter, Enter', 'list', () => type('Alp'), () => press('Enter'), ['list', 'a'], 'list'],
    ['a free text, Enter', 'free', () => type('OUT'), () => press('Enter'), ['free', 'OUT'], 'free'],
    ['a free text, click elsewhere', 'free', () => type('IN'), out, ['free', 'IN'], null],
    ['a number, Enter', 'number', () => type('20'), () => press('Enter'), ['number', 20], 'number'],
    ['a number, Tab', 'number', () => type('30'), () => press('Tab'), ['number', 30], 'select'],
    ['a number, Escape', 'number', () => type('40'), () => press('Escape'), ['number', 30], null],
    ['a wrong number, Escape', 'number', async () => { await type('abc'); await press('Enter'); }, () => press('Escape'), ['number', 30], null],
    ['a long text, click elsewhere', 'area', () => type(' two'), out, ['area', /two/], null],
    ['a button that is held', null, async () => { await middle('button'); await page.mouse.down(); }, () => page.mouse.up(), ['clicks', 1], 'button'],
    ['a select, the same choice', 'select', null, () => press('Enter'), ['select', 'x'], 'select'],
    ['a select, Escape', 'select', null, () => press('Escape'), ['select', 'x'], 'select'],
    ['a select, another choice', 'select', () => press('ArrowDown'), () => press('Enter'), ['select', 'y'], 'select'],
    ['older browser: a select, the same choice', 'select', older, () => press('Enter'), ['select', 'y'], 'select'],
    ['older browser: a select, Escape', 'select', older, () => press('Escape'), ['select', 'y'], 'select'],
    ['older browser: a select, another choice', 'select', async () => { await older(); await press('ArrowUp'); }, () => press('Enter'), ['select', 'x'], 'select'],
  ];
  const wrong = [];
  for (const [name, field, before, end, [key, value], focus] of cases) {
    if (field) await page.click(at(field));
    await before?.();
    const asked = await page.evaluate(() => { T.panel.later(); return T.draws; });
    await sleep(350);
    const during = await page.evaluate(() => T.draws);
    await end();
    let drawn = true;
    await page.waitForFunction((n) => T.draws > n, { timeout: name.startsWith('older') ? 7000 : 2000 }, during).catch(() => { drawn = false; });
    const now = await page.evaluate((k) => ({ value: T.values[k], focus: document.activeElement.title || null, open: Boolean(document.querySelector('.picker-list')) }), key);
    if (during !== asked) wrong.push(`${name}: the panel drew while the user was busy`);
    if (!drawn) wrong.push(`${name}: the panel did not draw when the user was ready`);
    if (!(value instanceof RegExp ? value.test(now.value) : now.value === value)) wrong.push(`${name}: the value is ${now.value}`);
    if (now.focus !== focus) wrong.push(`${name}: the focus is at ${now.focus}`);
    if (now.open) wrong.push(`${name}: the list opened again`);
    await out();
    await sleep(150);
  }
  // A button that shows more keeps the focus after the click. That is not typing.
  await page.click(at('more'));
  await sleep(50);
  if (!(await page.evaluate(() => { const n = T.draws; T.panel.later(); return T.draws > n; }))) wrong.push('an open button "More" holds the panel');
  if (wrong.length) throw new Error(wrong.join('\n'));
});
