// Cooling in the Heat tab: moving air, a cold plate, a sealed box and a heatsink on a part.

import { degrees, fmt, fmtFlow, h, numberBox } from './core.js';

/** The group Cooling. heat is bench.heat, set(key, value) writes one key of it; null removes the key. */
export function coolingGroup(heat, set) {
  const field = (key, label, empty, unit = '') => [
    h('label', null, label),
    numberBox({ value: heat[key] ?? null, unit, title: label, empty, min: unit === 'degC' ? -Infinity : 0, onChange: (v) => set(key, v) }),
  ];
  const side = heat.plate_side || 'bottom';
  const sideSeg = h('div', { class: 'seg', role: 'group', 'aria-label': 'Cold plate side' },
    ['bottom', 'top'].map((id) => h('button', {
      type: 'button',
      'aria-pressed': String(side === id),
      onclick: () => set('plate_side', id === 'bottom' ? null : id),
    }, id === 'bottom' ? 'Bottom' : 'Top')));
  const has = (key) => heat[key] !== undefined && heat[key] !== null;

  return h('div', { class: 'group cooling-group' },
    h('header', null, h('h3', null, 'Cooling')),
    h('p', { class: 'hint', style: { 'margin-bottom': '6px' } }, 'Empty fields: still air. Each way of cooling gives an estimate.'),
    h('div', { class: 'panel-form' },
      field('air', 'Air speed (m/s)', 'still air'),
      field('plate', 'Cold plate (°C)', 'no plate', 'degC'),
      has('plate') && [h('label', null, 'Plate side'), sideSeg, field('plate_h', 'Plate h (W/m²K)', '1000 assumed')],
      field('box', 'Box surface (m²)', 'no box'),
      has('box') && field('box_u', 'Box U (W/m²K)', '5.5 assumed')));
}

/** The fields of a heatsink for the details of a part. saved is bench.heat.parts[ref], set(ref, key, value) writes one key. */
export function sinkFields(ref, saved, set) {
  return [['sink', 'Heatsink (K/W)', 'none'], ['rcs', 'Case to heatsink (K/W)', '0.5 assumed'], ['jct', 'RthJC to the top (K/W)', 'auto']]
    .flatMap(([key, label, empty]) => [
      h('label', null, label),
      numberBox({ value: saved[key] ?? null, title: `${ref} ${label}`, empty, min: 0, onChange: (v) => set(ref, key, v) }),
    ]);
}

export const sinkLine = (part) => typeof part.sink_power === 'number' && h('p', { class: 'hint' }, `The heatsink takes ${fmtFlow(part.sink_power, 'W', 3)}`);

/** The notes of the last calculation that are about one part, for its details. The server starts each of them with the name of the part. */
export const partNotes = (heat, ref) => (heat.notes || []).filter((n) => n.startsWith(`${ref}: `))
  .map((n) => n.slice(ref.length + 2)).map((n) => h('p', { class: 'note' }, degrees(n[0].toUpperCase() + n.slice(1))));

export const insideLine = (heat) => typeof heat.inside === 'number' && h('p', { class: 'heat-inside' }, `Air in the box: ${fmt(heat.inside, 'degC', 3)} (estimate)`);
