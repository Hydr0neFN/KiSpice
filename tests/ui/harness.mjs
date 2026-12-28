// Opens KiSpice in a real browser for the page tests. It needs KiCad, Chrome or Chromium, and puppeteer-core.
//
//   import { bench } from './harness.mjs';
//   await bench('views', async ({ page, shot, until, api, click, fill }) => { ... });
//
// bench() starts the server on a copy of examples/sensor-board, runs the scenario and ends with status 1 on an error.
// Options: {theme: 'light' | 'dark' | null, width, height, project, keepBench}. null leaves the theme alone. Pictures go to build/ui/NAME.png.
// The copy has no bench file, so that a scenario starts with a new bench. keepBench: true keeps the file of the example.
// Environment: KISPICE_PYTHON (default python3), CHROME (path of the browser), PUPPETEER (path of the package puppeteer-core).

import { spawn, execFileSync } from 'node:child_process';
import { cpSync, existsSync, mkdirSync, mkdtempSync, readdirSync, rmSync } from 'node:fs';
import { homedir, tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

export const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '../..');
const OUT = join(ROOT, 'build', 'ui');

async function puppeteer() {
  const places = [process.env.PUPPETEER, join(ROOT, 'node_modules/puppeteer-core')];
  try {
    places.push(join(execFileSync('npm', ['root', '-g'], { encoding: 'utf8' }).trim(), 'puppeteer-core'));
  } catch { /* no npm */ }
  for (const place of places.filter(Boolean)) {
    const file = join(place, 'lib/puppeteer/puppeteer-core.js');
    if (existsSync(file)) return (await import(pathToFileURL(file))).default;
  }
  throw new Error('puppeteer-core is missing: npm install --no-save puppeteer-core');
}

function chrome() {
  const cache = join(homedir(), 'Library/Caches/ms-playwright');
  const shells = existsSync(cache) ? readdirSync(cache).filter((n) => n.startsWith('chromium_headless_shell')).sort().reverse().map((n) => join(cache, n, 'chrome-headless-shell-mac-arm64/chrome-headless-shell')) : [];
  const found = [process.env.CHROME, ...shells, '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', '/usr/bin/google-chrome', '/usr/bin/chromium', '/usr/bin/chromium-browser'].filter(Boolean).find(existsSync);
  if (!found) throw new Error('No Chrome found. Set CHROME to its path.');
  return found;
}

async function start(root) {
  const cache = mkdtempSync(join(tmpdir(), 'kispice-ui-cache-'));
  const child = spawn(process.env.KISPICE_PYTHON || 'python3', ['-m', 'kispice', 'open', root, '--no-browser', '--no-link', '--idle', '120'], { cwd: ROOT, env: { ...process.env, PYTHONPATH: ROOT, KISPICE_CACHE: cache } });
  const closed = new Promise((done) => child.once('close', done));
  const stop = async () => {
    const timer = child.kill() ? setTimeout(() => child.kill('SIGKILL'), 5000) : null;
    await closed;
    clearTimeout(timer);
    try {
      rmSync(cache, { recursive: true, force: true, maxRetries: 10, retryDelay: 200 });
    } catch (error) { // Windows: a process that ends can still hold the folder. It must not hide the result of the test
      console.log(`note: ${cache} stays: ${error.code}`);
    }
  };
  let text = '';
  let timer;
  try {
    const url = await new Promise((done, fail) => {
      timer = setTimeout(() => fail(new Error(`KiSpice did not start:\n${text}`)), 60000);
      for (const stream of [child.stdout, child.stderr]) {
        stream.on('data', (data) => {
          text += data;
          const found = /http:\/\/\S+token=\S+(?=\s)/.exec(text);
          if (found) done(found[0]);
        });
      }
      child.on('error', fail);
      child.once('close', (code) => fail(new Error(`KiSpice ended with ${code}:\n${text}`)));
    });
    return { url, output: () => text, stop };
  } catch (error) {
    await stop();
    throw error;
  } finally {
    clearTimeout(timer);
  }
}

/** Start kispice on a copy of a project. restart() reopens that copy and returns its new URL. */
export async function serve(project = join(ROOT, 'examples/sensor-board'), keepBench = false) {
  const folder = mkdtempSync(join(tmpdir(), 'kispice-ui-'));
  const remove = () => rmSync(folder, { recursive: true, force: true });
  try {
    cpSync(project, folder, { recursive: true, filter: (path) => !path.endsWith('.lck') });
    if (!keepBench) for (const name of readdirSync(folder).filter((n) => n.endsWith('.kispice.json'))) rmSync(join(folder, name));
    const root = join(folder, readdirSync(folder).find((n) => n.endsWith('.kicad_pro')).replace('.kicad_pro', '.kicad_sch'));
    let server = await start(root);
    return {
      get url() { return server.url; },
      folder, output: () => server.output(),
      restart: async () => {
        await server.stop();
        server = await start(root);
        return server.url;
      },
      stop: async () => {
        try { await server.stop(); } finally { remove(); }
      },
    };
  } catch (error) {
    remove();
    throw error;
  }
}

/** Run a page scenario. Any error of the page, of the server or of the scenario ends the process with status 1. */
export async function bench(name, scenario, { theme = 'light', width = 1440, height = 900, project, keepBench } = {}) {
  mkdirSync(OUT, { recursive: true });
  const errors = [];
  const server = await serve(project, keepBench);
  let browser;
  try {
    browser = await (await puppeteer()).launch({ executablePath: chrome(), headless: true, downloadBehavior: { policy: 'deny' }, args: ['--no-sandbox', '--force-color-profile=srgb'] }); // no file in the download folder of the user
    const page = await browser.newPage();
    await page.setViewport({ width, height, deviceScaleFactor: 2 });
    if (theme !== null) await page.evaluateOnNewDocument((t) => localStorage.setItem('kispice.theme', t), theme);
    page.on('pageerror', (e) => errors.push(`page error: ${e.message}`));
    page.on('console', (m) => m.type() === 'error' && errors.push(`console: ${m.text()}`));
    page.on('response', (r) => r.status() >= 400 && errors.push(`${r.status()} ${r.request().method()} ${r.url().replace(/^.*?\/\/[^/]+/, '')}`));
    await page.goto(server.url);
    const until = (fn, ...args) => page.waitForFunction(fn, { timeout: 20000, polling: 50 }, ...args);
    await until(() => document.body.dataset.ready === 'true');
    const shot = async (label) => {
      await new Promise((r) => setTimeout(r, 250));
      const path = resolve(OUT, `${label}.png`);
      await page.screenshot({ path });
      console.log(`picture ${path}`);
    };
    /** Call the server from the page: api('GET', '/api/op'). */
    const api = (method, path, body) => page.evaluate(async (m, p, b) => (await import('/js/core.js')).api(m, p, b), method, path, body);
    /** Click an element, also one that is under a scroll bar of a panel. When a new drawing replaces it before the click, the new one counts. */
    const click = async (selector, options) => {
      for (let tries = 0; ; tries++) {
        try {
          return await (await page.waitForSelector(selector, { visible: true, timeout: 10000 })).click(options);
        } catch (error) {
          if (tries === 5 || !/detached|not clickable/.test(error.message)) throw error;
        }
      }
    };
    /** Replace the text of a field: click, select all, type. The keys go to the field with the focus, also after a new drawing. */
    const fill = async (selector, text) => {
      await click(selector);
      await page.evaluate((s) => document.querySelector(s).select(), selector); // $eval finds the field first and selects later: a new drawing can come between
      await page.keyboard.type(text);
    };
    /** Forget the errors that a scenario makes on purpose. */
    const forgive = (pattern = /./) => errors.splice(0, errors.length, ...errors.filter((e) => !pattern.test(e)));
    await scenario({ page, shot, until, api, click, fill, server, forgive });
  } catch (error) {
    errors.push(`scenario: ${error.stack || error}`);
    if (/Traceback/.test(server.output())) errors.push(server.output());
  } finally {
    try { await browser?.close(); } finally { await server.stop(); }
  }
  for (const e of errors) console.error(`FAIL ${e}`);
  console.log(`${name}: ${errors.length ? `${errors.length} errors` : 'pass'}`);
  if (errors.length) process.exitCode = 1;
}
