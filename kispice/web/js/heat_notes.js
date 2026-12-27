// Heat tab: which notes of a study stand above the table, and which go into the closed box below it.

// These notes tell about the method or an estimate, and the numbers stay usable. Every other note stands above the table, so a new note is never hidden by mistake.
const INFO_NOTE = new RegExp([
  '^No stackup in the file',
  'has no body outline',
  '^The typed h wins',
  '\\(estimate\\)',
  '\\bEstimate:',
  '^Tracks lie partly on each other',
  '^Skipped via at',
  '^The heat acts on \\d+ parts',
  '^Heat shares were worked out',
  '^The box counts only',
  'is very large: cells of',
  'does not see the resistance of the copper',
  'mA RMS on every pin\\)',
  'moved by more than 10 % when the parts got warm',
].join('|'));

const LEFT_OUT = /^Net (.+?) was left out of the copper heat/;
const NAMES = 6;

/** Sort the notes of a study: {shown, boxed}. Many nets without copper heat give one line in shown, and their reasons go to boxed. */
export function sortNotes(notes) {
  const nets = notes.map((n) => LEFT_OUT.exec(n)?.[1]).filter(Boolean);
  const many = nets.length > 1;
  const shown = notes.filter((n) => !INFO_NOTE.test(n) && !(many && LEFT_OUT.test(n)));
  const boxed = notes.filter((n) => !shown.includes(n));
  if (many) {
    const more = nets.length > NAMES ? ` and ${nets.length - NAMES} more` : '';
    shown.push(`${nets.length} nets are not in the copper heat: ${nets.slice(0, NAMES).join(', ')}${more}. The notes below the table give the reasons.`);
  }
  return { shown, boxed };
}
