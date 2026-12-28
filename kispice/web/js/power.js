// Power tab: supplies, signal generators, loads, instruments, unpowered nets and ground.

import { act, addEntry, allNets, api, app, dialog, editBench, fmt, fmtVolts, h, icon, lostWord, menu, netLabel, netOptions, netOfPin, numberBox, on, panel, parseNumber, picker, readOp, readState, report, select, toast, voltageOf } from './core.js';

let waveFn = null;
let view = null;
let markId = '';
let markTimer = null;
let signalHintEl = null;
const openMore = new Set();
const liveNodes = new Map();

const SHAPE_LABELS = { dc: 'DC', sine: 'Sine', square: 'Square', triangle: 'Triangle', pwl: 'Points', csv: 'CSV file' };
const SHAPE_FIELDS = {
  dc: ['offset'],
  sine: ['offset', 'amplitude', 'frequency'],
  square: ['offset', 'amplitude', 'frequency', 'duty'],
  triangle: ['offset', 'amplitude', 'frequency'],
  pwl: ['points'],
  csv: ['file'],
};
const SHAPE_EXTRA = { sine: ['phase', 'delay'], square: ['edge', 'delay'], triangle: ['duty', 'delay'] };
const FIELD_LIMITS = { frequency: { min: 0 }, edge: { min: 0 }, delay: { min: 0 }, duty: { min: 0, max: 1 }, rout: { min: 0 } };
const FIELD_META = {
  volts: ['Volts', 'V'],
  limit: ['Limit', 'A'],
  rout: ['Rout', 'ohm'],
  ramp: ['Ramp', 's'],
  offset: ['Offset', 'V'],
  amplitude: ['Amplitude', 'V'],
  frequency: ['Frequency', 'Hz'],
  phase: ['Phase', 'deg'],
  duty: ['Duty', ''],
  edge: ['Edge', 's'],
  delay: ['Delay', 's'],
  ohms: ['Resistance', 'ohm'],
  amps: ['Current', 'A'],
  low: ['Low', 'A'],
  high: ['High', 'A'],
  width: ['Width', 's'],
  period: ['Period', 's'],
};

const SOURCE_ICONS = { psu: 'supply', battery: 'battery', generator: 'generator' };
const LOAD_LABELS = { r: 'Resistive load', cc: 'Constant current', step: 'Pulsed load' };

function patchEntry(group, id, patch) {
  editBench((bench) => {
    const item = bench[group].find((e) => e.id === id);
    if (!item) return false;
    Object.assign(item, patch);
  }).catch(report);
}

function removeEntry(group, id) {
  editBench((bench) => {
    const idx = bench[group].findIndex((e) => e.id === id);
    if (idx < 0) return false;
    bench[group].splice(idx, 1);
  }).catch(report);
}

function selectedNet() {
  if (!app.sel) return '';
  if (app.sel.kind === 'net') return app.sel.net;
  if (app.sel.kind === 'pin') return app.sel.net || netOfPin(app.sel.ref, app.sel.num);
  return '';
}

async function askNet(title) {
  let chosen = allNets()[0] || '';
  const field = picker({ value: chosen, options: () => netOptions(), title: 'Net', onChange: (v) => { chosen = v; } });
  const body = h('div', { class: 'panel-form' }, h('label', null, 'Net'), field);
  const ok = await dialog({ title, body, buttons: [{ label: 'Cancel', value: null }, { label: 'Add', value: true, kind: 'primary' }] });
  return ok ? chosen : '';
}

function openAddMenu(button) {
  const box = button.getBoundingClientRect();
  const add = (label, group, type, iconName) => ({
    label,
    icon: iconName,
    action: async () => {
      const net = selectedNet() || await askNet(`Add ${label.toLowerCase()}`);
      if (!net) return;
      addEntry(group, type, net).catch(report);
    },
  });
  menu(box.left, box.bottom + 2, [
    add('Supply', 'sources', 'psu', 'supply'),
    add('Battery', 'sources', 'battery', 'battery'),
    add('Signal generator', 'sources', 'generator', 'generator'),
    '-',
    add('Load', 'loads', 'r', 'load'),
    add('Constant current load', 'loads', 'cc', 'load'),
    add('Pulsed load', 'loads', 'step', 'load'),
    '-',
    add('Multimeter', 'instruments', 'dmm', 'meter'),
    add('Scope probe x10', 'instruments', 'scope10', 'probe'),
    add('Scope probe x1', 'instruments', 'scope1', 'probe'),
  ]);
}

function fieldBox(group, item, key, extra = {}) {
  const [label, unit] = FIELD_META[key] || [key, ''];
  const box = numberBox({
    value: item[key] ?? null,
    unit,
    title: `${item.id} ${label.toLowerCase()}`,
    empty: extra.empty ?? null,
    min: extra.min ?? -Infinity,
    max: extra.max ?? Infinity,
    onChange: (value) => patchEntry(group, item.id, { [key]: value }),
  });
  return h('div', { class: 'field' }, h('label', null, label), box);
}

function entryHead(group, item, iconName) {
  const plus = picker({
    value: item.plus,
    options: () => netOptions(),
    title: `${item.id} plus net`,
    onChange: (net) => patchEntry(group, item.id, { plus: net }),
  });
  const minus = picker({
    value: item.minus || '',
    options: () => netOptions({ ground: true }),
    title: `${item.id} minus net`,
    onChange: (net) => patchEntry(group, item.id, { minus: net }),
  });
  const canToggle = group !== 'instruments';
  const toggleBtn = canToggle && h('button', {
    class: 'btn small entry-switch',
    type: 'button',
    data: { key: `${item.id} switch` },
    'aria-pressed': String(Boolean(item.on)),
    title: `Switch ${item.id} ${item.on ? 'off' : 'on'}`,
    onclick: () => patchEntry(group, item.id, { on: !item.on }),
  }, item.on ? 'On' : 'Off');
  const trashBtn = h('button', {
    class: 'btn quiet small icon-only',
    type: 'button',
    title: `Remove ${item.id}`,
    onclick: () => removeEntry(group, item.id),
  }, icon('trash'));
  return h('div', { class: 'entry-head' },
    icon(iconName),
    h('span', { class: 'entry-id' }, item.id),
    plus,
    h('span', { class: 'hint' }, 'to'),
    minus,
    h('span', { class: 'entry-actions' }, toggleBtn, trashBtn));
}

function pwlText(points) {
  if (!Array.isArray(points)) return '';
  return points.map((pair) => (Array.isArray(pair) ? `${pair[0]} ${pair[1]}` : '')).filter(Boolean).join('\n');
}

function parsePwl(text) {
  const out = [];
  for (const line of text.split(/\r?\n/)) {
    const parts = line.trim().split(/[\s,;]+/).filter(Boolean);
    if (parts.length >= 2) {
      const t = Number(parts[0]);
      const v = Number(parts[1]);
      out.push([Number.isFinite(t) ? t : parts[0], Number.isFinite(v) ? v : parts[1]]);
    }
  }
  return out;
}

function sinePreview(item) {
  if (!waveFn || item.type !== 'generator' || item.shape !== 'sine') return null;
  const [off, amp, freq, degrees, delay] = ['offset', 'amplitude', 'frequency', 'phase', 'delay'].map((key) => parseNumber(item[key] ?? 0));
  const phase = (degrees * Math.PI) / 180;
  if (!(freq > 0) || ![off, amp, phase, delay].every(Number.isFinite)) return null; // a formula such as {2*K} has no preview
  const period = 1 / freq;
  const fn = (t) => (t < delay ? off : off + amp * Math.sin(2 * Math.PI * freq * (t - delay) + phase));
  return h('div', { class: 'entry-preview' }, waveFn(fn, { from: delay, to: delay + 2 * period, width: 120, height: 32 }));
}

/** The live numbers of an entry. kind: source, load or instrument. */
function liveReading(kind, item) {
  const box = h('div', { class: 'entry-read' });
  liveNodes.set(item.id, { kind, item, el: box });
  paintLive(item.id);
  return box;
}

function noCurrentText() {
  return app.op?.floating?.length
    ? 'current not computed (check floating nets)'
    : 'current not computed';
}

function hasInputWithoutSignal() {
  const { sources } = app.state.bench;
  if (sources.some((s) => s.type === 'generator')) return false;
  if (app.op?.floating?.length) return true;
  const powered = new Set(sources.flatMap((s) => [s.plus, s.minus].filter(Boolean)));
  const ground = app.state.ground;
  return (app.state.parts || []).some((p) => (p.kind === 'connector' || /^J\d+/i.test(p.ref))
    && p.pins?.some((pin) => pin.net && pin.net !== ground && !powered.has(pin.net) && (pin.type === 'input' || /in/i.test(pin.net))));
}

function resolvedBenchValue(id, key, raw) {
  const found = app.state?.tunables?.find((t) => t.path === `${id}.${key}`);
  if (typeof found?.value === 'number' && Number.isFinite(found.value)) return found.value;
  if (typeof raw === 'number' && Number.isFinite(raw)) return raw;
  const parsed = parseNumber(raw);
  return Number.isFinite(parsed) ? parsed : null;
}

function paintLive(id) {
  const rec = liveNodes.get(id);
  if (!rec) return;
  const { kind, item, el } = rec;
  const nodes = [];
  if (kind === 'source') {
    const s = app.op?.ok ? app.op.supplies?.[item.id] : null;
    if (s) {
      if (item.type === 'psu' && typeof s.amps === 'number' && Number.isFinite(s.amps)) {
        const limit = resolvedBenchValue(item.id, 'limit', item.limit);
        const volts = resolvedBenchValue(item.id, 'volts', item.volts);
        if (limit !== null && limit > 0 && volts && Math.sign(volts) * s.amps >= 0.98 * limit) {
          nodes.push(h('span', { class: 'badge bad' }, 'current limit'));
        }
      }
      if (typeof s.watts === 'number' && s.watts < -1e-9) {
        nodes.push(h('span', { class: 'badge warn' }, 'absorbs power'));
      }
      nodes.push(h('span', { class: 'hint' }, s.amps === null ? `${fmt(s.volts, 'V', 4)}, ${noCurrentText()}` : `${fmt(s.volts, 'V', 4)}, ${fmt(s.amps, 'A', 4)}, ${fmt(s.watts, 'W', 4)}`));
    }
  } else if (kind === 'load') {
    const va = voltageOf(item.plus);
    const vb = item.minus ? voltageOf(item.minus) : 0;
    if (typeof va === 'number' && typeof vb === 'number') {
      const dv = va - vb;
      if (item.type === 'r' && typeof item.ohms === 'number' && item.ohms > 0) {
        const amps = dv / item.ohms;
        nodes.push(h('span', { class: 'hint' }, `${fmt(amps, 'A', 4)}, ${fmt(dv * amps, 'W', 4)}`));
      } else if (item.type === 'cc' && typeof item.amps === 'number') {
        nodes.push(h('span', { class: 'hint' }, `${fmt(item.amps, 'A', 4)}, ${fmt(dv * item.amps, 'W', 4)}`));
      }
    }
  } else if (kind === 'instrument') {
    const va = voltageOf(item.plus);
    const vb = item.minus ? voltageOf(item.minus) : 0;
    const text = va === undefined || vb === undefined ? 'no data' : va === null || vb === null ? lostWord(va === null ? item.plus : item.minus) : fmtVolts(va - vb, 4);
    nodes.push(h('span', { class: 'hint' }, text));
  }
  el.replaceChildren(...nodes);
}

function moreButton(id) {
  const open = openMore.has(id);
  return h('button', {
    class: 'btn quiet small',
    type: 'button',
    data: { key: `${id} more` },
    'aria-expanded': String(open),
    onclick: () => {
      if (openMore.has(id)) openMore.delete(id);
      else openMore.add(id);
      view.draw();
    },
  }, open ? 'Less' : 'More');
}

function renderSource(item) {
  const vals = [];
  const extras = [];
  if (item.type === 'psu') {
    vals.push(fieldBox('sources', item, 'volts'));
    vals.push(fieldBox('sources', item, 'limit', { empty: 'no limit', min: 0 }));
    extras.push(fieldBox('sources', item, 'rout', { min: 0 }));
    extras.push(fieldBox('sources', item, 'ramp', { min: 0 }));
  } else if (item.type === 'battery') {
    vals.push(fieldBox('sources', item, 'volts'));
    vals.push(fieldBox('sources', item, 'rout', { min: 0 }));
  } else {
    const shapes = app.info.shapes || Object.keys(SHAPE_LABELS);
    const shapeSel = h('select', {
      'aria-label': `${item.id} shape`,
      value: item.shape || 'sine',
      onchange: (e) => patchEntry('sources', item.id, { shape: e.target.value }),
    }, shapes.map((s) => h('option', { value: s, selected: s === (item.shape || 'sine') }, SHAPE_LABELS[s] || s)));
    vals.push(h('div', { class: 'field' }, h('label', null, 'Shape'), shapeSel));
    const shape = item.shape || 'sine';
    for (const [list, keys] of [[vals, SHAPE_FIELDS[shape] || []], [extras, [...(SHAPE_EXTRA[shape] || []), 'rout']]]) for (const key of keys) {
      if (key === 'points') {
        const area = h('textarea', {
          rows: 3,
          placeholder: '0 0\n1m 5\n2m 0',
          'aria-label': `${item.id} points`,
          value: pwlText(item.points),
          onchange: (e) => patchEntry('sources', item.id, { points: parsePwl(e.target.value) }),
        });
        list.push(h('div', { class: 'field', style: { flex: '1 1 100%', 'flex-direction': 'column', 'align-items': 'stretch' } }, h('label', null, 'Points: one time and one voltage in each line'), area));
      } else if (key === 'file') {
        const fileIn = h('input', {
          type: 'text',
          'aria-label': `${item.id} CSV file`,
          placeholder: 'wave.csv',
          value: item.file || '',
          onchange: (e) => patchEntry('sources', item.id, { file: e.target.value.trim() }),
        });
        list.push(h('div', { class: 'field', style: { flex: '1 1 100%' } },
          h('label', null, 'File'),
          fileIn,
          h('span', { class: 'hint', style: { flex: '1 0 100%' } }, 'Reads the first two columns: time, voltage; holds the last value.')));
      } else list.push(fieldBox('sources', item, key, FIELD_LIMITS[key]));
    }
  }

  if (extras.length) vals.push(moreButton(item.id));
  const open = openMore.has(item.id);
  const el = h('div', { class: ['entry', !item.on && 'off', markId === item.id && 'marked'], data: { id: item.id } },
    entryHead('sources', item, SOURCE_ICONS[item.type] || 'supply'),
    h('div', { class: 'entry-vals' }, vals),
    sinePreview(item),
    open && extras.length > 0 && h('div', { class: 'entry-more' }, extras),
    liveReading('source', item));
  return el;
}

function renderLoad(item) {
  const vals = [];
  if (item.type === 'r') vals.push(fieldBox('loads', item, 'ohms', { min: 0 }));
  else if (item.type === 'cc') vals.push(fieldBox('loads', item, 'amps'));
  else if (item.type === 'step') {
    for (const k of ['low', 'high', 'delay', 'width', 'period', 'edge']) {
      vals.push(fieldBox('loads', item, k, k === 'low' || k === 'high' ? {} : { min: 0 }));
    }
  }
  return h('div', { class: ['entry', !item.on && 'off', markId === item.id && 'marked'], data: { id: item.id } },
    entryHead('loads', item, 'load'),
    h('div', { class: 'entry-sub' }, LOAD_LABELS[item.type] || item.type),
    h('div', { class: 'entry-vals' }, vals),
    liveReading('load', item));
}

function renderInstrument(item) {
  const desc = app.info.instruments?.[item.type] || item.type;
  return h('div', { class: ['entry', markId === item.id && 'marked'], data: { id: item.id } },
    entryHead('instruments', item, item.type === 'dmm' ? 'meter' : 'probe'),
    h('div', { class: 'entry-sub' }, desc),
    liveReading('instrument', item));
}

function renderUnpowered() {
  const list = app.state.unpowered || [];
  if (!list.length) return null;
  const addAllBtn = app.state.suggested > 0 && h('button', {
    class: 'btn small',
    type: 'button',
    onclick: (e) => act(e.currentTarget, async () => {
      const res = await api('POST', '/api/supplies');
      await Promise.all([readState(), readOp()]);
      toast('ok', res.added ? `Added ${res.added} ${res.added === 1 ? 'supply' : 'supplies'}.` : 'No supplies added.');
    }),
  }, 'Add all');

  return h('div', { class: 'group' },
    h('header', null, h('h3', null, 'Nets without power'), addAllBtn),
    list.map((u) => {
      let volts = typeof u.volts === 'number' ? u.volts : 5;
      const box = numberBox({ value: volts, unit: 'V', title: `Voltage for ${netLabel(u.net)}`, onChange: (v) => { if (typeof v === 'number') volts = v; } });
      const count = Array.isArray(u.pins) ? u.pins.length : u.pins || 0;
      return h('div', { class: 'unpowered-row' },
        h('div', { class: 'grow' },
          h('button', { class: 'ref', type: 'button', onclick: () => select({ kind: 'net', net: u.net }, 'link') }, netLabel(u.net)),
          h('span', { class: 'hint' }, `${count} ${count === 1 ? 'pin' : 'pins'}`)),
        box,
        h('button', {
          class: 'btn small',
          type: 'button',
          onclick: (e) => act(e.currentTarget, () => addEntry('sources', 'psu', u.net, volts < 0 ? { volts: -volts, plus: app.state.ground, minus: u.net } : { volts })),
        }, 'Add'));
    }));
}

function renderGround() {
  const grounds = app.state.grounds || [];
  const rest = allNets().filter((n) => !grounds.includes(n));
  const opts = () => [...grounds, ...rest].map((n) => ({ value: n, label: netLabel(n), hint: grounds.includes(n) ? 'ground' : `${n}` }));
  const groundPicker = picker({
    value: app.state.bench.ground || app.state.ground || '',
    options: opts,
    title: 'Ground net',
    onChange: (net) => editBench((b) => { b.ground = net; }).catch(report),
  });
  return h('div', { class: 'group' },
    h('header', null, h('h3', null, 'Ground')),
    h('div', { class: 'row' }, groundPicker),
    h('p', { class: 'hint', style: { 'margin-top': '5px' } }, 'Every voltage is measured from this net.'));
}

function render() {
  liveNodes.clear();

  const { sources, loads, instruments } = app.state.bench;
  const addBtn = h('button', { class: 'btn small', type: 'button', onclick: (e) => openAddMenu(e.currentTarget) }, icon('plus'), 'Add');
  const own = [...new Set([
    ...app.state.parts.filter((p) => p.kind !== 'battery' && /^[VI]$/.test(p.element) && !p.open).map((p) => p.ref),
    ...(app.state.schematic_batteries || []),
  ])];
  const firstTime = app.state.new && !sources.length && !own.length;

  const parts = [];
  if (firstTime) parts.push(h('p', { class: 'panel-intro' }, 'Attach a supply to a net, then point at the circuit.'));

  signalHintEl = h('p', { class: 'hint signal-hint', hidden: !hasInputWithoutSignal() }, 'Inputs without a signal: right-click a net to attach one.');
  parts.push(h('div', { class: 'group' },
    h('header', null, h('h3', null, 'Supplies and signals'), addBtn),
    sources.map(renderSource),
    own.length ? h('p', { class: 'panel-empty' }, `The schematic has its own sources: ${own.slice(0, 6).join(', ')}${own.length > 6 ? ` and ${own.length - 6} more` : ''}.`) : !sources.length && h('p', { class: 'panel-empty' }, 'No supplies or signal generators.'),
    signalHintEl));

  if (loads.length) {
    parts.push(h('div', { class: 'group' },
      h('header', null, h('h3', null, 'Loads')),
      loads.map(renderLoad)));
  }

  parts.push(h('div', { class: 'group' },
    h('header', null, h('h3', null, 'Instruments')),
    instruments.length ? instruments.map(renderInstrument) : h('p', { class: 'panel-empty' }, 'No instruments attached.'),
    h('p', { class: 'hint', style: { 'margin-top': '6px' } }, 'An instrument loads the circuit like the real one.')));

  const unpowered = renderUnpowered();
  if (unpowered) parts.push(unpowered);
  parts.push(renderGround());
  return parts;
}

function focusEntry(root, id) {
  markId = id;
  clearTimeout(markTimer);
  view.draw();
  const entry = root.querySelector(`[data-id="${CSS.escape(id)}"]`);
  if (entry) {
    entry.scrollIntoView({ block: 'nearest' });
    entry.querySelector('input.number')?.focus();
  }
  markTimer = setTimeout(() => {
    if (markId !== id) return;
    markId = '';
    root.querySelectorAll('.entry.marked').forEach((n) => n.classList.remove('marked'));
  }, 1500);
}

export async function init(root) {
  try {
    const charts = await import('./charts.js');
    if (typeof charts.wave === 'function') waveFn = charts.wave;
  } catch { /* charts.js is optional */ }
  view = panel(root, render);
  view.draw();
  on('state', view.later);
  on('op', () => {
    for (const id of liveNodes.keys()) paintLive(id);
    if (signalHintEl) signalHintEl.hidden = !hasInputWithoutSignal();
  });
  on('tab', ({ name, detail }) => {
    if (name === 'power' && detail?.id) focusEntry(root, detail.id);
  });
}
