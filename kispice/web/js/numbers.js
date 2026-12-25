// Numbers with units: text for the reader, and the numbers that the user types.

const PREFIX = [[1e12, 'T'], [1e9, 'G'], [1e6, 'M'], [1e3, 'k'], [1, ''], [1e-3, 'm'], [1e-6, 'µ'], [1e-9, 'n'], [1e-12, 'p'], [1e-15, 'f']];
const UNITS = { ohm: 'Ω', ohms: 'Ω', degC: '°C', deg: '°', 'V/us': 'V/µs' };
const PLAIN = new Set(['°C', '°', '%', 'dB', 'V/µs']); // no prefix with these units
const NOISE = { V: 1e-10, A: 1e-13, W: 1e-13 }; // smaller values are 0 for the reader

export const unitText = (unit) => UNITS[unit] ?? unit ?? '';

/** Text for a value: 4700, "ohm" gives "4.7 kΩ". fixed keeps the zeros at the end, so that a changing number does not jump. */
export function fmt(value, unit = '', digits = 4, fixed = false) {
  if (value === null || value === undefined || Number.isNaN(value)) return 'no data';
  const name = unitText(unit);
  if (!Number.isFinite(value)) return value > 0 ? '∞' : '−∞';
  const size = Number(Math.abs(value).toPrecision(digits));
  const simple = PLAIN.has(name) || size <= (NOISE[unit] || 0) || size === 0 || (name === '' && size >= 1e-3 && size < 1e4);
  const [scale, prefix] = simple ? [1, ''] : PREFIX.find(([s]) => size >= s) || PREFIX.at(-1);
  const part = size <= (NOISE[unit] || 0) ? 0 : value / scale;
  let text = Math.abs(part) >= 1e5 || (part !== 0 && Math.abs(part) < 1e-3) ? part.toExponential(digits - 1) : Number(part.toPrecision(digits)) === 0 ? (0).toFixed(digits - 1) : part.toPrecision(digits);
  if (/e/.test(text) && Math.abs(part) < 1e5 && Math.abs(part) >= 1e-3) text = String(Number(text));
  if (!fixed && text.includes('.') && !text.includes('e')) text = text.replace(/\.?0+$/, '');
  return `${text.replace('-', '−')}${name === '' || name === '°' ? '' : '\u00a0'}${prefix}${name}`;
}

/** Text of a voltage of the operating point. null is a net without a defined voltage: never show 0 V for it. Less than 1 µV is the error of the simulator. */
export const fmtVolts = (volts, digits = 4, fixed = false, lost = 'unknown') => (volts === null ? lost : fmt(Math.abs(volts) < 1e-6 ? 0 : volts, 'V', digits, fixed));
/** Text of a current or a power of the operating point. */
export const fmtFlow = (value, unit, digits = 4, fixed = false) => (value === null ? 'unknown' : fmt(value, unit, digits, fixed));

/** Short text to edit a value: 4.7k, 100n. A text such as {2*K} stays as it is. */
export function editText(value, unit = '') {
  if (typeof value === 'string') return value;
  if (value === null || value === undefined || !Number.isFinite(value)) return '';
  const size = Math.abs(value);
  const [scale, prefix] = size === 0 || PLAIN.has(unitText(unit)) ? [1, ''] : PREFIX.find(([s]) => size >= s * 0.9999999) || PREFIX.at(-1);
  return `${Number((value / scale).toPrecision(7))}${prefix === 'µ' ? 'u' : prefix}`;
}

const SCALE = { T: 1e12, G: 1e9, M: 1e6, MEG: 1e6, K: 1e3, k: 1e3, '': 1, m: 1e-3, u: 1e-6, µ: 1e-6, μ: 1e-6, n: 1e-9, p: 1e-12, f: 1e-15 };

/** Read a number: 4k7, 100n, 4.7 kΩ, 1M = mega, 1m = milli. Returns NaN when the text is no number. */
export function parseNumber(text) {
  let t = String(text).replace(/[\s\u00a0\u202f]/g, '').replace(/[−–]/g, '-');
  if (/^[^.,]*,[^.,]*$/.test(t)) t = t.replace(',', '.');
  let m = /^([+-]?\d+)([TGMKkmuµμnp]|R|V|Ω)(\d+)(?:[a-zA-ZΩ]*)$/.exec(t);
  if (m) return Number(`${m[1]}.${m[3]}`) * (SCALE[m[2]] ?? 1);
  m = /^([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)(meg|MEG|Meg|[TGMKkmuµμnpf]?)(?:ohms?|Ohms?|Ω|R|Hz|hz|V\/[uµμ]s|V|A|W|F|H|s|°C|degC|deg|°|C|%|dB)?$/.exec(t);
  return m ? Number(m[1]) * SCALE[m[2].length > 1 ? 'MEG' : m[2]] : NaN;
}

/** Name of an analysis for the reader: "Transient, 50 ms". The numbers of a bench can be texts such as "50m". */
export function analysisText(analysis) {
  const show = (value, unit) => (Number.isNaN(parseNumber(value)) ? String(value) : fmt(parseNumber(value), unit, 3));
  if (analysis?.type === 'tran') return `Transient, ${show(analysis.stop, 's')}`;
  if (analysis?.type === 'ac') return `AC, ${show(analysis.start, 'Hz')} to ${show(analysis.stop, 'Hz')}`;
  if (analysis?.type === 'dc') return `DC sweep, ${analysis.source || 'source'}`;
  return 'Operating point';
}
