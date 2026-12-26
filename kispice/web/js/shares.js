// Breakdown of where a part's temperature rise comes from.

import { h, select } from './core.js';

const NAMES = { self: 'Self', copper: 'Copper', rest: 'Rest' };

const kelvinText = (v) => {
  if (v > 0 && v < 0.005) return '<0.01\u00a0K';
  return `${v.toFixed(Math.abs(v) >= 0.1 ? 1 : 2).replace('-', '−')}\u00a0K`;
};

const pctText = (pct) => (pct > 0 && pct < 0.5 ? '<1%' : `${Math.round(pct)}%`);

const barColor = (s) => {
  if (s.what === 'self') return 'var(--heat-4)';
  if (s.what === 'copper') return 'var(--copper-f)';
  return 'var(--ink-2)';
};

const labelOf = (s) => {
  if (s.ref) {
    return h('button', {
      type: 'button',
      class: 'ref',
      title: `Select ${s.ref}`,
      onclick: (e) => {
        e.stopPropagation();
        select({ kind: 'part', ref: s.ref }, 'link');
      },
    }, s.ref);
  }
  return h('span', null, NAMES[s.what] || 'Other');
};

/** Render "Where the heat comes from" rows for one part, or null when no shares exist. */
export function renderShares(part) {
  const shares = Array.isArray(part?.shares) ? part.shares : [];
  if (!shares.length) return null;
  const total = shares.reduce((sum, s) => sum + (Number(s.kelvin) || 0), 0);
  if (!(total > 0)) return null;

  const rows = shares.map((s) => {
    const val = Math.max(0, Number(s.kelvin) || 0);
    const pct = (100 * val) / total;
    return h('div', {
      class: 'heat-share-row',
      style: {
        display: 'grid',
        'grid-template-columns': '56px minmax(40px, 1fr) 58px 36px',
        'align-items': 'center',
        gap: '6px',
        'font-size': '12px',
      },
    },
    h('span', { style: { overflow: 'hidden', 'text-overflow': 'ellipsis', 'white-space': 'nowrap' } }, labelOf(s)),
    h('div', {
      'aria-hidden': 'true',
      style: { height: '6px', 'border-radius': '3px', background: 'var(--line-weak)', overflow: 'hidden' },
    },
    h('div', {
      style: { height: '100%', width: `${Math.min(100, pct)}%`, 'border-radius': '3px', background: barColor(s) },
    })),
    h('span', { class: 'num' }, kelvinText(val)),
    h('span', { class: 'num hint' }, pctText(pct)));
  });

  return h('div', { class: 'heat-shares', style: { display: 'flex', 'flex-direction': 'column', gap: '4px', 'margin-top': '4px' } },
    h('p', { class: 'hint' }, 'Where the heat comes from'),
    ...rows);
}
