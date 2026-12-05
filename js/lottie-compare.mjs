#!/usr/bin/env node
// Pixel comparison of two Lottie files rendered with Skottie (Skia's Lottie
// player, the one react-native-skia uses), through canvaskit-wasm.
//
// Use it to prove that `lottie-downscale` (or any other rewrite) did not change
// the drawing: render the ORIGINAL and the NEW file at the sizes your app shows
// them, every 5th frame, and compare.
//
// Usage:
//   lottie-compare <list.txt> <out.json>
// Each line of <list.txt>:  name|original.json|new.json|size1,size2,...
// (sizes are widths in px). Run one composition per process when the list is
// long: the WASM heap runs out.
//
// Metrics, per (file, size):
//   psnr_db       original × new.
//   psnr_ref_db   a change nobody sees, used as a yardstick: the original against
//                 itself shifted by ¼ px (artwork already lands on fractional
//                 positions in a real layout). psnr_db above it means the rewrite
//                 changes the frame less than that.
//   psnr_original_ideal_db / psnr_new_ideal_db
//                 each one against the original rendered at K× (K = smallest
//                 integer ≥ 2 that reaches ≥ 1600 px) and box-averaged down.
//                 If the new file is as close to that ideal as the original, the
//                 difference is sampling error, not lost artwork.
import { readFileSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { dirname } from 'node:path';

const require = createRequire(import.meta.url);
const bin = dirname(require.resolve('canvaskit-wasm/bin/full/canvaskit.js'));
const CanvasKitInit = require('canvaskit-wasm/bin/full/canvaskit.js');
const CK = await CanvasKitInit({ locateFile: (f) => `${bin}/${f}` });

function frame(anim, f, w, h, shift = 0) {
  const surface = CK.MakeSurface(w, h);
  const canvas = surface.getCanvas();
  canvas.clear(CK.TRANSPARENT);
  anim.seekFrame(f);
  anim.render(canvas, CK.LTRBRect(shift, shift, w + shift, h + shift));
  surface.flush();
  const px = canvas.readPixels(0, 0, {
    width: w,
    height: h,
    colorType: CK.ColorType.RGBA_8888,
    alphaType: CK.AlphaType.Premul,
    colorSpace: CK.ColorSpace.SRGB,
  });
  surface.delete();
  // An exhausted WASM heap returns null instead of throwing.
  if (!px) throw new Error(`readPixels failed at ${w}×${h} (WASM heap exhausted?)`);
  return px;
}

const toDb = (mse) => (mse === 0 ? 99 : 10 * Math.log10((255 * 255) / mse));

const [list, out] = process.argv.slice(2);
if (!list || !out) {
  console.error('Usage: lottie-compare <list.txt> <out.json>');
  process.exit(2);
}
const results = [];
for (const line of readFileSync(list, 'utf8').split(/\r?\n/)) {
  if (!line.trim()) continue;
  const [name, a, b, sizes] = line.split('|');
  const jsonA = readFileSync(a, 'utf8');
  const animA = CK.MakeManagedAnimation(jsonA);
  const animB = CK.MakeManagedAnimation(readFileSync(b, 'utf8'));
  const doc = JSON.parse(jsonA);
  const frames = Math.round(doc.op - doc.ip);
  for (const size of sizes.split(',').map(Number)) {
    const w = size;
    const h = Math.round((size * doc.h) / doc.w);
    const K = Math.max(2, Math.ceil(1600 / size));
    let sumRef = 0, sum = 0, sumOI = 0, sumNI = 0, n = 0, max = 0, covered = 0;
    for (let q = 0; q < frames; q += 5) {
      const f = doc.ip + q;
      const pa = frame(animA, f, w, h);
      const pb = frame(animB, f, w, h);
      const pr = frame(animA, f, w, h, 0.25);
      for (let i = 0; i < pa.length; i++) sumRef += (pa[i] - pr[i]) ** 2;
      const pk = frame(animA, f, w * K, h * K);
      for (let y = 0; y < h; y++) {
        for (let x = 0; x < w; x++) {
          for (let c = 0; c < 4; c++) {
            const i = (y * w + x) * 4 + c;
            let ideal = 0;
            for (let dy = 0; dy < K; dy++) {
              const row = (K * y + dy) * K * w;
              for (let dx = 0; dx < K; dx++) ideal += pk[(row + K * x + dx) * 4 + c];
            }
            ideal /= K * K;
            const d = pa[i] - pb[i];
            sum += d * d;
            if (Math.abs(d) > max) max = Math.abs(d);
            sumOI += (pa[i] - ideal) ** 2;
            sumNI += (pb[i] - ideal) ** 2;
            if (c === 3 && pa[i] > 0) covered++;
          }
        }
      }
      n += pa.length;
    }
    const r = {
      name,
      size,
      ideal_k: K,
      psnr_db: +toDb(sum / n).toFixed(2),
      psnr_ref_db: +toDb(sumRef / n).toFixed(2),
      max_diff: max,
      coverage_pct: +((400 * covered) / n).toFixed(2),
      psnr_original_ideal_db: +toDb(sumOI / n).toFixed(2),
      psnr_new_ideal_db: +toDb(sumNI / n).toFixed(2),
    };
    results.push(r);
    console.log(JSON.stringify(r));
  }
  animA.delete();
  animB.delete();
}
writeFileSync(out, JSON.stringify(results, null, 1));
