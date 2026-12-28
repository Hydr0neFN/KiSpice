// Circuit warnings in Checks and their links, plus the Power and Model displays.
import assert from 'node:assert/strict';
import { cpSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { bench, ROOT } from './harness.mjs';

const fixtures = join(ROOT, 'tests', 'fixtures');
const parallel = 'BAT1 and BT1 drive the same nets at different voltages; one can feed the other.';
const powerHint = 'Place the power unit or check its wiring.';
const excluded = 'Excluded from simulation: R25';
const core = (page, fn, ...args) => page.evaluate(new Function('args', `return import('/js/core.js').then((core) => (${fn})(core, ...args))`), args);

function warning(page, text) {
  return page.$$eval('#tab-checks .warn-row', (rows, wanted) => {
    const row = rows.find((r) => r.querySelector('.grow > span')?.textContent === wanted);
    return row ? { style: row.firstElementChild.className, links: [...row.querySelectorAll('.warn-links button')].map((b) => b.textContent.trim()) } : null;
  }, text);
}

await bench('schematic battery', async ({ page, click, until }) => {
  await until(() => import('/js/core.js').then((c) => c.app.op?.ok));
  const initial = await core(page, (c) => ({
    refs: c.app.state.schematic_batteries, sources: c.app.state.bench.sources, suggested: c.app.state.suggested,
    volts: c.app.op.voltages['/VBAT'], codes: c.app.op.preflight.map((r) => r.code),
  }));
  assert.deepEqual(initial.refs, ['BT1']);
  assert.deepEqual(initial.sources, []);
  assert.equal(initial.suggested, 0);
  assert(Math.abs(initial.volts - 2.999994) < 1e-6);
  assert(!initial.codes.includes('no-source') && !initial.codes.includes('parallel-battery'));
  assert(await page.$eval('#banner', (el) => el.hidden), 'a wired battery needs no banner');
  await click('#for-power');
  await until(() => [...document.querySelectorAll('#tab-power .panel-empty')].some((p) => p.textContent === 'The schematic has its own sources: BT1.'));

  await core(page, (c) => c.editBench((b) => b.sources.push({ id: 'BAT1', type: 'battery', plus: 'BT1.1', volts: 3.7, rout: 0.1 })));
  await until(() => import('/js/core.js').then((c) => c.app.op?.supplies?.BAT1 && c.app.op.ok));
  const [volts, amps] = await core(page, (c) => [c.app.op.voltages['/VBAT'], c.app.op.supplies.BAT1.amps]);
  assert(Math.abs(volts - 3.35) < 1e-5);
  assert(Math.abs(amps - 3.5) < 0.001);
  await click('#for-checks');
  await until((text) => [...document.querySelectorAll('#tab-checks .warn-row .grow > span')].some((s) => s.textContent === text), parallel);
  assert.deepEqual(await warning(page, parallel), { style: 'warn', links: ['BT1', 'VBAT', 'GND'] });

  await core(page, (c) => c.editBench((b) => { b.sources[0].on = false; }));
  await until(() => import('/js/core.js').then((c) => c.app.op?.ok && !c.app.op.supplies.BAT1));
  await until((text) => ![...document.querySelectorAll('#tab-checks .warn-row .grow > span')].some((s) => s.textContent === text), parallel);
  await core(page, (c) => c.setPart('BT1', { model: { type: 'open' } }));
  await until(() => !document.querySelector('#banner').hidden && document.querySelector('#banner').textContent.includes('Nothing powers this circuit. Select a net, then use Attach.'));
  await click('#for-power');
  assert.equal(await page.$eval('#tab-power', (el) => el.textContent.includes('The schematic has its own sources:')), false);
}, { project: join(fixtures, 'schematic-battery') });

const tmp = mkdtempSync(join(tmpdir(), 'kispice-circuit-checks-'));
try {
  const fixture = join(fixtures, 'circuit-checks');
  const sch = readFileSync(join(fixture, 'circuit-checks.kicad_sch'), 'utf8');
  const cases = [
    ['missing power unit', sch.replace(/\t\(symbol \(lib_id "Amplifier_Operational:LM324"\) \(at 83\.82 50\.8 0\) \(unit 5\)\n[\s\S]*?\n\t\)\n/, ''), `U1: power pins 4 (V+) and 11 (V-) are not connected. ${powerHint}`],
    ['one unconnected power pin', sch.replace(/\t\(label "GND" \(at 83\.82 58\.42[^\n]*\n/, ''), `U1: power pin 11 (V-) is not connected. ${powerHint}`],
    ['wired power unit and excluded part', sch, ''],
  ];
  for (const [name, schematic, missing] of cases) {
    const project = join(tmp, name);
    cpSync(fixture, project, { recursive: true });
    writeFileSync(join(project, 'circuit-checks.kicad_sch'), schematic);
    writeFileSync(join(project, 'circuit-checks.kispice.json'), JSON.stringify({ sources: [
      { id: 'PSU1', type: 'psu', plus: '/VCC', volts: 12 },
      { id: 'PSU2', type: 'psu', plus: '/IN', volts: 5 },
    ] }));

    await bench(name, async ({ page, click, until }) => {
      await until(() => import('/js/core.js').then((c) => c.app.op?.ok));
      await click('#for-checks');
      if (missing) {
        assert.deepEqual(await warning(page, missing), { style: 'warn', links: ['U1'] });
        return;
      }
      assert.equal(await page.$eval('#tab-checks', (el) => el.textContent.includes('Place the power unit')), false);
      const [out, tap] = await core(page, (c) => [c.app.op.voltages['/OUT'], c.app.op.voltages['/TAP']]);
      assert(Math.abs(out - 5) < 0.01);
      assert(Math.abs(tap - 12) < 0.001);
      assert.deepEqual(await warning(page, excluded), { style: 'hint', links: ['R25'] });
      assert.deepEqual(await warning(page, 'Not fitted: R24'), { style: 'hint', links: ['R24'] });
      const unknown = await page.$eval('#tab-checks', (el) => [...el.querySelectorAll('.warn-row .grow > span')].find((s) => s.textContent.startsWith('U9:')).textContent);
      assert.deepEqual(await warning(page, unknown), { style: 'warn', links: ['U9'] });

      await core(page, (c) => c.openTab('parts', { ref: 'R25' }));
      const model = '#tab-parts .model-section > p.hint';
      await until((sel) => document.querySelector(sel)?.textContent === 'Excluded from simulation.', model);
      await core(page, (c) => c.setPart('R25', { model: { type: 'generic', kind: 'R' } }));
      await until((sel) => document.querySelector(sel)?.textContent === 'Uses an ideal model.', model);
      await until(() => import('/js/core.js').then((c) => Math.abs(c.app.op?.voltages?.['/TAP'] - 6) < 0.001));
      await click('#for-checks');
      await until((text) => !document.querySelector('#tab-checks').textContent.includes(text), excluded);
      assert.deepEqual(await warning(page, 'Not fitted: R24'), { style: 'hint', links: ['R24'] });
      assert.deepEqual(await warning(page, unknown), { style: 'warn', links: ['U9'] });
    }, { project, keepBench: true });
  }
} finally {
  rmSync(tmp, { recursive: true, force: true });
}
