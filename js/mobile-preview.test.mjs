// Run with `node --test`. The render test needs Playwright's Chromium, or Chrome
// with MOBILE_PREVIEW_CHROME=1.
import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, readFile, writeFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { parseArgs, renderPreview } from './mobile-preview.mjs';

test('defaults: 360 px at scale 2', () => {
  const a = parseArgs(['mock.html', 'out.png']);
  assert.equal(a.width, 360);
  assert.equal(a.scale, 2);
  assert.equal(a.fullPage, false);
  assert.match(a.url, /^file:\/\/.*mock\.html$/);
});

test('options, and URLs pass through', () => {
  const a = parseArgs(['http://localhost:3000/x', 'o.png', '--width', '1440', '--scale', '1', '--full-page']);
  assert.equal(a.url, 'http://localhost:3000/x');
  assert.equal(a.width, 1440);
  assert.equal(a.scale, 1);
  assert.equal(a.fullPage, true);
  assert.throws(() => parseArgs(['m.html']), /Usage/);
  assert.throws(() => parseArgs(['m.html', 'o.png', '--width', '0']), /Invalid/);
  assert.throws(() => parseArgs(['m.html', 'o.png', '--zoom', '2']), /Unknown/);
});

test('render: the page sees 360 px and the PNG is 720 px wide', async () => {
  const dir = await mkdtemp(path.join(tmpdir(), 'preview-'));
  try {
    const mock = path.join(dir, 'm.html');
    await writeFile(mock, '<body style="margin:0"><p id="w"></p><script>w.textContent = innerWidth</script></body>');
    const args = parseArgs([mock, path.join(dir, 'm.png'), '--height', '100']);
    const out = await renderPreview({ ...args, chrome: process.env.MOBILE_PREVIEW_CHROME === '1' });
    const png = await readFile(out);
    assert.equal(png.readUInt32BE(16), 720);
    assert.equal(png.readUInt32BE(20), 200);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});
