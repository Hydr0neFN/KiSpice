// Power tab: supplies, signal generators, loads, instruments, unpowered nets and ground.

import { act, addEntry, allNets, api, app, dialog, editBench, fmt, fmtVolts, h, icon, menu, netLabel, netOptions, netOfPin, numberBox, on, picker, readOp, readState, report, select, toast, voltageOf } from './core.js';

let waveFn = null;
let rootEl = null;
let pending = false;
let markId = '';
let markTimer = null;
const openMore = new Set();
const liveNodes = new Map();

const SHAPE_LABELS = { dc: 'DC', sine: 'Sine', square: 'Square', triangle: 'Triangle', pwl: 'Points', csv: 'CSV file' };
const SHAPE_EXTRA = {
  dc: ['offset'],
  sine: ['phase', 'delay'],
  square: ['offset', 'amplitude', 'frequency', 'duty', 'edge', 'delay'],
  triangle: ['offset', 'amplitude', 'frequency', 'duty', 'delay'],
  pwl: ['points'],
  csv: ['file'],
};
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

function isEditing() {
  const el = document.activeElement;
  return Boolean(rootEl && el && rootEl.contains(el) && ['INPUT', 'TEXTAREA', 'SELECT'].includes(el.tagName));
}

function scheduleDraw() {
  if (isEditing()) {
    pending = true;
    return;
  }
  draw();
}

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
    class: 'btn quiet small icon-only',
    type: 'button',
    'aria-pressed': String(Boolean(item.on)),
    title: item.on ? 'Switch off' : 'Switch on',
    onclick: () => patchEntry(group, item.id, { on: !item.on }),
  }, icon(item.on ? 'ok' : 'minus'));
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
  const off = typeof item.offset === 'number' ? item.offset : 0;
  const amp = typeof item.amplitude === 'number' ? item.amplitude : 0;
  const freq = typeof item.frequency === 'number' ? item.frequency : 0;
  const phase = typeof item.phase === 'number' ? (item.phase * Math.PI) / 180 : 0;
  const delay = typeof item.delay === 'number' ? item.delay : 0;
  if (!(freq > 0) || !Number.isFinite(amp)) return null;
  const period = 1 / freq;
  const fn = (t) => (t < delay ? off : off + amp * Math.sin(2 * Math.PI * freq * (t - delay) + phase));
  return h('div', { class: 'entry-preview' }, waveFn(fn, { from: delay, to: delay + 2 * period, width: 120, height: 32 }));
}

function sourceReading(item) {
  const box = h('div', { class: 'entry-read' });
  liveNodes.set(item.id, { kind: 'source', item, el: box });
  paintLive(item.id);
  return box;
}

function loadReading(item) {
  const box = h('div', { class: 'entry-read' });
  liveNodes.set(item.id, { kind: 'load', item, el: box });
  paintLive(item.id);
  return box;
}

function instrumentReading(item) {
  const box = h('div', { class: 'entry-read' });
  liveNodes.set(item.id, { kind: 'instrument', item, el: box });
  paintLive(item.id);
  return box;
}

function paintLive(id) {
  const rec = liveNodes.get(id);
  if (!rec) return;
  const { kind, item, el } = rec;
  const nodes = [];
  if (kind === 'source') {
    const s = app.op?.ok ? app.op.supplies?.[item.id] : null;
    if (s) {
      if (item.type === 'psu' && typeof item.limit === 'number' && item.limit > 0 && s.amps >= 0.98 * item.limit) {
        nodes.push(h('span', { class: 'badge bad' }, 'current limit'));
      }
      if (s.amps < -1e-9) {
        nodes.push(h('span', { class: 'badge warn' }, 'takes current'));
      }
      nodes.push(h('span', { class: 'hint' }, `${fmt(s.volts, 'V', 4)}, ${fmt(s.amps, 'A', 4)}, ${fmt(s.watts, 'W', 4)}`));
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
    const text = va === undefined || vb === undefined ? 'no data' : va === null || vb === null ? 'undefined' : fmtVolts(va - vb, 4);
    nodes.push(h('span', { class: 'hint' }, text));
  }
  el.replaceChildren(...nodes);
}

function moreButton(id) {
  const open = openMore.has(id);
  return h('button', {
    class: 'btn quiet small',
    type: 'button',
    'aria-expanded': String(open),
    onclick: () => {
      if (openMore.has(id)) openMore.delete(id);
      else openMore.add(id);
      draw();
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
    if (item.shape === 'sine' || !item.shape) {
      vals.push(fieldBox('sources', item, 'offset'));
      vals.push(fieldBox('sources', item, 'amplitude'));
      vals.push(fieldBox('sources', item, 'frequency', { min: 0 }));
    }
    const keys = SHAPE_EXTRA[item.shape || 'sine'] || [];
    for (const key of keys) {
      if (key === 'points') {
        const area = h('textarea', {
          rows: 3,
          placeholder: '0 0\n1m 5\n2m 0',
          'aria-label': `${item.id} points`,
          value: pwlText(item.points),
          onchange: (e) => patchEntry('sources', item.id, { points: parsePwl(e.target.value) }),
        });
        extras.push(h('div', { class: 'field', style: { flex: '1 1 100%', 'flex-direction': 'column', 'align-items': 'stretch' } }, h('label', null, 'Points (time value per line)'), area));
      } else if (key === 'file') {
        const fileIn = h('input', {
          type: 'text',
          'aria-label': `${item.id} CSV file`,
          placeholder: 'wave.csv',
          value: item.file || '',
          onchange: (e) => patchEntry('sources', item.id, { file: e.target.value.trim() }),
        });
        extras.push(h('div', { class: 'field', style: { flex: '1 1 100%' } }, h('label', null, 'File'), fileIn));
      } else {
        const extra = key === 'frequency' || key === 'edge' || key === 'delay' ? { min: 0 } : key === 'duty' ? { min: 0, max: 1 } : {};
        extras.push(fieldBox('sources', item, key, extra));
      }
    }
    extras.push(fieldBox('sources', item, 'rout', { min: 0 }));
  }

  if (extras.length) vals.push(moreButton(item.id));
  const open = openMore.has(item.id);
  const el = h('div', { class: ['entry', !item.on && 'off', markId === item.id && 'marked'], data: { id: item.id } },
    entryHead('sources', item, SOURCE_ICONS[item.type] || 'supply'),
    h('div', { class: 'entry-vals' }, vals),
    sinePreview(item),
    open && extras.length > 0 && h('div', { class: 'entry-more' }, extras),
    sourceReading(item));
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
    loadReading(item));
}

function renderInstrument(item) {
  const desc = app.info.instruments?.[item.type] || item.type;
  return h('div', { class: ['entry', markId === item.id && 'marked'], data: { id: item.id } },
    entryHead('instruments', item, item.type === 'dmm' ? 'meter' : 'probe'),
    h('div', { class: 'entry-sub' }, desc),
    instrumentReading(item));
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

function draw() {
  if (!rootEl || !app.state) return;
  const scrollTop = rootEl.scrollTop;
  pending = false;
  liveNodes.clear();

  const { sources, loads, instruments } = app.state.bench;
  const addBtn = h('button', { class: 'btn small', type: 'button', onclick: (e) => openAddMenu(e.currentTarget) }, icon('plus'), 'Add');
  const firstTime = app.state.new && !sources.length;

  const parts = [];
  if (firstTime) parts.push(h('p', { class: 'panel-intro' }, 'Attach a supply to a net, then point at the circuit.'));

  parts.push(h('div', { class: 'group' },
    h('header', null, h('h3', null, 'Supplies and signals'), addBtn),
    sources.length ? sources.map(renderSource) : h('p', { class: 'panel-empty' }, 'No supplies or signal generators.')));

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

  rootEl.replaceChildren(...parts);
  rootEl.scrollTop = scrollTop;
}

function focusEntry(id) {
  markId = id;
  clearTimeout(markTimer);
  draw();
  const entry = rootEl.querySelector(`[data-id="${CSS.escape(id)}"]`);
  if (entry) {
    entry.scrollIntoView({ block: 'nearest' });
    entry.querySelector('input.number')?.focus();
  }
  markTimer = setTimeout(() => {
    if (markId !== id) return;
    markId = '';
    rootEl.querySelectorAll('.entry.marked').forEach((n) => n.classList.remove('marked'));
  }, 1500);
}

export async function init(root) {
  rootEl = root;
  try {
    const charts = await import('./charts.js');
    if (typeof charts.wave === 'function') waveFn = charts.wave;
  } catch { /* charts.js is optional */ }
  root.addEventListener('focusout', () => {
    setTimeout(() => {
      if (pending && !isEditing()) draw();
    }, 0);
  });
  draw();
  on('state', scheduleDraw);
  on('op', () => {
    for (const id of liveNodes.keys()) paintLive(id);
  });
  on('tab', ({ name, detail }) => {
    if (name === 'power' && detail?.id) focusEntry(detail.id);
  });
}
