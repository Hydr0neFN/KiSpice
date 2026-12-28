// Panels and controls that know the state: the menu of a net, number boxes, sliders and lists.

import { canonicalUnit, checkNumber, editText, fmt, parseNumber } from './numbers.js';
import { h, icon, menu, report, toast } from './elements.js';
import { addEntry, allNets, app, editBench, holdState, netLabel, openTab, pinsOfNet, runJob, setValue, showInKiCad, stopJob, voltsInName } from './state.js';

/** The menu of a net: attach things, ground, check, copy, KiCad. A signal net has the generator first. */
export function netMenu(net, x, y) {
  const volts = voltsInName(net) ?? 5;
  const add = (group, type, more) => () => addEntry(group, type, net, more).catch(report);
  const power = voltsInName(net) !== null || /^(V(CC|DD|SS|EE|IN|BUS|BAT|SYS|MOT)|[+-])/i.test(netLabel(net)) || pinsOfNet(net).some((p) => p.type.startsWith('power'));
  const supplies = [
    { label: `Attach a ${fmt(Math.abs(volts), 'V')} supply`, icon: 'supply', action: add('sources', 'psu', volts < 0 ? { volts: -volts, plus: app.state.ground, minus: net } : { volts }) },
    { label: 'Attach a battery', icon: 'battery', action: add('sources', 'battery') },
  ];
  const generator = { label: 'Attach a signal generator', icon: 'generator', action: add('sources', 'generator') };
  menu(x, y, [
    { title: netLabel(net) },
    ...(power ? [...supplies, generator] : [generator, ...supplies]),
    { label: 'Attach a load', icon: 'load', action: add('loads', 'r') },
    { label: 'Attach a scope probe', icon: 'meter', action: add('instruments', 'scope10') },
    '-',
    { label: 'Use as ground', icon: 'ground', disabled: net === app.state.ground, action: () => editBench((b) => { b.ground = net; }).catch(report) },
    { label: 'Add a check', icon: 'check', action: () => openTab('checks', { expr: `V(${net})` }) },
    { label: 'Copy the name', icon: 'copy', action: () => navigator.clipboard.writeText(net).then(() => toast('ok', 'Copied.'), () => toast('warning', 'The browser does not permit it.')) },
    { label: 'Select in KiCad', icon: 'link', disabled: app.link.status !== 'on', action: () => showInKiCad({ kind: 'net', net }) },
  ]);
}

// ---- panels ----------------------------------------------------------------------------------------------------------------------------

const TEXT_FIELD = 'textarea, input:not([type=checkbox], [type=radio], [type=range], [type=file], [type=button])';
const LIST_OPEN = 5000; // ms, see listOpen()
let edited = null; // the text field with a text that is not in use yet, or the select that the user opened
let touched = 0; // the time of the last press or key on a select
let restoring = false;

function onSelect(select) {
  edited = select;
  touched = performance.now();
}

addEventListener('input', (e) => { if (e.target.matches?.(TEXT_FIELD)) edited = e.target; }, true);
addEventListener('pointerdown', (e) => { const select = e.target.closest?.('select'); if (select) onSelect(select); }, true);
for (const end of ['change', 'focusout']) addEventListener(end, (e) => { if (e.target === edited) edited = null; }, true);
addEventListener('keydown', (e) => {
  const el = e.target;
  if (el.tagName === 'SELECT' && e.key !== 'Tab') onSelect(el);
  else if (el.tagName === 'INPUT' && e.key === 'Enter') setTimeout(() => { if (edited === el && !el.classList.contains('wrong')) edited = null; });
}, true);

/**
 * True while the list of a select is open. A select tells nothing when the user leaves its list without a change.
 * An older browser does not know :open. There the list counts as open for some seconds after the last press or key.
 */
const listOpen = (select) => (CSS.supports('selector(:open)') ? select.matches(':open') : select === edited && performance.now() - touched < LIST_OPEN);

/** True while the user types in root or has a list open there: a redraw would take the text away. */
function isEditing(root) {
  const el = document.activeElement;
  if (!el || !root.contains(el)) return false;
  return el.tagName === 'SELECT' ? listOpen(el) : el === edited || el.matches('[role=combobox][aria-expanded=true]');
}

const nameOf = (el) => el.dataset.key || el.getAttribute('aria-label') || el.title || el.textContent;

/** Do work that makes the content of root new. The place stays, and the control with the focus is found again by its name. */
export function keepPlace(root, work) {
  const el = root.contains(document.activeElement) ? document.activeElement : null;
  const twins = () => [...root.querySelectorAll(el.tagName)].filter((o) => nameOf(o) === name);
  const name = el && nameOf(el);
  const at = el ? twins().indexOf(el) : -1;
  const marks = el?.matches(TEXT_FIELD) ? [el.selectionStart, el.selectionEnd] : null;
  const top = root.scrollTop;
  work();
  root.scrollTop = top;
  const next = at < 0 || root.contains(document.activeElement) ? null : twins()[at];
  if (!next) return;
  restoring = true;
  next.focus({ preventScroll: true });
  restoring = false;
  if (marks) next.setSelectionRange(...marks);
}

/**
 * The drawing of a panel. render() returns its content.
 * draw() draws now: for an action of the user. later() waits while the user types in the panel or holds a mouse button on it: a click needs the same
 * button at both ends. An answer of the server uses later(). wait() can hold that redraw for a panel's own edit.
 * A button that changes its name needs data-key.
 */
export function panel(root, render, wait = () => false) {
  let timer = 0; // the next look at a user who is busy, while a drawing waits
  let presses = 0;
  let held = 0; // the number of the press that holds the panel, or 0
  const draw = () => {
    clearTimeout(timer);
    keepPlace(root, () => root.replaceChildren(...[render()].flat(Infinity).filter(Boolean)));
    pruneFloatingErrors();
  };
  // Look again and again: there are many ways to end the typing, and some fields keep their events for themselves.
  const later = () => {
    clearTimeout(timer);
    if (held || isEditing(root) || wait()) timer = setTimeout(later, 100);
    else draw();
  };
  const release = () => {
    const ended = held;
    setTimeout(() => {
      if (held === ended) held = 0; // on a busy page the next press comes before this timer
    });
  };
  root.addEventListener('pointerdown', () => {
    held = ++presses;
    for (const name of ['pointerup', 'pointercancel', 'dragend']) addEventListener(name, release, { once: true });
  });
  return { draw, later };
}

/** The line of a study that runs: its progress and the button Stop. show(job) changes it. */
function jobRow() {
  let job = null;
  const text = h('span', null, 'Starting...');
  const stop = h('button', { class: 'btn small', type: 'button', disabled: true, onclick: () => stopJob(job.id) }, 'Stop');
  const row = h('div', { class: 'progress-row' }, text, stop);
  row.show = (next) => {
    job = next;
    stop.disabled = false;
    const label = (job.text || '').replace(/\.$/, '');
    if (job.total === 1) { // a share from 0 to 1, not a number of steps
      text.textContent = `${label ? `${label}, ` : ''}${Math.round(100 * job.done)}\u00a0%`;
      return;
    }
    const count = job.total ? `${Math.round(job.done)} of ${Math.round(job.total)}` : '';
    text.textContent = label && count && !/\d/.test(label) ? `${label} (${count})` : label || count || 'Running...';
  };
  return row;
}

/** Run a study of a panel. state.row is its line while it runs, state.error the text of a failure. draw: later() of the panel, because the user can type when the study ends. Resolves to the job, or to null. */
export async function runStudy(state, draw, path, body) {
  state.error = '';
  state.row = jobRow();
  draw();
  try {
    return await runJob(path, body, { progress: state.row.show });
  } catch (error) {
    if (!error.stopped) state.error = error.message || String(error);
    return null;
  } finally {
    state.row = null;
    draw();
  }
}

/** Take an entry out of a list of the bench. It is found by its content: its place can be another one now. */
export function dropEntry(list, entry) {
  const at = list.findIndex((e) => JSON.stringify(e) === JSON.stringify(entry));
  if (at >= 0) list.splice(at, 1);
  return at >= 0;
}

const NON_NEGATIVE = new Set(['ohm', 'F', 'H', 's', 'Hz', 'W']);
let numberErrors = 0;
const floatingErrors = new Map();

function positionFloatingError(input, err) {
  const box = input.getBoundingClientRect();
  err.style.left = `${Math.max(4, Math.min(box.left, innerWidth - err.offsetWidth - 6))}px`;
  err.style.top = `${box.bottom + err.offsetHeight + 8 <= innerHeight ? box.bottom + 4 : Math.max(4, box.top - err.offsetHeight - 4)}px`;
}

function pruneFloatingErrors() {
  for (const [input, err] of floatingErrors) {
    if (!input.isConnected) {
      err.remove();
      floatingErrors.delete(input);
    } else {
      positionFloatingError(input, err);
    }
  }
}

addEventListener('resize', pruneFloatingErrors);
addEventListener('scroll', pruneFloatingErrors, true);

/**
 * A box for a number with a unit. onChange gets a number, or a text such as "{2*K}".
 * value: a number or such a text. empty: the text for no value (then onChange can get null).
 * unit: a string or a getter. A getter can return null while the unit is not known. Edits wait for the unit.
 */
export function numberBox({ value = null, unit = '', title = '', onChange, empty = null, digits = 5, min = undefined, max = Infinity, minOpen = false, minError = '', showUnit = true, examples = '', draft = null, onDraft = null, raw = null, rawUnit = null, onAccept = null, deferBlurTo = null }) {
  const dynamic = typeof unit === 'function';
  const getUnit = dynamic ? unit : () => unit;
  const floorFor = (name) => min === undefined ? (NON_NEGATIVE.has(canonicalUnit(name)) ? 0 : -Infinity) : min;
  const plain = typeof value === 'string' ? parseNumber(value, getUnit()) : NaN; // a bench file can hold "50m"
  let present = Number.isNaN(plain) ? value : plain;
  let hasPendingDraft = draft !== null;
  let acceptedRaw = raw;
  let acceptedUnit = rawUnit;
  const show = () => (typeof present === 'string' ? present : present === null || present === undefined ? '' : fmt(present, showUnit ? getUnit() : '', digits));
  const input = h('input', { class: 'number', type: 'text', inputmode: 'text', spellcheck: 'false', autocomplete: 'off', title, 'aria-label': title, value: draft !== null ? draft : show(), placeholder: empty ?? '' });
  let errEl = null;
  const placeError = () => {
    if (!errEl || !input.isConnected) return;
    if (input.closest('#analysis')) {
      errEl.classList.add('floating');
      if (errEl.parentElement !== document.body) document.body.append(errEl);
      floatingErrors.set(input, errEl);
      positionFloatingError(input, errEl);
      return;
    }
    errEl.classList.remove('floating');
    floatingErrors.delete(input);
    const tune = input.parentElement?.classList.contains('tune') ? input.parentElement : null;
    const range = tune?.querySelector('input[type="range"]');
    if (range) tune.insertBefore(errEl, range);
    else if (input.nextSibling !== errEl) input.after(errEl);
  };
  const wrong = (text) => {
    input.classList.toggle('wrong', Boolean(text));
    input.title = text || title;
    if (!text) {
      input.removeAttribute('aria-invalid');
      input.removeAttribute('aria-describedby');
      if (errEl) {
        errEl.remove();
        floatingErrors.delete(input);
        errEl = null;
      }
      return;
    }
    input.setAttribute('aria-invalid', 'true');
    if (!errEl) {
      const id = `num-err-${++numberErrors}`;
      errEl = h('div', { class: 'error-inline number-error', role: 'alert', id });
      input.setAttribute('aria-describedby', id);
    }
    errEl.textContent = text;
    placeError();
  };
  const commit = (name) => {
    const text = input.value.trim();
    if (text === '' && empty !== null) {
      wrong('');
      hasPendingDraft = false;
      acceptedRaw = null;
      acceptedUnit = name;
      onDraft?.(null);
      onAccept?.(null, name);
      if (present !== null) onChange((present = null));
      return true;
    }
    if (text.startsWith('{')) {
      wrong('');
      hasPendingDraft = false;
      acceptedRaw = text;
      acceptedUnit = name;
      onDraft?.(null);
      onAccept?.(text, name);
      if (text !== present) onChange((present = text));
      return true;
    }
    const { value: number, error } = checkNumber(text, name, examples);
    const floor = floorFor(name);
    if (Number.isNaN(number)) wrong(error);
    else if (minOpen && number <= floor) wrong(minError || `The value must be above ${editText(floor)}.`);
    else if (number < floor || number > max) wrong(`The value must be ${Number.isFinite(max) ? `between ${editText(floor)} and ${editText(max)}` : `${editText(floor)} or more`}.`);
    else {
      wrong('');
      hasPendingDraft = false;
      acceptedRaw = text;
      acceptedUnit = name;
      onDraft?.(null);
      onAccept?.(text, name);
      if (number !== present) onChange((present = number));
      return true;
    }
    onDraft?.(input.value);
    return false;
  };
  let before = dynamic ? show() : '';
  const display = () => {
    input.value = show();
    if (dynamic) before = input.value;
  };
  input.hasDraft = () => hasPendingDraft || input.value !== before || input.classList.contains('wrong');
  input.addEventListener('input', () => {
    hasPendingDraft = input.value !== before;
    onDraft?.(hasPendingDraft ? input.value : null);
  });
  input.addEventListener('focus', () => {
    if (dynamic ? !input.hasDraft() : !input.classList.contains('wrong')) input.value = before = editText(present, getUnit());
    input.select();
  });
  input.addEventListener('blur', (e) => {
    if (deferBlurTo?.(e.relatedTarget)) return;
    const name = getUnit();
    if (name !== null && (!input.hasDraft() || commit(name))) {
      wrong('');
      display();
    }
  });
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      const name = getUnit();
      if (name !== null && (!input.hasDraft() || commit(name))) {
        wrong('');
        input.value = before = editText(present, name);
        input.select();
      }
    } else if (e.key === 'Escape') {
      input.value = before;
      hasPendingDraft = false;
      onDraft?.(null);
      wrong('');
      input.blur();
    } else if ((e.key === 'ArrowUp' || e.key === 'ArrowDown') && typeof present !== 'string') {
      const name = getUnit();
      if (name === null) return;
      const number = parseNumber(input.value, name);
      if (Number.isNaN(number)) return;
      const step = 10 ** (Math.floor(Math.log10(Math.abs(number) || 1)) - 1);
      const next = Number((number + (e.key === 'ArrowUp' ? step : -step)).toPrecision(6));
      if (next >= floorFor(name) && next <= max) {
        input.value = editText(next, name);
        commit(name);
        before = input.value;
      }
    } else return;
    e.stopPropagation();
    e.preventDefault();
  });
  input.setValue = (next) => {
    present = next;
    if (document.activeElement !== input) {
      wrong('');
      display();
    }
  };
  input.validate = () => {
    const name = getUnit();
    if (name === null) return false;
    if (dynamic) {
      if (input.hasDraft()) {
        if (!commit(name)) return false;
      } else if (acceptedRaw !== null && acceptedUnit !== null && acceptedUnit !== name) {
        input.value = acceptedRaw;
        if (!commit(name)) return false;
      }
      if (document.activeElement === input) before = input.value;
      else display();
    } else if (input.classList.contains('wrong') || document.activeElement === input || input.value !== show()) return commit(name);
    return true;
  };
  return input;
}

/**
 * A slider with a number box for a value that setValue can change.
 * item: an entry of state.tunables or of part.params: {path, label, value, raw, unit, low, high, log, set}.
 * onReset: show a button that gives the value of the schematic back.
 */
export function slider(item, { onReset = null } = {}) {
  const steps = 1000;
  const low = item.log ? Math.max(item.low, item.high * 1e-9) : item.low;
  const toPlace = (v) => Math.round(steps * Math.min(1, Math.max(0, item.log ? Math.log(Math.max(v, low) / low) / Math.log(item.high / low) : (v - low) / (item.high - low || 1))));
  const fromPlace = (p) => Number((item.log ? low * (item.high / low) ** (p / steps) : low + ((item.high - low) * p) / steps).toPrecision(3));
  const formula = typeof item.raw === 'string' && item.raw.trim().startsWith('{');
  const label = item.label || item.name;
  const range = h('input', { type: 'range', min: 0, max: steps, value: toPlace(item.value), 'aria-label': label, disabled: formula, title: formula ? 'A formula sets this value.' : `${fmt(low, item.unit)} to ${fmt(item.high, item.unit)}` });
  const paint = () => range.style.setProperty('--at', `${(100 * range.value) / steps}%`);
  const box = numberBox({
    value: formula ? item.raw : item.value, unit: item.unit, title: label,
    onChange: (v) => {
      if (typeof v === 'number') range.value = toPlace(v);
      paint();
      setValue(item.path, v);
    },
  });
  let holding = false;
  const hold = (h_) => {
    if (h_ === holding) return;
    holding = h_;
    holdState(h_);
  };
  range.addEventListener('pointerdown', () => hold(true));
  for (const name of ['pointerup', 'pointercancel', 'change', 'blur']) range.addEventListener(name, () => hold(false));
  range.addEventListener('input', () => {
    const value = fromPlace(Number(range.value));
    paint();
    box.setValue(value);
    setValue(item.path, value);
  });
  paint();
  return h('div', { class: 'tune', data: { path: item.path } }, h('label', { title: item.path }, label), box,
    onReset && h('button', { class: 'btn quiet icon-only', title: 'Back to the value of the schematic', onclick: onReset }, icon('reset')), range);
}

let pickers = 0;

/**
 * A field with a list to choose from and a filter. options(): [{value, label, hint}]. free: other texts are good too.
 * onChange gets the value.
 */
export function picker({ value = '', options, onChange, title = '', placeholder = '', free = false }) {
  const id = `list-${++pickers}`;
  let present = value;
  let list = null;
  let shown = [];
  let at = -1;
  const labelOf = (v) => options().find((o) => o.value === v)?.label ?? v;
  const input = h('input', { class: 'picker', type: 'text', role: 'combobox', 'aria-expanded': 'false', 'aria-label': title, title, placeholder, spellcheck: 'false', autocomplete: 'off', value: labelOf(value) });
  const close = () => {
    list?.remove();
    list = null;
    input.setAttribute('aria-expanded', 'false');
    input.removeAttribute('aria-activedescendant');
  };
  const settle = (text) => { // the focus can stay here, but the user types no more
    close();
    if (edited === input) edited = null;
    input.value = text;
  };
  const choose = (option) => {
    settle(option.label);
    input.classList.remove('wrong');
    if (option.value !== present) onChange((present = option.value));
  };
  const mark = (index) => {
    at = index;
    [...list.children].forEach((c, i) => c.classList.toggle('at', i === index));
    list.children[index]?.scrollIntoView({ block: 'nearest' });
    if (shown[index]) input.setAttribute('aria-activedescendant', `${id}-${index}`);
  };
  const draw = (filter) => {
    const words = filter.toLowerCase().split(/\s+/).filter(Boolean);
    shown = options().filter((o) => words.every((w) => `${o.label} ${o.value} ${o.hint || ''}`.toLowerCase().includes(w))).slice(0, 200);
    if (!list) {
      list = h('div', { class: 'picker-list', role: 'listbox', id });
      (input.closest('dialog') || document.body).append(list);
      input.setAttribute('aria-expanded', 'true');
      input.setAttribute('aria-controls', id);
    }
    list.replaceChildren(...shown.map((o, i) => h('div', { role: 'option', id: `${id}-${i}`, 'aria-selected': String(o.value === present), class: o.value === present && 'on', onpointerdown: (e) => { e.preventDefault(); choose(o); } }, h('span', null, o.label), o.hint && h('small', null, o.hint))));
    if (!shown.length) list.append(h('p', { class: 'hint' }, free ? 'No entry. Press Enter to use the text.' : 'No entry with this text.'));
    const box = input.getBoundingClientRect();
    const below = innerHeight - box.bottom;
    list.style.left = `${box.left}px`;
    list.style.minWidth = `${box.width}px`;
    list.style.maxHeight = `${Math.min(320, Math.max(below, box.top) - 12)}px`;
    list.style.top = below > 180 || below > box.top ? `${box.bottom + 2}px` : '';
    list.style.bottom = below > 180 || below > box.top ? '' : `${innerHeight - box.top + 2}px`;
    mark(Math.max(0, shown.findIndex((o) => o.value === present)));
  };
  input.addEventListener('focus', () => {
    input.select();
    if (!restoring) draw('');
  });
  input.addEventListener('input', () => draw(input.value));
  input.addEventListener('click', () => list || draw(''));
  input.addEventListener('blur', () => {
    close();
    const text = input.value.trim();
    if (text === labelOf(present)) return;
    const exact = options().find((o) => o.label === text || o.value === text);
    if (exact) choose(exact);
    else if (free && text) onChange((present = text));
    else input.value = labelOf(present);
  });
  input.addEventListener('keydown', (e) => {
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      if (!list) draw('');
      else if (shown.length) mark((at + (e.key === 'ArrowDown' ? 1 : -1) + shown.length) % shown.length);
    } else if (e.key === 'Enter') {
      const text = input.value.trim();
      if (list && shown[at]) choose(shown[at]);
      else if (free && text) {
        close();
        if (text !== present) onChange((present = text));
      }
    } else if (e.key === 'Escape' && list) settle(labelOf(present));
    else return;
    e.preventDefault();
    e.stopPropagation();
  });
  input.setValue = (next) => {
    present = next;
    if (document.activeElement !== input) input.value = labelOf(next);
  };
  return input;
}

/** The nets as entries for picker(). ground: add an entry for the ground net with the value "". */
export function netOptions({ ground = false } = {}) {
  const list = allNets().map((net) => ({ value: net, label: netLabel(net), hint: `${pinsOfNet(net).length} pins` }));
  return ground ? [{ value: '', label: 'ground', hint: app.state.ground || 'no ground net' }, ...list] : list;
}
