// node render.mjs WIDTH FPS OUTDIR [T ...]: draws the banner scene.html with headless Chrome, one PNG for each frame (or for the moments T).
import { execFileSync } from 'node:child_process';
import { mkdirSync, writeFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
const here = dirname(fileURLToPath(import.meta.url));
const [width, fps, out, ...moments] = process.argv.slice(2);
const place = process.env.PUPPETEER || join(execFileSync('npm', ['root', '-g'], { encoding: 'utf8' }).trim(), 'puppeteer-core');
const puppeteer = (await import(pathToFileURL(join(place, 'lib/puppeteer/puppeteer-core.js')))).default;
const browser = await puppeteer.launch({ executablePath: process.env.CHROME || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', headless: true, args: ['--enable-webgl', '--ignore-gpu-blocklist'] });
try {
  const page = await browser.newPage();
  page.on('pageerror', e => { console.error(String(e)); process.exitCode = 1; });
  page.on('console', m => console.error(m.text()));
  await page.goto(pathToFileURL(resolve(here, 'scene.html')) + '#still');
  const loop = await page.evaluate('LOOP');
  const times = moments.length ? moments.map(Number) : Array.from({ length: Math.round(loop * fps) }, (_, i) => i / fps);
  mkdirSync(out, { recursive: true });
  for (const [i, t] of times.entries()) writeFileSync(join(out, String(i).padStart(3, '0') + '.png'), Buffer.from(await page.evaluate((t, w) => shot(t, w), t, Number(width)), 'base64'));
  console.log(times.length + ' frames');
} finally { await browser.close(); }
