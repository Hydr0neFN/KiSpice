// Problem report dialog: view the cleaned report files and save them as a zip archive.

import { api, dialog, h, icon, NO_ANSWER } from './core.js';

const ISSUE_URL = 'https://github.com/Hydr0neFN/KiSpice/issues/new/choose';
const MAX_PREVIEW_BYTES = 200 * 1024;
const encoder = new TextEncoder();
const decoder = new TextDecoder('utf-8');

let open = false;

function formatKB(bytes) {
  return `${Math.round(bytes / 1024)} KB`;
}

function previewText(text) {
  const bytes = encoder.encode(text);
  if (bytes.length <= MAX_PREVIEW_BYTES) return { shown: text, cut: false, size: bytes.length };
  let end = MAX_PREVIEW_BYTES;
  // Back off from any incomplete multi-byte UTF-8 sequence at the cut point.
  while (end > 0 && (bytes[end] & 0xc0) === 0x80) end--;
  return { shown: decoder.decode(bytes.subarray(0, end)), cut: true, size: bytes.length };
}

function queryFor(files, models) {
  return `files=${files ? '1' : '0'}&models=${models ? '1' : '0'}`;
}

function renderFile(file) {
  const { shown, cut, size } = previewText(file.text || '');
  return h('section', { class: 'report-file' },
    h('header', null,
      h('code', null, file.name),
      h('span', { class: 'hint' }, cut ? `Showing first 200 KB of ${formatKB(size)}. The zip has all of it.` : `${size} bytes`)),
    h('pre', { class: 'log' }, shown));
}

/** Open the problem report dialog. Nothing is sent. */
export async function openReport() {
  if (open) return;
  open = true;

  const filesBox = h('input', { type: 'checkbox' });
  const modelsBox = h('input', { type: 'checkbox' });
  const saveButton = h('button', { class: 'btn primary', type: 'button' }, icon('download'), 'Save zip');
  const issueLink = h('a', { class: 'btn', href: ISSUE_URL, target: '_blank', rel: 'noopener' }, 'Open issue page');
  const statusBox = h('div', { role: 'status', 'aria-live': 'polite' });
  const filesList = h('div', { class: 'report-files' });

  let seq = 0;

  const showError = (message) => {
    statusBox.replaceChildren(h('div', { class: 'note error' }, icon('warn'), h('p', null, message)));
  };

  const load = async () => {
    const mine = ++seq;
    const query = queryFor(filesBox.checked, modelsBox.checked);
    statusBox.replaceChildren(h('p', { class: 'hint' }, 'Loading report...'));
    try {
      const data = await api('GET', `/api/report?${query}`);
      if (mine !== seq) return;
      const items = Array.isArray(data?.files) ? data.files : [];
      statusBox.replaceChildren();
      filesList.replaceChildren(...items.map(renderFile));
    } catch (error) {
      if (mine !== seq) return;
      filesList.replaceChildren();
      showError(error?.message || String(error));
    }
  };

  const saveZip = async () => {
    const query = queryFor(filesBox.checked, modelsBox.checked);
    saveButton.disabled = true;
    saveButton.classList.add('busy');
    try {
      const answer = await fetch(`/api/report/zip?${query}`).catch(() => { throw new Error(NO_ANSWER); });
      if (!answer.ok) {
        const isJson = (answer.headers.get('Content-Type') || '').includes('json');
        const data = isJson ? await answer.json() : null;
        throw new Error((data && data.error) || answer.statusText || 'Could not save the report.');
      }
      const blob = await answer.blob();
      const url = URL.createObjectURL(blob);
      const link = h('a', { href: url, download: 'kispice-report.zip' });
      document.body.append(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 10000);
    } catch (error) {
      showError(error?.message || String(error));
    } finally {
      saveButton.disabled = false;
      saveButton.classList.remove('busy');
    }
  };

  filesBox.addEventListener('change', load);
  modelsBox.addEventListener('change', load);
  saveButton.addEventListener('click', saveZip);

  const body = h('div', null,
    h('p', { class: 'hint' }, 'Nothing is sent. Read the report before you publish it.'),
    h('div', { class: 'report-options' },
      h('label', { class: 'tick' }, filesBox, 'Add the schematic and the board'),
      h('label', { class: 'tick' }, modelsBox, 'Add model text of part makers'),
      h('p', { class: 'hint' }, 'The licence of the maker may not permit publishing.')),
    h('div', { class: 'report-actions' }, saveButton, issueLink),
    statusBox,
    filesList);

  load();
  try {
    await dialog({ title: 'Report a problem', body, wide: true });
  } finally {
    open = false;
  }
}
