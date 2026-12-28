// Parts tab: searchable part list, part detail with live pins, sliders, tolerance, and model chooser.

import { act, api, app, currentOf, fmt, fmtFlow, fmtVolts, h, icon, lostWord, netLabel, numberBox, on, ownValue, panel, partOf, picker, report, select, setPart, setValue, slider, toast, voltageOf } from './core.js';
import { starred, toggleStar } from './tune.js';

let rootEl = null;
let view = null; // the drawing of this tab, see panel() in core.js
let detailRef = null; // the part on show; null: the list
let listTop = 0; // the place in the list, for the way back from a part
let searchText = '';
let filterMode = 'all';

// Model chooser UI state kept across state redraws.
let modelMode = 'auto';
let modelError = '';
let everywhere = false;
let ltspiceQuery = '';
let ltspiceRows = null; // null: no answer yet
let ltspiceTimer = null;
let ltspiceRead = false;
let searches = 0; // the number of the newest search: the answer of an older one does not count
let searching = false;
let paintModels = () => {}; // draws the list of the models that the search found
let modelFiles = null;
let modelFilesFor = ''; // the part whose fitting chips have a mark in the list
let modelFilesLoading = false;
const sent = new Map(); // for each part, {model, slow}: the newest model that the server does not have yet. slow: the page says that it takes a while
let logicPin = ''; // "U1.4": the pin whose box for logic is open and still empty
let spiceDraft = '';
let stubAmps = 0.01;
const MODEL_ENDINGS = '.lib,.sub,.mod,.cir,.mdl,.spice,.spi,.sp,.ckt,.inc,.txt,.bjt,.mos,.jft,.dio,.s1p,.s2p,.s3p,.s4p,.s5p,.s6p,.s7p,.s8p,.ts,.ibs,.ibis';
const MARKS = { chip: ['pins fit', 'This chip has the pin numbers of the part.'], touchstone: ['fits the data', 'The data in the file has this form.'] };
const CORNERS = { typical: 'Typical', slow: 'Slow: weak drivers', fast: 'Fast: strong drivers' };
const PIN_STATES = { off: 'Off', low: 'Low', high: 'High', clock: 'Clock' };
let lastModelRef = null;
const pinLive = new Map();

const ORIGIN_LABELS = {
  ideal: 'ideal',
  generic: 'typical',
  vendor: 'schematic',
  schematic: 'schematic',
  kicad: 'schematic',
  file: 'file',
  ltspice: 'LTspice',
  spice: 'own text',
  user: 'own text',
  open: 'left out',
  stub: 'load only',
};

const ORIGIN_BADGE = {
  generic: 'warn',
  open: '',
  stub: 'warn',
  ltspice: 'good',
  file: 'good',
  spice: 'good',
  user: 'good',
  vendor: 'good',
  schematic: 'good',
  kicad: 'good',
};

function originLabel(origin) {
  return ORIGIN_LABELS[origin] || origin || 'no model';
}

function isChanged(part) {
  return part.params.some((p) => p.set) || Object.keys(part.entry || {}).length > 0;
}

const isRdcGuess = (n) => /DC resistance \(RDC\) is a guess/i.test(n);
const rdcIsSet = (part) => Boolean(part.params?.some((p) => p.name === 'RDC' && p.set));
const hasRdcGuess = (part) => !rdcIsSet(part) && Boolean(part.notes?.some(isRdcGuess));
const visibleNotes = (part) => (part.notes || []).filter((n) => !(isRdcGuess(n) && rdcIsSet(part)));

function matchesFilter(part) {
  if (filterMode === 'problem') return Boolean(part.issue || hasRdcGuess(part));
  if (filterMode === 'generic') return part.origin === 'generic';
  if (filterMode === 'nomodel') return !part.origin || part.origin === 'open' || part.origin === 'stub' || part.origin === 'none' || part.origin === 'missing';
  if (filterMode === 'changed') return isChanged(part);
  return true;
}

function nomodelRank(part) {
  if (part.issue) return 0;
  return part.kind === 'connector' || part.kind === 'excluded' ? 2 : 1;
}

function filterParts() {
  const q = searchText.trim().toLowerCase();
  const words = q ? q.split(/\s+/) : [];
  const out = (app.state?.parts || []).filter((p) => {
    if (!matchesFilter(p)) return false;
    if (!words.length) return true;
    const hay = `${p.ref} ${p.value} ${p.part} ${p.title} ${p.description} ${p.origin} ${p.issue}`.toLowerCase();
    return words.every((w) => hay.includes(w));
  });
  if (filterMode === 'nomodel') out.sort((a, b) => nomodelRank(a) - nomodelRank(b));
  return out;
}

/** The value that the simulation uses. A value of the bench has the accent colour. */
const valueText = (part) => (ownValue(part) ? h('span', { class: 'own-value' }, ownValue(part)) : part.value);

function renderListRows(tbody, moreEl) {
  const matched = filterParts();
  const shown = matched.slice(0, 300);
  tbody.replaceChildren(...shown.map((p) => h('tr', {
    class: ['link', app.sel?.ref === p.ref && 'marked'],
    data: { ref: p.ref },
    tabindex: '0',
    onclick: () => openDetail(p.ref),
    onkeydown: (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        openDetail(p.ref);
      }
    },
  },
  h('td', { class: 'part-ref' }, p.ref),
  h('td', { class: 'part-val', title: ownValue(p) ? `The schematic has ${p.value}` : p.value }, valueText(p)),
  h('td', null, h('span', { class: ['badge', ORIGIN_BADGE[p.origin] || ''] }, originLabel(p.origin))),
  h('td', { class: 'part-flag' }, (p.issue || hasRdcGuess(p)) ? h('span', { title: p.issue || p.notes.find(isRdcGuess) }, icon('warn')) : null))));

  const extra = matched.length - shown.length;
  moreEl.hidden = extra <= 0;
  moreEl.textContent = extra > 0 ? `${extra} more: use the search.` : '';
  if (!matched.length) {
    tbody.append(h('tr', null, h('td', { colspan: 4, class: 'hint' }, 'No matching parts.')));
  }
}

function renderList() {
  const tbody = h('tbody');
  const moreEl = h('p', { class: 'parts-more', hidden: true });
  renderListRows(tbody, moreEl);

  const search = h('input', {
    type: 'search',
    placeholder: 'Search parts',
    'aria-label': 'Search parts',
    value: searchText,
    oninput: (e) => {
      searchText = e.target.value;
      renderListRows(tbody, moreEl);
    },
  });
  const filter = h('select', {
    'aria-label': 'Filter parts',
    value: filterMode,
    onchange: (e) => {
      filterMode = e.target.value;
      renderListRows(tbody, moreEl);
    },
  }, [
    ['all', 'All'],
    ['problem', 'With a problem'],
    ['generic', 'Generic model'],
    ['nomodel', 'No model'],
    ['changed', 'Changed'],
  ].map(([val, label]) => h('option', { value: val, selected: val === filterMode }, label)));

  return h('div', { class: 'group' },
    h('header', null, h('h3', null, 'Parts')),
    h('div', { class: 'parts-bar' }, search, filter),
    h('table', { class: 'parts-table' },
      h('thead', null, h('tr', null, h('th', null, 'Part'), h('th', null, 'Value'), h('th', null, 'Model'), h('th', null, ''))),
      tbody),
    moreEl);
}

function syncModelState(part) {
  if (lastModelRef === part.ref) return;
  lastModelRef = part.ref;
  modelError = '';
  everywhere = part.rule;
  const m = part.entry?.model;
  if (!m) modelMode = 'auto';
  else if (m.type === 'ltspice') modelMode = 'ltspice';
  else if (m.type === 'file') modelMode = 'file';
  else if (m.type === 'spice') {
    modelMode = 'spice';
    spiceDraft = m.text || '';
  } else if (m.type === 'open') modelMode = 'open';
  else if (m.type === 'short') modelMode = 'short';
  else if (m.type === 'stub') {
    modelMode = 'stub';
    stubAmps = typeof m.amps === 'number' ? m.amps : 0.01;
  } else modelMode = 'auto';

  ltspiceQuery = m?.type === 'ltspice' ? m.name || '' : ['R', 'C', 'L'].includes(part.kind) ? '' : part.value;
  ltspiceRows = null;
  searching = false;
  searches += 1;
}

/** Show a part, or the list (null). The list keeps its place, and the keyboard goes on where it was. */
function openDetail(ref) {
  const from = detailRef;
  if (!from) listTop = rootEl.scrollTop;
  detailRef = ref && partOf(ref) ? ref : null;
  modelError = '';
  view.draw();
  if (detailRef) select({ kind: 'part', ref: detailRef }, 'link'); // the drawings show the part, and "Show in KiCad" takes this one
  if (detailRef === from) return;
  rootEl.scrollTop = detailRef ? 0 : listTop;
  const next = detailRef ? rootEl.querySelector('.part-back') : [...rootEl.querySelectorAll('tr[data-ref]')].find((row) => row.dataset.ref === from);
  next?.focus({ preventScroll: true });
}

function paintPinLive(key) {
  const rec = pinLive.get(key);
  if (!rec) return;
  const v = rec.net ? voltageOf(rec.net) : undefined;
  const i = currentOf(`${rec.ref}.${rec.num}`);
  rec.vEl.textContent = rec.net ? fmtVolts(v, 3, false, lostWord(rec.net)) : '—';
  rec.iEl.textContent = fmtFlow(i, 'A', 3);
}

function limitsText(limits) {
  if (!limits) return '';
  const parts = [];
  if (typeof limits.volts === 'number') parts.push(fmt(limits.volts, 'V', 3));
  if (typeof limits.watts === 'number') parts.push(fmt(limits.watts, 'W', 3));
  if (typeof limits.amps === 'number') parts.push(fmt(limits.amps, 'A', 3));
  return parts.join(', ');
}

function presentModelSentence(part) {
  if (part.kind === 'excluded') return 'Excluded from simulation.';
  const m = part.entry?.model;
  if (m?.type === 'ltspice') return `Uses LTspice model ${m.name}.`;
  if (m?.type === 'file' && /\.(s\d+p|ts)$/i.test(m.path)) return `Uses the S-parameters of ${m.path}.`;
  if (part.mapping?.chip) return `Uses the chip ${part.mapping.chip.name} of the IBIS file ${m.path}.`;
  if (m?.type === 'file') return `Uses model ${m.name || 'from file'} from ${m.path}.`;
  if (m?.type === 'spice') return 'Uses own SPICE text.';
  if (m?.type === 'open') return 'Left open (not fitted).';
  if (m?.type === 'short') return 'Replaced by a short.';
  if (m?.type === 'stub') return `Modelled as a ${fmt(m.amps, 'A', 3)} load on the supply pins.`;
  const map = {
    ideal: 'Uses an ideal model.',
    generic: 'Uses a typical model from KiSpice.',
    vendor: 'Uses the model attached in the schematic.',
    schematic: 'Uses the model attached in the schematic.',
    kicad: 'Uses the SPICE values of the schematic.',
    file: 'Uses a model from a project file.',
    ltspice: 'Uses a model from the LTspice library.',
    spice: 'Uses custom SPICE text.',
    open: 'Left open (not fitted).',
    stub: 'Modelled as a load on the supply pins.',
  };
  if (part.origin === 'open' && part.issue) return 'No model. The pins are open.';
  return map[part.origin] || 'No simulation model is assigned.';
}

/** Give a part another model. A model from S-parameters can take some seconds. The page says what it waits for, and the user can go on with other parts. */
async function applyPartModel({ ref }, model) {
  const mine = { model, slow: false };
  modelError = '';
  sent.set(ref, mine);
  const timer = setTimeout(() => {
    mine.slow = true;
    view.later();
  }, 300);
  let failed = '';
  try {
    await setPart(ref, { model }, everywhere);
  } catch (err) {
    failed = err.message || String(err);
  }
  clearTimeout(timer);
  if (sent.get(ref) === mine) sent.delete(ref); // the end of an older change does not count
  if (failed && detailRef !== ref) toast('error', `${ref}: ${failed}`);
  else if (failed) modelError = failed;
  else if (lastModelRef === ref) lastModelRef = null;
  view.later();
}

/** Search the LTspice library. Only the list of the results changes, so that the user can go on typing. */
async function searchLtspice() {
  const mine = ++searches;
  searching = true;
  let rows;
  try {
    rows = await api('GET', `/api/models/search?q=${encodeURIComponent(ltspiceQuery)}`);
  } catch (err) {
    rows = err;
  }
  if (mine !== searches) return;
  searching = false;
  ltspiceRead = true;
  ltspiceRows = rows;
  paintModels();
}

/** What the list of the LTspice models shows. */
function ltspiceItems(part) {
  if (ltspiceRows === null) return [h('p', { class: 'hint' }, ltspiceRead ? 'Searching...' : 'Reading the LTspice library, only the first time.')];
  if (ltspiceRows instanceof Error) return [h('p', { class: 'error-inline' }, ltspiceRows.message)];
  if (!ltspiceRows.length) return [h('p', { class: 'hint' }, 'No model has this name. Try a shorter name, or download the SPICE model from the maker and choose From a file.')];
  return ltspiceRows.slice(0, 60).map((m) => {
    const blocked = m.status !== 'text';
    return h('button', { class: 'model-item', type: 'button', disabled: blocked, onclick: () => applyPartModel(part, { type: 'ltspice', name: m.name }) },
      h('span', { class: 'grow' }, h('strong', null, m.name), m.description && h('small', null, m.description),
        (m.model !== m.name || m.params) && h('small', null, `Model ${m.model}${m.params ? ` with ${m.params}` : ''}`),
        ['encrypted', 'binary'].includes(m.status) && h('small', { class: 'warn' }, 'only LTspice can run this file'),
        m.status === 'missing' && h('small', { class: 'warn' }, 'LTspice has no model file for this symbol'),
        m.status === 'text' && m.problem && h('small', { class: 'warn', title: m.problem }, 'KiSpice has no translation for this model')),
      m.pins?.length > 0 && h('span', { class: 'badge' }, `${m.pins.length} pins`));
  });
}

async function loadModelFiles(ref) {
  modelFilesLoading = true;
  try {
    modelFiles = await api('GET', `/api/models/files?ref=${encodeURIComponent(ref)}`);
  } catch (err) {
    modelError = err.message || String(err);
    modelFiles = [];
  } finally {
    modelFilesFor = ref;
    modelFilesLoading = false;
    view.later();
  }
}

function fileToBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const result = String(reader.result || '');
      const comma = result.indexOf(',');
      resolve(comma >= 0 ? result.slice(comma + 1) : result);
    };
    reader.onerror = () => reject(new Error('Could not read the file.'));
    reader.readAsDataURL(file);
  });
}

async function uploadModelFile(file) {
  modelError = '';
  try {
    const data = await fileToBase64(file);
    const added = await api('POST', '/api/upload', { name: file.name, data });
    if (added.error) toast('warning', `${file.name}: ${added.error}`);
    else toast('ok', `Added ${file.name}.`);
    await loadModelFiles(modelFilesFor);
  } catch (err) {
    modelError = err.message || String(err);
    view.later();
  }
}

/** The model of a part with the changes that are on their way. A second change must not take the first one back. */
const newestModel = ({ ref }) => (sent.has(ref) ? sent.get(ref).model : partOf(ref)?.entry?.model) || {};

/** The name of a pin, with a line over the letters that KiCad has in ~{ }. */
const pinName = (name) => name.split(/~\{([^{}]*)\}/).map((text, i) => (i % 2 ? h('span', { class: 'over' }, text) : text));
const lettersOf = (name) => name.replace(/[^\w+-]|_/g, '').toUpperCase();

/** The chip of an IBIS file: its corner, and for each pin the buffer, the supply and what it does. */
function renderChip(part) {
  const chip = part.mapping?.chip;
  if (!chip) return null;
  const own = (key, row) => part.entry?.model?.[key]?.[row.pin] !== undefined;
  const words = (row) => ({ ...PIN_STATES, ...(row.pair && { opposite: `Opposite of ${row.pair}` }) });
  const isLogic = (row) => (row.drives || row.wrong) && (logicPin === `${part.ref}.${row.pin}` || !Object.hasOwn(words(row), row.state));

  /** Change a setting of a pin. "": KiSpice chooses again. */
  const change = (key, row, value) => {
    const now = newestModel(part);
    const table = { ...now[key], [row.pin]: value };
    if (!value) delete table[row.pin];
    logicPin = '';
    applyPartModel(part, { ...now, [key]: table });
  };

  /** A list for a setting of a pin. A choice of the user has the accent colour, and the entry Automatic takes it back. */
  const choice = (key, row, title, options, value, onchange = (e) => change(key, row, e.target.value)) => h('select', {
    class: own(key, row) && 'own-value', 'aria-label': `${title} of the pin ${row.pin}`, title: options.find(([v]) => v === value)?.[1], onchange,
  },
  own(key, row) && h('option', { value: '' }, 'Automatic'),
  options.map(([v, text]) => h('option', { value: v, selected: v === value }, text)));

  const stateOf = (row) => {
    if (!row.drives && !row.wrong) return null;
    const input = chip.rows.find((r) => r.signal && !r.drives);
    const box = h('input', {
      type: 'text', class: ['code', row.wrong && 'wrong'], hidden: !isLogic(row), spellcheck: 'false', autocomplete: 'off', 'aria-label': `Logic of the pin ${row.pin}`,
      placeholder: `!${input?.signal || 2}`, value: Object.hasOwn(words(row), row.state) ? '' : row.state, title: row.state,
      onchange: (e) => change('states', row, e.target.value.trim()),
    });
    const list = choice('states', row, 'State', [...Object.entries(words(row)), ['logic', 'Logic']], isLogic(row) ? 'logic' : row.state, (e) => {
      if (e.target.value !== 'logic') {
        change('states', row, e.target.value);
        return;
      }
      logicPin = `${part.ref}.${row.pin}`;
      box.hidden = false;
      box.focus();
    });
    return [list, box, row.wrong && h('p', { class: 'error-inline' }, row.wrong)];
  };

  // The logic has the names of the chip, so the table shows them where the part has other names.
  const pinOf = (row) => h('td', { title: `${row.pin} ${row.name || row.signal}` }, row.pin, ' ', pinName(row.name || row.signal),
    row.name && !chip.pins.length && lettersOf(row.name) !== lettersOf(row.signal) && h('small', { title: row.signal }, row.signal));
  const buffers = (row) => (chip.choices[row.model] || []).map(([name, text]) => [name, text ? `${text} (${name})` : name]);
  const pinPicker = (row) => {
    const chosen = own('pins', row);
    const options = [...(chosen ? [{ value: '', label: 'Automatic' }] : []), ...chip.pins.map(([number, signal]) => ({ value: number, label: `${number} ${signal}` }))];
    const box = picker({ value: row.chip, options: () => options, placeholder: 'none', title: `Pin of the chip for the pin ${row.pin}`, onChange: (number) => change('pins', row, number) });
    box.classList.toggle('own-value', chosen);
    return box;
  };

  return h('div', { class: 'chip-table' },
    h('div', { class: 'row' }, h('label', { class: 'grow hint', for: 'chip-corner' }, 'Corner of the chip'),
      h('select', { id: 'chip-corner', onchange: (e) => applyPartModel(part, { ...newestModel(part), corner: e.target.value }) },
        chip.corners.map((name) => h('option', { value: name, selected: name === chip.corner }, CORNERS[name] || name)))),
    h('table', null,
      h('thead', null, h('tr', null, h('th', null, 'Pin'), chip.pins.length > 0 && h('th', null, 'Chip'), h('th', null, 'Buffer'), h('th', null, 'State'))),
      h('tbody', null, chip.rows.map((row) => h('tr', null,
        pinOf(row),
        chip.pins.length > 0 && h('td', null, pinPicker(row)),
        h('td', null, row.type,
          buffers(row).length > 0 ? choice('buffers', row, 'Buffer', buffers(row), row.buffer) : h('small', { title: row.buffer }, row.buffer),
          row.supply && chip.supplies.length > 0 && choice('supplies', row, 'Supply', chip.supplies.map((net) => [net, netLabel(net)]), row.supply)),
        h('td', null, stateOf(row)))))),
    chip.rows.some(isLogic) && h('p', { class: 'hint' }, 'Logic of other pins: ! not, & and, | or, ^ one of both, with brackets. “A if !OE” drives only while OE is low.'));
}

function renderPinMapping(part) {
  const map = part.mapping;
  if (!map || !Array.isArray(map.pins) || !Array.isArray(map.rows) || !map.rows.length) return null;
  const kicadPins = part.pins.map((p) => ({ num: p.num, label: p.name ? `${p.num} ${p.name}` : p.num }));

  const updateCell = (rowIdx, colIdx, val) => {
    const now = newestModel(part);
    const rows = (now.pins || map.rows).map((r) => [...r]);
    rows[rowIdx][colIdx] = val;
    applyPartModel(part, { ...now, pins: rows });
  };

  return h('div', { class: 'pin-map' },
    h('p', { class: 'hint', style: { 'margin-bottom': '4px' } }, 'Model pin → pin of the part'),
    map.guess && h('div', { class: 'note warning', style: { 'margin-bottom': '6px' } }, icon('warn'), h('p', null, 'KiSpice guessed this table. Compare it with the data sheet.')),
    h('table', null,
      h('thead', null, h('tr', null, map.pins.map((name) => h('th', null, name)))),
      h('tbody', null, map.rows.map((row, ri) => h('tr', null, row.map((num, ci) => h('td', null,
        h('select', {
          'aria-label': `Model pin ${map.pins[ci]} row ${ri + 1}`,
          value: String(num),
          onchange: (e) => updateCell(ri, ci, e.target.value),
        },
        (map.pins[ci] === map.ground || !num) && h('option', { value: '', selected: !num }, map.pins[ci] === map.ground ? 'ground' : 'none'),
        kicadPins.map((kp) => h('option', { value: kp.num, selected: kp.num === String(num) }, kp.label))))))))));
}

function renderModelSection(part) {
  syncModelState(part);
  const modeSel = h('select', {
    'aria-label': 'Model source',
    value: modelMode,
    onchange: (e) => {
      modelMode = e.target.value;
      modelError = '';
      view.draw();
      const sec = rootEl?.querySelector('.model-section');
      if (sec) {
        const box = sec.getBoundingClientRect();
        const viewBox = rootEl.getBoundingClientRect();
        if (box.bottom > viewBox.bottom || box.top < viewBox.top) {
          const el = box.height <= viewBox.height ? sec : (sec.querySelector('.model-search, textarea, .model-actions, .hint') || sec);
          el.scrollIntoView({ block: 'nearest' });
        }
      }
    },
  }, [
    ['auto', 'Automatic'],
    ['ltspice', 'From the LTspice library'],
    ['file', 'From a file'],
    ['spice', 'SPICE text'],
    ['open', 'Open (not fitted)'],
    ['short', 'Short'],
    ['stub', 'Load on the supply pins'],
  ].map(([val, label]) => h('option', { value: val, selected: val === modelMode }, label)));

  const body = [];
  if (modelMode === 'auto') {
    const hasOwnModel = Boolean(part.entry?.model);
    const valueExamples = { R: '10kΩ', C: '100nF', L: '10µH' };
    const badValue = part.open && part.issue && part.two_pin && valueExamples[part.kind];
    body.push(h('div', { class: 'model-actions' },
      h('button', { class: 'btn small', type: 'button', disabled: !hasOwnModel, onclick: () => applyPartModel(part, null) }, 'Use automatic model')),
    !hasOwnModel && h('p', { class: 'hint' }, badValue
      ? `Correct the part value (for example, ${valueExamples[part.kind]}).`
      : part.open && part.issue
        ? 'KiSpice has no automatic model for this part. Choose From a file or SPICE text.'
        : 'This part already uses the automatic model.'));
  } else if (modelMode === 'ltspice') {
    if (!app.state.ltspice) {
      body.push(h('p', { class: 'hint' }, 'KiSpice did not find LTspice on this computer. Choose From a file or SPICE text, or set KISPICE_LTSPICE to its folder.'));
    } else {
      const qInput = h('input', {
        type: 'search',
        placeholder: 'Search LTspice library',
        'aria-label': 'Search LTspice library',
        value: ltspiceQuery,
        oninput: (e) => {
          ltspiceQuery = e.target.value;
          clearTimeout(ltspiceTimer);
          ltspiceTimer = setTimeout(searchLtspice, 250);
        },
      });
      const list = h('div', { class: 'model-list' });
      paintModels = () => list.replaceChildren(...ltspiceItems(part));
      paintModels();
      body.push(h('div', { class: 'model-search' }, qInput), list);
      if (ltspiceRows === null && !searching) searchLtspice();
    }
  } else if (modelMode === 'file') {
    const fileInput = h('input', {
      type: 'file',
      accept: MODEL_ENDINGS,
      hidden: true,
      onchange: (e) => {
        const f = e.target.files?.[0];
        if (f) uploadModelFile(f);
      },
    });
    body.push(h('div', { class: 'model-actions' },
      fileInput,
      h('button', { class: 'btn small', type: 'button', onclick: () => fileInput.click() }, icon('upload'), 'Add a file'),
      h('span', { class: 'hint' }, 'or drop a file here')));
    if ((modelFiles === null || modelFilesFor !== part.ref) && !modelFilesLoading) loadModelFiles(part.ref);
    if (modelFiles === null) body.push(h('p', { class: 'hint' }, 'KiSpice reads the files.'));
    else {
      const items = [];
      for (const f of modelFiles) {
        const name = f.path.split('/').pop();
        if (f.error) items.push(h('p', { class: 'hint' }, h('strong', null, name), ` ${f.error}`));
        for (const m of f.models) {
          items.push(h('button', {
            class: 'model-item',
            type: 'button',
            onclick: () => applyPartModel(part, { type: 'file', path: f.path, name: m.name }),
          },
          h('span', { class: 'grow' }, h('strong', null, m.text ? m.text[0].toUpperCase() + m.text.slice(1) : m.name), h('small', null, name)),
          m.best && (m.kind !== 'chip' || modelFilesFor === part.ref) && h('span', { class: 'badge good', title: MARKS[m.kind][1] }, MARKS[m.kind][0]),
          m.pins?.length > 0 && h('span', { class: 'badge' }, `${m.pins.length} pins`)));
        }
      }
      body.push(h('div', { class: 'model-list' }, items.length ? items : h('p', { class: 'hint' }, 'No model files added yet.')));
    }
  } else if (modelMode === 'spice') {
    const area = h('textarea', {
      rows: 4,
      placeholder: `R1 {${part.pins[0]?.num ?? 1}} {${part.pins[1]?.num ?? 2}} 2k`,
      'aria-label': 'SPICE text',
      value: spiceDraft,
      oninput: (e) => { spiceDraft = e.target.value; },
    });
    body.push(area, h('p', { class: 'hint' }, 'Write {1} or {VCC} for a pin of the part, or paste a whole .subckt or .model.'), h('div', { class: 'model-actions' },
      h('button', { class: 'btn small primary', type: 'button', onclick: () => applyPartModel(part, { type: 'spice', text: spiceDraft }) }, 'Use this text')));
  } else if (modelMode === 'open') {
    body.push(h('div', { class: 'model-actions' },
      h('button', { class: 'btn small primary', type: 'button', onclick: () => applyPartModel(part, { type: 'open' }) }, 'Set open')));
  } else if (modelMode === 'short') {
    body.push(h('div', { class: 'model-actions' },
      h('button', { class: 'btn small primary', type: 'button', onclick: () => applyPartModel(part, { type: 'short' }) }, 'Set short')));
  } else if (modelMode === 'stub') {
    const ampsBox = numberBox({ value: stubAmps, unit: 'A', title: 'Supply load current', min: 0, onChange: (v) => { if (typeof v === 'number') stubAmps = v; } });
    body.push(h('div', { class: 'model-actions' },
      ampsBox,
      h('button', { class: 'btn small primary', type: 'button', onclick: () => applyPartModel(part, { type: 'stub', amps: stubAmps }) }, 'Use load')));
  }

  const m = part.entry?.model;
  const canMakeSymbol = m && (m.type === 'ltspice' || m.type === 'file') && !/\.ibi?s$/i.test(m.path || '');
  const symbolBtn = canMakeSymbol && h('button', {
    class: 'btn small',
    type: 'button',
    onclick: (e) => act(e.currentTarget, async () => {
      const res = await api('POST', '/api/models/symbol', { ref: part.ref, ...(m.type === 'ltspice' ? { name: m.name } : { file: m.path, name: m.name || '' }) });
      const files = res.files?.length ? ` Files: ${res.files.join(', ')}. Send them together with the project.` : '';
      toast('ok', `Symbol ${res.symbol} created.${files}`);
    }),
  }, 'Make a KiCad symbol');

  const group = h('div', { class: 'group model-drop' },
    h('header', null, h('h3', null, 'Model'), symbolBtn),
    h('div', { class: ['model-section', sent.get(part.ref)?.slow && 'working'] },
      sent.get(part.ref)?.slow
        ? h('p', { class: 'model-wait', role: 'status' }, 'KiSpice computes the new model. This can take some seconds.')
        : h('p', { class: 'hint' }, presentModelSentence(part)),
      modeSel,
      body,
      (modelError || (part.entry?.model?.type === 'spice' && app.op && !app.op.ok && app.op.error)) &&
        h('p', { class: 'error-inline' }, modelError || app.op.error),
      h('label', { class: 'tick' },
        h('input', { type: 'checkbox', checked: everywhere, onchange: (e) => { everywhere = e.target.checked; } }),
        `Use it for all parts with the value ${part.value || part.part}`),
      renderPinMapping(part),
      renderChip(part)));

  group.addEventListener('dragover', (e) => {
    e.preventDefault();
    group.classList.add('dragging');
  });
  group.addEventListener('dragleave', () => group.classList.remove('dragging'));
  group.addEventListener('drop', (e) => {
    e.preventDefault();
    group.classList.remove('dragging');
    const file = e.dataTransfer?.files?.[0];
    if (file) {
      modelMode = 'file';
      uploadModelFile(file);
    }
  });
  return group;
}

/** A check that depends on a guess is "unverified" (the page says "Not proved"). The user can compare the model with the data sheet and trust it. */
function renderTrust(part) {
  if (part.open || part.origin === 'open') return null;
  if (!part.entry?.accept && !part.issue && part.origin !== 'generic' && part.origin !== 'stub') return null;
  return h('label', { class: 'tick', title: `Without it, a check that depends on ${part.ref} is "Not proved".` },
    h('input', { type: 'checkbox', checked: Boolean(part.entry?.accept), onchange: (e) => setPart(part.ref, { accept: e.target.checked || null }).catch(report) }),
    'I compared this model with the data sheet: checks can pass with it');
}

function renderDetail(part) {
  pinLive.clear();
  const stars = new Set(starred());

  const backBtn = h('button', { class: 'btn quiet small part-back', type: 'button', onclick: () => openDetail(null) }, icon('left'), 'All parts');

  const stateBtns = part.states?.length > 0 && h('div', { class: 'part-states' },
    h('span', { class: 'hint' }, 'State'),
    h('div', { class: 'seg' }, part.states.map((st) => h('button', {
      type: 'button',
      'aria-pressed': String(st === part.state),
      onclick: () => setPart(part.ref, { state: st }).catch(report),
    }, st))));

  const head = h('div', { class: 'group' },
    h('header', null, backBtn),
    h('div', { class: 'part-head' },
      h('strong', null, part.ref),
      h('span', { class: 'part-value' }, valueText(part)),
      ownValue(part) && h('span', { class: 'hint' }, `schematic ${part.value}`),
      h('span', { class: ['badge', ORIGIN_BADGE[part.origin] || ''] }, originLabel(part.origin))),
    part.title && h('p', { class: 'part-title' }, part.title),
    part.description && part.description !== part.title && h('p', { class: 'hint' }, part.description),
    part.issue && h('div', { class: 'note warning', style: { 'margin-top': '8px' } }, icon('warn'), h('p', null, part.issue)),
    visibleNotes(part).length > 0 && h('div', { class: 'part-notes' }, visibleNotes(part).map((n) => (isRdcGuess(n)
      ? h('div', { class: 'note warning', style: { 'margin-top': '8px' } }, icon('warn'), h('p', null, n))
      : h('p', { class: 'hint' }, n)))),
    renderTrust(part),
    stateBtns);

  const pinRows = part.pins.map((pin) => {
    const vEl = h('td', { class: 'num' });
    const iEl = h('td', { class: 'num' });
    const key = `${part.ref}.${pin.num}`;
    pinLive.set(key, { ref: part.ref, num: pin.num, net: pin.net, vEl, iEl });
    paintPinLive(key);
    return h('tr', null,
      h('td', null, pin.num),
      h('td', null, pin.name ? pinName(pin.name) : '—'),
      h('td', null, pin.net ? h('button', { class: 'ref', type: 'button', onclick: () => select({ kind: 'net', net: pin.net }, 'link') }, netLabel(pin.net)) : '—'),
      vEl,
      iEl);
  });

  const pinsGroup = h('div', { class: 'group' },
    h('header', null, h('h3', null, 'Pins')),
    h('table', null,
      h('thead', null, h('tr', null, h('th', null, 'Pin'), h('th', null, 'Name'), h('th', null, 'Net'), h('th', { class: 'num' }, 'Voltage'), h('th', { class: 'num' }, 'Current'))),
      h('tbody', null, pinRows)));

  const tol = typeof part.limits?.tolerance === 'number' ? Number((part.limits.tolerance * 100).toPrecision(5)) : null;
  const tolBox = numberBox({
    value: tol,
    unit: '%',
    title: `${part.ref} tolerance`,
    empty: 'default',
    min: 0,
    max: 100,
    onChange: (v) => setPart(part.ref, { tolerance: typeof v === 'number' ? v / 100 : null }).catch(report),
  });
  const limText = limitsText(part.limits);

  const valuesGroup = h('div', { class: 'group' },
    h('header', null, h('h3', null, 'Values')),
    part.params.length ? part.params.map((param) => {
      const isStarred = stars.has(param.path);
      return h('div', { class: 'part-param' },
        slider(param, { onReset: param.set ? () => setValue(param.path, null) : null }),
        h('button', {
          class: 'btn quiet small icon-only star-btn',
          type: 'button',
          'aria-pressed': String(isStarred),
          title: isStarred ? `Remove ${param.path} from Tune` : `Show ${param.path} in Tune`,
          onclick: () => {
            toggleStar(param.path);
            view.draw();
          },
        }, icon(isStarred ? 'star-on' : 'star')));
    }) : h('p', { class: 'panel-empty' }, 'No tunable values.'),
    h('div', { class: 'part-tol' },
      h('label', { class: 'hint' }, 'Tolerance'),
      tolBox,
      limText && h('span', { class: 'hint' }, `Limits: ${limText}`)));

  return [head, pinsGroup, valuesGroup, renderModelSection(part)];
}

function render() {
  const part = detailRef && partOf(detailRef);
  if (part) return renderDetail(part);
  detailRef = null;
  return renderList();
}

export async function init(root) {
  rootEl = root;
  view = panel(root, render);
  const chosen = () => (app.sel?.kind === 'part' || app.sel?.kind === 'pin' ? app.sel.ref : null);
  const follow = (ref) => {
    if (!ref || ref === detailRef) return view.later();
    if (!detailRef) listTop = root.scrollTop;
    detailRef = ref;
    modelError = '';
    view.draw();
    root.scrollTop = 0;
  };
  detailRef = chosen();
  view.draw();
  on('state', view.later);
  on('op', () => {
    for (const key of pinLive.keys()) paintPinLive(key);
    if (partOf(detailRef)?.entry?.model?.type === 'spice') view.later();
  });
  on('select', () => chosen() && follow(chosen()));
  on('tab', ({ name, detail }) => name === 'parts' && follow(detail?.ref || chosen()));
}
