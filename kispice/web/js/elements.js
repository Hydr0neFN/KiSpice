// Elements of the page: the maker h(), icons, messages, dialogs and menus. They know nothing of the project.

import { ApiError } from './api.js';

const PROPERTIES = new Set(['value', 'checked', 'selected', 'disabled', 'indeterminate', 'hidden', 'open']);

/** Make an element: h('button', {class: 'btn', onclick: fn}, 'Run'). A tag such as 'svg:path' makes an SVG element. */
export function h(tag, props, ...children) {
  const el = tag.startsWith('svg:') ? document.createElementNS('http://www.w3.org/2000/svg', tag.slice(4)) : document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value === undefined || value === null) continue;
    if (key === 'class') el.setAttribute('class', Array.isArray(value) ? value.filter(Boolean).join(' ') : value);
    else if (key === 'style' && typeof value === 'object') for (const [k, v] of Object.entries(value)) el.style.setProperty(k, v);
    else if (key === 'data') Object.assign(el.dataset, value);
    else if (key.startsWith('on')) el.addEventListener(key.slice(2), value);
    else if (PROPERTIES.has(key) && key in el) el[key] = value;
    else if (value !== false) el.setAttribute(key, value === true ? '' : value);
  }
  el.append(...children.flat(Infinity).filter((c) => c !== undefined && c !== null && c !== false).map((c) => (c instanceof Node ? c : String(c))));
  return el;
}

/** A text of the server for the page. The server writes degC, because a terminal does not show each character. */
export const degrees = (text) => text.replaceAll('degC', '°C');

// 16 x 16, stroke 1.5. A path that starts with "!" is filled.
const ICONS = {
  run: '!M4.5 2.8v10.4L13 8z', stop: '!M4 4h8v8H4z', live: 'M1.5 8h3l2-5 3 10 2-5h3', undo: 'M3 6h6.5a3.5 3.5 0 0 1 0 7H6M3 6l3-3M3 6l3 3', redo: 'M13 6H6.5a3.5 3.5 0 0 0 0 7H10M13 6l-3-3M13 6l-3 3',
  theme: 'M8 2.2a5.8 5.8 0 1 0 0 11.6zM8 2.2a5.8 5.8 0 0 1 0 11.6', help: 'M5.8 6a2.2 2.2 0 1 1 3.2 2c-.7.4-1 .8-1 1.6M8 12v.4', close: 'M4 4l8 8M12 4l-8 8', plus: 'M8 3v10M3 8h10', minus: 'M3 8h10',
  trash: 'M3 4.5h10M6.5 4.5V3h3v1.5M4.5 4.5l.5 8.5h6l.5-8.5', search: 'M7 12A5 5 0 1 0 7 2a5 5 0 0 0 0 10zM10.6 10.6 14 14', star: 'M8 2.2l1.8 3.7 4 .6-2.9 2.8.7 4L8 11.4l-3.6 1.9.7-4L2.2 6.500l4-.6z',
  'star-on': '!M8 2.200l1.8 3.7 4 .6-2.900 2.8.7 4L8 11.400l-3.6 1.900.7-4L2.200 6.500l4-.6z', down: 'M4 6l4 4 4-4', right: 'M6 4l4 4-4 4', left: 'M10 4L6 8l4 4', warn: 'M8 2.500 14.300 13.500H1.700zM8 6.500v3.200M8 11.600v.3',
  ok: 'M3 8.500l3.300 3.300L13 4.700', info: 'M8 14A6 6 0 1 0 8 2a6 6 0 0 0 0 12zM8 7.300V11M8 5v.3', fit: 'M2.500 6V2.500H6M10 2.500h3.500V6M13.500 10v3.500H10M6 13.500H2.500V10', flip: 'M8 2v12M5.500 4.500 2 8l3.500 3.500zM10.500 4.500 14 8l-3.500 3.500z',
  supply: 'M8 2v3M8 11v3M8 11A3 3 0 1 0 8 5a3 3 0 0 0 0 6zM7 8h2M8 7v2', battery: 'M8 1.500V6M3 6h10M5.500 9h5M8 9v5.500', generator: 'M8 13.500A5.500 5.500 0 1 0 8 2.500a5.500 5.500 0 0 0 0 11zM5 8c1-3 2-3 3 0s2 3 3 0',
  load: 'M8 1.500V4M5.500 4h5v8h-5zM8 12v2.500', meter: 'M2.500 11a5.500 5.500 0 0 1 11 0zM8 11l2.500-4', ground: 'M8 2v6M3 8h10M5 10.500h6M7 13h2', probe: 'M2 14l3.500-3.500M5 8.500 7.500 11M6 9.500l5.500-6a1.500 1.500 0 0 1 2 2l-6 5.500',
  link: 'M6.500 9.500l3-3M5 7.500 3.300 9.200a2.500 2.500 0 0 0 3.500 3.500L8.500 11M7.500 5l1.700-1.700a2.500 2.500 0 0 1 3.500 3.500L11 8.500', pin: 'M8 9.500V14M5 9.500h6M6 9.500l.5-7h3l.5 7M5.500 2.500h5', download: 'M8 2v8M4.500 7 8 10.500 11.500 7M3 13.500h10',
  upload: 'M8 10.500V2.500M4.500 6 8 2.500 11.500 6M3 13.500h10', more: '!M3 6.800a1.200 1.200 0 1 0 0 2.400 1.200 1.200 0 0 0 0-2.400zM8 6.800a1.200 1.200 0 1 0 0 2.400 1.200 1.200 0 0 0 0-2.400zM13 6.800a1.200 1.200 0 1 0 0 2.400 1.200 1.200 0 0 0 0-2.400z',
  copy: 'M5.500 5.500h8v8h-8zM10.500 5.500v-3h-8v8h3', check: 'M2.500 2.500h11v11h-11zM5 8l2.200 2.200L11 6', edit: 'M3 13l.6-2.900 7-7 2.300 2.300-7 7zM9.300 4.400l2.300 2.300', reset: 'M3.500 8a4.500 4.500 0 1 0 1.500-3.400M3.500 2.500v3h3',
};

/** A small picture. Give the button around it a title or a text. */
export function icon(name) {
  const path = ICONS[name] || ICONS.info;
  const filled = path.startsWith('!');
  return h('svg:svg', { class: ['icon', filled && 'filled'], viewBox: '0 0 16 16', 'aria-hidden': 'true' }, h('svg:path', { d: filled ? path.slice(1) : path }));
}

const ERROR_CODE = /\bE-[0-9a-f]{6}\b/;
let openReportFn = null;

/** Register the function that opens the problem report dialog. */
export function onReportProblem(fn) {
  openReportFn = fn;
}

/** Show an error of any kind as a message. */
export function report(error) {
  if (error?.stopped) return;
  if (!(error instanceof ApiError)) console.error(error);
  const message = error?.message || String(error);
  const unexpected = !(error instanceof ApiError) || Boolean(error.code) || ERROR_CODE.test(message);
  const action = unexpected && openReportFn ? { label: 'Report a problem', action: () => openReportFn() } : null;
  toast('error', message, action);
}

/** Show a short message. level: info, ok, warning or error. action: {label, action} or a list of them. */
export function toast(level, text, action = null) {
  let box = document.getElementById('toasts');
  if (!box) {
    box = h('div', { id: 'toasts', role: 'status', 'aria-live': 'polite' });
    document.body.append(box);
  }
  for (const old of box.children) if (old.dataset.text === text) old.remove();
  const actions = Array.isArray(action) ? action.filter(Boolean) : action ? [action] : [];
  if (level === 'error' && openReportFn && ERROR_CODE.test(text || '') && !actions.some((a) => a.label === 'Report a problem')) {
    actions.push({ label: 'Report a problem', action: () => openReportFn() });
  }
  const close = () => el.remove();
  const el = h('div', { class: ['toast', level], data: { text } }, icon({ ok: 'ok', warning: 'warn', error: 'warn' }[level] || 'info'), h('p', null, text),
    actions.map((item) => h('button', { class: 'btn small', onclick: () => { close(); item.action(); } }, item.label)),
    h('button', { class: 'btn quiet icon-only', title: 'Close', onclick: close }, icon('close')));
  box.append(el);
  while (box.children.length > 4) box.firstChild.remove();
  setTimeout(close, level === 'error' || level === 'warning' ? 12000 : 5000);
}

/**
 * Ask something. body is a text or an element. buttons: [{label, value, kind: 'primary' | 'danger'}].
 * validate(value): return false to keep the dialog open when a button with a truthy value is pressed.
 * Resolves to the value of the button, or null when the user closes the dialog.
 */
export function dialog({ title, body, buttons = [{ label: 'Close', value: true }], wide = false, validate = null }) {
  return new Promise((resolve) => {
    const form = h('form', { method: 'dialog' },
      h('header', null, h('h2', null, title), h('button', { class: 'btn quiet icon-only', value: '', title: 'Close', formnovalidate: true }, icon('close'))),
      h('div', { class: 'body' }, typeof body === 'string' ? h('p', null, body) : body),
      h('footer', null, buttons.map((b, i) => h('button', { class: ['btn', b.kind], value: String(i) }, b.label))));
    if (validate) {
      form.addEventListener('submit', (e) => {
        const val = e.submitter?.getAttribute('value');
        if (!val) return;
        const chosen = buttons[Number(val)]?.value;
        if (!chosen) return;
        if (validate(chosen) === false) e.preventDefault();
      });
    }
    const el = h('dialog', { class: wide && 'wide', 'aria-label': title }, form);
    el.addEventListener('close', () => {
      resolve(el.returnValue === '' ? null : buttons[Number(el.returnValue)].value);
      el.remove();
    });
    document.body.append(el);
    el.showModal();
    (el.querySelector('footer .primary') || el.querySelector('footer button'))?.focus();
  });
}

let openMenu = null;

/** Show a menu at a place of the window. items: {label, action, icon, hint, disabled} or '-' for a line. */
export function menu(x, y, items) {
  openMenu?.();
  const before = document.activeElement;
  const buttons = [];
  const el = h('div', { class: 'menu', role: 'menu' }, items.map((item) => {
    if (item === '-') return h('hr');
    if (item.title) return h('div', { class: 'menu-title' }, item.title);
    const button = h('button', { role: 'menuitem', disabled: item.disabled, onclick: () => { close(); item.action(); } }, item.icon ? icon(item.icon) : h('span', { class: 'icon' }), h('span', null, item.label), item.hint && h('kbd', null, item.hint));
    if (!item.disabled) buttons.push(button);
    return button;
  }));
  const outside = (e) => el.contains(e.target) || close();
  const keys = (e) => {
    const step = { ArrowDown: 1, ArrowUp: -1 }[e.key];
    if (step) buttons.at((buttons.indexOf(document.activeElement) + step + buttons.length) % buttons.length)?.focus();
    else if (e.key === 'Escape' || e.key === 'Tab') close();
    else return;
    e.preventDefault();
    e.stopPropagation();
  };
  function close() {
    openMenu = null;
    el.remove();
    removeEventListener('pointerdown', outside, true);
    removeEventListener('keydown', keys, true);
    before?.focus?.({ preventScroll: true });
  }
  openMenu = close;
  document.body.append(el);
  el.style.left = `${Math.max(4, Math.min(x, innerWidth - el.offsetWidth - 6))}px`;
  el.style.top = `${Math.max(4, Math.min(y, innerHeight - el.offsetHeight - 6))}px`;
  addEventListener('pointerdown', outside, true);
  addEventListener('keydown', keys, true);
  buttons[0]?.focus({ preventScroll: true });
}

/** Do async work for a button: the button waits, and an error is shown as a message. */
export async function act(button, work) {
  button.disabled = true;
  button.classList.add('busy');
  try {
    return await work();
  } catch (error) {
    report(error);
    return undefined;
  } finally {
    button.disabled = false;
    button.classList.remove('busy');
  }
}
