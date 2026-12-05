#!/usr/bin/env node
// PNG preview of an HTML mock (or any URL) at a real phone width.
//
// `chrome --headless --screenshot` on Windows will not go below ~500 px of
// window width, so a 360 px mock either renders too wide or has to hard-code
// `html, body { width: 360px }`. Playwright sets the viewport for real, so the
// page sees `innerWidth === 360` and media queries behave like on a phone.
//
// Usage:
//   mobile-preview <mock.html|url> <out.png> [--width 360] [--height 800]
//                  [--scale 2] [--full-page] [--chrome]
//   --chrome uses the locally installed Google Chrome instead of Playwright's
//   bundled Chromium (no `npx playwright install` needed).
import { createRequire } from 'node:module';
import path from 'node:path';
import { pathToFileURL, fileURLToPath } from 'node:url';

const USAGE =
  'Usage: mobile-preview <mock.html|url> <out.png> [--width N] [--height N] [--scale N] [--full-page] [--chrome]';

export function parseArgs(argv) {
  const [source, out, ...rest] = argv;
  if (!source || !out) throw new Error(USAGE);
  const opts = { width: 360, height: 800, scale: 2, fullPage: false, chrome: false };
  for (let i = 0; i < rest.length; i++) {
    const flag = rest[i].replace(/^--/, '');
    if (flag === 'full-page') { opts.fullPage = true; continue; }
    if (flag === 'chrome') { opts.chrome = true; continue; }
    if (!['width', 'height', 'scale'].includes(flag)) throw new Error(`Unknown option: ${rest[i]}`);
    const value = Number(rest[++i]);
    if (!(value > 0)) throw new Error(`Invalid value for --${flag}`);
    opts[flag] = value;
  }
  const url = /^(https?|file):/.test(source) ? source : pathToFileURL(path.resolve(source)).href;
  return { url, out: path.resolve(out), ...opts };
}

export async function renderPreview({ url, out, width, height, scale, fullPage, chrome }) {
  // createRequire honours NODE_PATH, so an existing Playwright install can be reused.
  const { chromium } = createRequire(import.meta.url)('playwright');
  const browser = await chromium.launch(chrome ? { channel: 'chrome' } : {});
  try {
    const page = await browser.newPage({ viewport: { width, height }, deviceScaleFactor: scale });
    await page.goto(url, { waitUntil: 'networkidle' });
    await page.evaluate(() => document.fonts.ready);
    await page.screenshot({ path: out, fullPage });
  } finally {
    await browser.close();
  }
  return out;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  try {
    console.log(await renderPreview(parseArgs(process.argv.slice(2))));
  } catch (err) {
    console.error(err.message);
    process.exit(2);
  }
}
