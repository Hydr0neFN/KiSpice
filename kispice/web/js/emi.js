// EMI tab: magnetic near-field map from a finished transient.

import {
  api, app, applyEmiData, currentRun, degrees, editBench, fmt, focusBoard, h, hasEmiChange,
  hToDbua, isOld, needBoard, on, panel, parseNumber, readEmi, report, runStudy,
  setEmiLine, setEmiLoop, setEmiMap, setEmiView, setView, fmtDbChange, numberBox,
} from './core.js';
import { sortEmiNotes } from './emi_notes.js';

const running = { row: null, error: '' };
const GAP_PAGE_ROWS = 10;

const DEFAULT_SETTINGS = {
  height: 5,
  side: 'front',
  plane: 'auto',
  frequency: null,
  lines: '',
};

const memStore = new Map();
let draw = () => {};
let later = () => {};
const redrawLater = () => setTimeout(() => later());
let loaded = false;
let boardRequested = false;
let gapsShowAll = false;
let linesError = '';
let refBusy = false;
let refError = '';
let lastCalc = null;

function projectKey() {
  return `kispice.emi.${app.state?.file || app.state?.name || 'default'}`;
}

function readSettings() {
  const key = projectKey();
  let raw = null;
  try {
    raw = localStorage.getItem(key);
  } catch {
    raw = null;
  }
  if (raw) {
    try {
      const parsed = JSON.parse(raw);
      return { ...DEFAULT_SETTINGS, ...parsed };
    } catch { /* ignore broken JSON */ }
  }
  return { ...DEFAULT_SETTINGS, ...(memStore.get(key) || {}) };
}

function saveSettings(patch) {
  const key = projectKey();
  const next = { ...readSettings(), ...patch };
  memStore.set(key, next);
  try {
    localStorage.setItem(key, JSON.stringify(next));
  } catch { /* ignore storage errors */ }
  return next;
}

function parseLinesText(text) {
  const trimmed = String(text || '').trim();
  if (!trimmed) return { values: null, error: '' };
  const parts = trimmed.split(',').map((s) => s.trim()).filter(Boolean);
  if (!parts.length) return { values: null, error: '' };
  const values = [];
  for (const part of parts) {
    const val = parseNumber(part);
    if (!Number.isFinite(val) || val <= 0) {
      return { values: null, error: `Could not read frequency "${part}". Use positive numbers such as 500k, 5M, 30M.` };
    }
    values.push(val);
  }
  return { values, error: '' };
}

function finishedTranRun() {
  const run = currentRun();
  if (!run) return null;
  if (run.analysis?.type !== 'tran') return null;
  if (!Array.isArray(run.steps) || !run.steps.some((s) => s.ok)) return null;
  if (isOld(run)) return null;
  return run;
}

function setCopperPad(end, pad) {
  return editBench((bench) => {
    bench.heat = bench.heat || {};
    bench.heat.pads = bench.heat.pads || {};
    if (!pad) delete bench.heat.pads[end];
    else bench.heat.pads[end] = pad;
    if (!Object.keys(bench.heat.pads).length) delete bench.heat.pads;
    if (!Object.keys(bench.heat).length) delete bench.heat;
  }).catch(report);
}

const fmtDbua = (value) => {
  const db = hToDbua(value);
  if (!Number.isFinite(db)) return 'no data';
  return `${Math.round(db).toString().replace('-', '−')}\u00a0dBµA/m`;
};

const fmtArea = (value) => (typeof value === 'number' && Number.isFinite(value) ? `${Number(value.toPrecision(3))}\u00a0mm²` : '—');

const pad2 = (n) => String(n).padStart(2, '0');

function fmtRefTime(value) {
  if (value === null || value === undefined || value === '') return '';
  const d = typeof value === 'number' ? new Date(value > 1e11 ? value : value * 1000) : new Date(value);
  if (Number.isNaN(d.getTime())) return String(value);
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
}

function sameNumber(a, b) {
  if (a === null || a === undefined) return b === null || b === undefined;
  if (b === null || b === undefined) return false;
  return Math.abs(Number(a) - Number(b)) <= 1e-9 * Math.max(1, Math.abs(Number(b)));
}

/** The answer of the server gives the height with 4 digits. */
const sameHeight = (a, b) => Math.abs(a - b) <= 5.1e-4 * Math.abs(b);

function sameLines(a, b) {
  if (a === null && b === null) return true;
  if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
  const sorted = (list) => [...list].sort((x, y) => x - y);
  const other = sorted(b);
  return sorted(a).every((v, i) => sameNumber(v, other[i]));
}

function settingsChanged(emi, settings) {
  if (!emi?.ready) return false;
  if (typeof emi.height === 'number' && Number.isFinite(emi.height) && !sameHeight(settings.height, emi.height)) return true;
  const formSide = settings.side || 'front';
  if (emi.side && formSide !== emi.side) return true;
  const formPlane = settings.plane || 'auto';
  const known = Boolean(
    lastCalc
    && lastCalc.run === emi.run
    && sameHeight(lastCalc.height, emi.height)
    && lastCalc.side === emi.side,
  );
  if (known) {
    if (formPlane !== lastCalc.plane) return true;
    if (!sameNumber(settings.frequency ?? null, lastCalc.frequency ?? null)) return true;
    const parsed = parseLinesText(settings.lines);
    if (!parsed.error && !sameLines(parsed.values, lastCalc.lines)) return true;
  } else if (formPlane !== 'auto') {
    const shownPlane = emi.plane?.layer ?? null;
    if ((formPlane === 'none' ? null : formPlane) !== shownPlane) return true;
  }
  return false;
}

function resultLine(emi) {
  const bits = [];
  if (typeof emi.frequency === 'number' && Number.isFinite(emi.frequency)) bits.push(fmt(emi.frequency, 'Hz', 3));
  if (typeof emi.periods === 'number' && Number.isFinite(emi.periods)) {
    bits.push(`${emi.periods} ${emi.periods === 1 ? 'period' : 'periods'}`);
  }
  const lead = bits.length ? `${bits.join(', ')}. ` : '';
  if (!emi.plane) return `${lead}No reference plane.`;
  const parts = [`Reference plane ${emi.plane.net || ''} on ${emi.plane.layer || ''}`.trim()];
  if (typeof emi.plane.gap === 'number' && Number.isFinite(emi.plane.gap)) {
    const refLayer = emi.side === 'back' ? 'B.Cu' : 'F.Cu';
    parts.push(`${Number(emi.plane.gap.toPrecision(3))} mm below ${refLayer}`);
  }
  if (typeof emi.plane.share === 'number' && Number.isFinite(emi.plane.share)) {
    const pct = Math.round(emi.plane.share <= 1 ? emi.plane.share * 100 : emi.plane.share);
    parts.push(`covers ${pct}\u00a0% of the board`);
  }
  return `${lead}${parts.join(', ')}.`;
}

function planeOptions(settings) {
  const layers = [];
  const add = (name) => {
    if (name && name !== 'auto' && name !== 'none' && !layers.includes(name)) layers.push(name);
  };
  for (const name of app.board?.layers || []) add(name);
  if (app.emi?.plane?.layer) add(app.emi.plane.layer);
  if (settings.plane && settings.plane !== 'auto' && settings.plane !== 'none') add(settings.plane);
  return [
    ['auto', 'Automatic'],
    ['none', 'None'],
    ...layers.map((l) => [l, l]),
  ];
}

function findChangeLine(emi, line, index) {
  const list = emi?.change && !emi.change.refused ? emi.change.lines : null;
  if (!Array.isArray(list)) return null;
  const exact = list.find((c) => c.harmonic === line.harmonic && Math.abs((c.freq ?? 0) - (line.freq ?? 0)) <= 1e-6 * Math.max(1, line.freq ?? 0));
  if (exact) return exact;
  return list.find((c) => c.harmonic === line.harmonic) || list[index] || null;
}

function findLeftLine(emi, line) {
  const list = emi?.change && !emi.change.refused ? emi.change.left : null;
  if (!Array.isArray(list)) return null;
  const exact = list.find((c) => c.harmonic === line.harmonic && Math.abs((c.freq ?? 0) - (line.freq ?? 0)) <= 1e-6 * Math.max(1, line.freq ?? 0));
  if (exact) return exact;
  return list.find((c) => c.harmonic === line.harmonic) || null;
}

function findChangeLoop(emi, loop, index) {
  const list = emi?.change && !emi.change.refused ? emi.change.loops : null;
  if (!Array.isArray(list)) return null;
  const key = (loop.parts || []).join('\u0000');
  return list.find((c) => (c.parts || []).join('\u0000') === key) || list[index] || null;
}

async function runEmi() {
  const run = finishedTranRun();
  if (!run) return;
  const settings = readSettings();
  const parsed = parseLinesText(settings.lines);
  if (parsed.error) {
    linesError = parsed.error;
    draw();
    return;
  }
  linesError = '';
  const body = {
    run: run.id,
    frequency: settings.frequency ?? null,
    lines: parsed.values,
    plane: settings.plane || 'auto',
    side: settings.side || 'front',
    height: settings.height,
  };
  const wasReady = Boolean(app.emi?.ready);
  const job = await runStudy(running, later, '/api/emi', body);
  if (job) {
    const before = lastCalc;
    try {
      lastCalc = { ...body }; // readEmi draws the panel, so set this first
      await readEmi();
      if (!wasReady && app.emi?.ready) {
        setEmiMap(true);
        if (app.tab === 'emi' && app.view === 'schematic') setView('pcb');
      }
    } catch (error) {
      lastCalc = before;
      report(error);
    }
  }
}

async function setReference(keep) {
  refBusy = true;
  refError = '';
  draw();
  try {
    const data = await api('POST', '/api/emi/reference', { keep });
    applyEmiData(data);
  } catch (error) {
    refError = error.message || String(error);
  } finally {
    refBusy = false;
    later();
  }
}

function renderPadSelect(entry, savedPads, label, firstLabel) {
  const key = entry.end;
  const choices = entry.choices || [];
  const current = Object.prototype.hasOwnProperty.call(savedPads, key) ? String(savedPads[key] ?? '').trim() : '';
  const wrong = current && !choices.includes(current);
  return [
    h('label', null, label),
    h('select', {
      'aria-label': `${key} pad`,
      title: label,
      data: { end: key, net: entry.net || '' },
      onchange: (e) => setCopperPad(key, e.currentTarget.value),
    },
    h('option', { value: '', selected: current === '' }, firstLabel),
    wrong && h('option', { value: current, selected: true }, `${current} (not on this net)`),
    choices.map((pad) => h('option', { value: pad, selected: current === pad }, pad))),
  ];
}

function renderFieldGroup() {
  const emi = app.emi || { ready: false };
  const settings = readSettings();
  const tran = finishedTranRun();

  const sideSeg = h('div', { class: 'seg', role: 'group', 'aria-label': 'Side' },
    [['front', 'Front'], ['back', 'Back']].map(([id, label]) => h('button', {
      type: 'button',
      'aria-pressed': String(settings.side === id),
      onclick: () => {
        saveSettings({ side: id });
        draw();
      },
    }, label)));

  const planeSelect = h('select', {
    'aria-label': 'Reference plane',
    onchange: (e) => {
      saveSettings({ plane: e.currentTarget.value });
      redrawLater();
    },
  }, planeOptions(settings).map(([value, label]) => h('option', { value, selected: settings.plane === value }, label)));

  const linesInput = h('input', {
    type: 'text',
    class: ['code', linesError && 'wrong'],
    value: settings.lines,
    placeholder: 'automatic (e.g. 500k, 5M, 30M)',
    'aria-label': 'Frequencies',
    title: linesError || 'Comma-separated list of frequencies in Hz, such as 500k, 5M, 30M',
    onchange: (e) => {
      const value = e.currentTarget.value;
      saveSettings({ lines: value });
      linesError = parseLinesText(value).error;
      redrawLater();
    },
  });

  const calcBtn = h('button', {
    class: 'btn primary',
    type: 'button',
    disabled: !tran || Boolean(running.row),
    onclick: runEmi,
  }, 'Calculate the field');

  const savedPads = app.state?.bench?.heat?.pads || {};
  const openEntries = emi.ready ? (emi.open || []) : [];
  const padEntries = emi.ready ? (emi.pads || []) : [];
  const openBlock = openEntries.length > 0 && h('div', { class: 'panel-form emi-pads' },
    openEntries.flatMap((entry) => renderPadSelect(entry, savedPads, `Where does ${entry.end} enter the board?`, 'Choose a pad')));
  const padsFolded = padEntries.length > 0 && h('details', { class: 'emi-pads-more' },
    h('summary', null, `Other pads (${padEntries.length})`),
    h('div', { class: 'panel-form emi-pads' },
      padEntries.flatMap((entry) => {
        const firstLabel = entry.named ? 'Automatic' : `Automatic (${entry.pad || ''})`;
        return renderPadSelect(entry, savedPads, `${entry.end} (${entry.net})`, firstLabel);
      })));

  const { shown } = sortEmiNotes(emi.ready ? emi.notes : []);

  return h('div', { class: 'group emi-field-group' },
    h('header', null, h('h3', null, 'Magnetic field')),
    !tran && h('p', { class: 'hint emi-need-tran' }, 'Run a transient first, long enough for the circuit to settle. The map uses its currents.'),
    h('div', { class: 'panel-form' },
      h('label', null, 'Height (mm)'),
      numberBox({
        value: settings.height,
        unit: 'mm',
        showUnit: false,
        title: 'Height (mm)',
        min: 1,
        max: 50,
        digits: 4,
        onChange: (v) => {
          if (typeof v === 'number' && Number.isFinite(v)) {
            saveSettings({ height: v });
            redrawLater();
          }
        },
      }),
      h('label', null, 'Side'),
      sideSeg,
      h('label', null, 'Reference plane'),
      planeSelect,
      h('label', null, 'Switching frequency'),
      numberBox({
        value: settings.frequency,
        unit: 'Hz',
        title: 'Switching frequency',
        empty: 'from the currents',
        min: 1,
        onChange: (v) => {
          saveSettings({ frequency: v });
          redrawLater();
        },
      }),
      h('label', null, 'Frequencies'),
      linesInput),
    linesError && h('p', { class: 'error-inline' }, linesError),
    h('div', { class: 'panel-run' }, calcBtn),
    running.row,
    running.error && h('p', { class: 'error-inline' }, running.error),
    emi.ready && h('div', { class: 'emi-summary' },
      h('strong', null, resultLine(emi)),
      settingsChanged(emi, settings) && h('span', { class: 'badge warn', title: 'Click Calculate the field for a map with the new settings.' }, 'settings changed'),
      emi.stale && h('span', { class: 'badge warn' }, 'out of date'),
      emi.newer_run && h('span', { class: 'badge warn' }, 'older run')),
    emi.ready && shown.length > 0 && h('div', { class: 'emi-notes' }, shown.map((n) => h('p', { class: 'note' }, degrees(n)))),
    openBlock,
    padsFolded);
}

function renderLinesGroup() {
  const emi = app.emi || { ready: false };
  if (!emi.ready) return null;
  const lines = emi.lines || [];
  const showChange = Boolean(emi.change && !emi.change.refused);
  const onlyBefore = showChange && Array.isArray(emi.change.left)
    ? emi.change.left.filter((l) => l.side === 'before' && !lines.some((line) => line.harmonic === l.harmonic))
    : [];

  return h('div', { class: 'group emi-lines-group' },
    h('header', null, h('h3', null, 'Frequencies')),
    h('p', { class: 'hint' }, 'The values are RMS, as a spectrum analyzer shows them.'),
    lines.length
      ? h('table', { class: 'emi-table emi-lines-table' },
        h('thead', null, h('tr', null,
          h('th', null, 'Frequency'),
          h('th', { class: 'num' }, 'Largest field'),
          showChange && h('th', { class: 'num' }, 'Change'))),
        h('tbody', null, lines.map((line, i) => {
          const isRefused = Boolean(line.refused);
          const isSel = !isRefused && app.emiLine === i;
          const changeRow = showChange ? findChangeLine(emi, line, i) : null;
          const leftRow = showChange ? findLeftLine(emi, line) : null;
          if (isRefused) {
            return h('tr', { class: 'emi-refused', data: { index: String(i) } },
              h('td', null, fmt(line.freq, 'Hz', 3)),
              h('td', { colspan: showChange ? '2' : '1', class: 'hint' }, leftRow?.reason || line.refused));
          }
          const delta = changeRow?.change;
          const deltaClass = typeof delta === 'number' && delta < -0.05 ? 'emi-less' : typeof delta === 'number' && delta > 0.05 ? 'emi-more' : '';
          return h('tr', {
            class: ['link', isSel && 'marked'],
            data: { index: String(i) },
            tabindex: '0',
            'aria-selected': String(isSel),
            onclick: () => setEmiLine(i),
            onkeydown: (e) => {
              if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                setEmiLine(i);
              }
            },
          },
          h('td', null, fmt(line.freq, 'Hz', 3)),
          h('td', { class: 'num' }, fmtDbua(line.peak)),
          showChange && (changeRow
            ? h('td', { class: ['num', deltaClass] }, fmtDbChange(delta))
            : h('td', { class: 'hint' }, leftRow?.reason || '—')));
        })))
      : h('p', { class: 'panel-empty' }, 'No frequencies calculated.'),
    onlyBefore.length > 0 && h('div', { class: 'emi-left' },
      onlyBefore.map((entry) => h('p', { class: 'hint' },
        `${entry.freq != null ? fmt(entry.freq, 'Hz', 3) : `h${entry.harmonic}`}: ${entry.reason || ''}`))));
}

function renderLoopsGroup() {
  const emi = app.emi || { ready: false };
  if (!emi.ready) return null;
  const loops = emi.loops || [];
  const showChange = Boolean(emi.change && !emi.change.refused);

  return h('div', { class: 'group emi-loops-group' },
    h('header', null, h('h3', null, 'Hot loops')),
    loops.length > 0 && h('p', { class: 'hint' }, 'Click a loop to see it on the board. A smaller area gives a smaller field.'),
    loops.length
      ? h('table', { class: 'emi-table emi-loops-table' },
        h('thead', null, h('tr', null,
          h('th', null, 'Loop'),
          h('th', { class: 'num' }, 'Step'),
          h('th', { class: 'num' }, 'Rise'),
          h('th', { class: 'num' }, 'Area'),
          h('th', { class: 'num', title: 'At the frequency where the edge of this loop is strongest.' }, 'Largest field'),
          showChange && h('th', { class: 'num' }, 'Change'))),
        h('tbody', null, loops.map((loop, i) => {
          const isSel = app.emiLoop === i;
          const changeLoop = showChange ? findChangeLoop(emi, loop, i) : null;
          const delta = changeLoop?.change;
          const deltaClass = typeof delta === 'number' && delta < -0.05 ? 'emi-less' : typeof delta === 'number' && delta > 0.05 ? 'emi-more' : '';
          return h('tr', {
            class: ['link', isSel && 'marked'],
            data: { index: String(i) },
            tabindex: '0',
            'aria-pressed': String(isSel),
            onclick: () => setEmiLoop(isSel ? null : i),
            onkeydown: (e) => {
              if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                setEmiLoop(isSel ? null : i);
              }
            },
          },
          h('td', { class: 'emi-loop-name', title: (loop.parts || []).join(' - ') }, (loop.parts || []).join(' - ')),
          h('td', { class: 'num' }, fmt(loop.step, 'A', 3)),
          h('td', { class: 'num' }, fmt(loop.rise, 's', 3)),
          h('td', { class: 'num' }, fmtArea(loop.area)),
          h('td', { class: loop.refused ? 'hint' : 'num' }, loop.refused || fmtDbua(loop.peak)),
          showChange && h('td', { class: ['num', deltaClass] }, fmtDbChange(delta)));
        })))
      : h('p', { class: 'panel-empty' }, 'No switching loop found.'));
}

function renderGapsGroup() {
  const emi = app.emi || { ready: false };
  if (!emi.ready) return null;
  const gaps = emi.gaps || [];
  const visible = gapsShowAll ? gaps : gaps.slice(0, GAP_PAGE_ROWS);

  return h('div', { class: 'group emi-gaps-group' },
    h('header', null, h('h3', null, 'Tracks over a gap')),
    h('p', { class: 'hint emi-gaps-intro' }, 'The map counts the plane as solid. At these places the return current takes a longer way.'),
    gaps.length
      ? h('table', { class: 'emi-table emi-gaps-table' },
        h('thead', null, h('tr', null,
          h('th', null, 'Net'),
          h('th', null, 'Layer'),
          h('th', { class: 'num' }, 'Length'),
          h('th', { class: 'num' }, 'Current'))),
        h('tbody', null, visible.map((gap, i) => h('tr', {
          class: 'link',
          data: { index: String(i) },
          tabindex: '0',
          onclick: () => {
            setEmiLoop(null);
            focusBoard(gap.x, gap.y);
          },
          onkeydown: (e) => {
            if (e.key === 'Enter' || e.key === ' ') {
              e.preventDefault();
              setEmiLoop(null);
              focusBoard(gap.x, gap.y);
            }
          },
        },
        h('td', { class: 'emi-gap-net', title: gap.net || '' }, gap.net || ''),
        h('td', null, gap.layer || ''),
        h('td', { class: 'num' }, typeof gap.length === 'number' && Number.isFinite(gap.length) ? `${Number(gap.length.toPrecision(3))}\u00a0mm` : '—'),
        h('td', { class: 'num' }, typeof gap.current === 'number' && Number.isFinite(gap.current) ? fmt(gap.current, 'A', 3) : '—')))))
      : h('p', { class: 'panel-empty' }, 'No tracks over a gap.'),
    !gapsShowAll && gaps.length > GAP_PAGE_ROWS && h('button', {
      class: 'btn small emi-show-all',
      type: 'button',
      onclick: () => {
        gapsShowAll = true;
        draw();
      },
    }, `Show all ${gaps.length}`));
}

function renderCompareGroup() {
  const emi = app.emi || { ready: false };
  if (!emi.ready && !emi.reference) return null;
  const ref = emi.reference;
  const canShowChange = hasEmiChange(emi);

  if (!ref) {
    return h('div', { class: 'group emi-compare-group' },
      h('header', null, h('h3', null, 'Compare two layouts')),
      h('p', { class: 'hint' }, 'Keep this result as the reference, change the layout in KiCad, save, and calculate again.'),
      h('div', { class: 'panel-run' },
        h('button', {
          class: 'btn',
          type: 'button',
          disabled: !emi.ready || refBusy,
          onclick: () => setReference(true),
        }, 'Keep as reference')),
      refError && h('p', { class: 'error-inline' }, refError));
  }

  const viewSeg = canShowChange && h('div', { class: 'seg', role: 'group', 'aria-label': 'Field map view' },
    [['now', 'Now'], ['change', 'Change']].map(([id, label]) => h('button', {
      type: 'button',
      'aria-pressed': String(app.emiView === id),
      onclick: () => setEmiView(id),
    }, label)));

  const refDesc = [ref.board, fmtRefTime(ref.time)].filter(Boolean).join(', ');

  return h('div', { class: 'group emi-compare-group' },
    h('header', null, h('h3', null, 'Compare two layouts')),
    refDesc && h('p', { class: 'hint' }, `Reference: ${refDesc}`),
    canShowChange && h('p', { class: 'hint' }, 'Negative (blue): the field is smaller than in the reference.'),
    h('div', { class: 'row emi-compare-actions' },
      viewSeg,
      h('button', {
        class: 'btn',
        type: 'button',
        disabled: refBusy,
        onclick: () => setReference(false),
      }, 'Remove the reference')),
    emi.change?.refused && h('p', { class: 'note' }, emi.change.refused),
    emi.change?.notes?.length > 0 && h('div', { class: 'emi-notes' }, emi.change.notes.map((n) => h('p', { class: 'note' }, degrees(n)))),
    refError && h('p', { class: 'error-inline' }, refError));
}

function renderNotesGroup() {
  const emi = app.emi || { ready: false };
  const { below } = sortEmiNotes(emi.ready ? emi.notes : []);
  return h('div', { class: 'group emi-footer-group' },
    below.length > 0 && h('div', { class: 'emi-notes' }, below.map((n) => h('p', { class: 'note' }, degrees(n)))),
    h('p', { class: 'hint' }, 'The map compares two layouts of one circuit. It is not an EMC test.'));
}

function loadWhenShown() {
  if (!boardRequested && app.board === undefined) {
    boardRequested = true;
    needBoard().catch(() => {});
  }
  if (!loaded) {
    loaded = true;
    readEmi().catch(report);
  }
}

export async function init(root) {
  const p = panel(root, () => [
    renderFieldGroup(),
    renderLinesGroup(),
    renderLoopsGroup(),
    renderGapsGroup(),
    renderCompareGroup(),
    renderNotesGroup(),
  ]);
  draw = p.draw;
  later = p.later;
  draw();
  if (app.tab === 'emi') loadWhenShown();
  on('tab', ({ name }) => {
    if (name === 'emi') loadWhenShown();
    p.later();
  });
  on('emi', p.later);
  on('state', p.later);
  on('runs', () => {
    if (app.emi?.ready && app.emi.run != null) {
      const newer = app.runs.some((r) => r.id > app.emi.run && r.analysis?.type === 'tran' && r.steps?.[0]?.ok);
      if (Boolean(newer) !== Boolean(app.emi.newer_run)) readEmi().catch(report);
    }
    p.later();
  });
  on('job', (job) => {
    if (job?.kind === 'emi' && job.status === 'done') readEmi().catch(report);
  });
  on('online', (online) => {
    if (online) readEmi().catch(report);
  });
  on('board', p.later);
  on('circuit', p.later);
}
