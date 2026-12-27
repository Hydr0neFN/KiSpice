// EMI tab: which notes stand under the summary line, and which stay in the footer below the tables.

// These notes tell about the method, assumptions or limits where the numbers stay usable. Every other note stands above the tables, so an important or new note is never hidden by mistake.
const BELOW_NOTE = new RegExp([
  '^Bench equipment',
  '^Layer heights are assumed',
  '^The currents repeat near',
  'lie in the plane layer',
  'too near to the next edge',
  'time step',
  'the field over the plane is about',
].join('|'));

/** Sort the notes of an EMI result: {shown, below}. Each note stands in one list only. */
export function sortEmiNotes(notes) {
  const list = Array.isArray(notes) ? notes : [];
  const shown = [];
  const below = [];
  for (const note of list) {
    if (BELOW_NOTE.test(note)) below.push(note);
    else shown.push(note);
  }
  return { shown, below };
}
