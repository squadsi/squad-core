#!/usr/bin/env node
// Contact sheet of screenshots: node scripts/contact-sheet.mjs <dir> <out.png> [cols]
import { readdirSync } from 'node:fs';
import { join } from 'node:path';
import sharp from 'sharp';

const [dir, out, colsArg] = process.argv.slice(2);
const cols = Number(colsArg || 6);
const files = readdirSync(dir).filter((f) => /\.png$/.test(f) && f !== 'sheet.png').sort();
const W = 360, H = 240, LABEL = 26, PAD = 12;
const tiles = await Promise.all(files.map(async (f, i) => {
  const img = await sharp(join(dir, f)).resize(W, H, { fit: 'cover', position: 'top' }).png().toBuffer();
  const esc = f.replace(/\.png$/, '').replace(/&/g, '&amp;').replace(/</g, '&lt;');
  const label = Buffer.from('<svg xmlns="http://www.w3.org/2000/svg" width="' + W + '" height="' + LABEL + '"><rect width="100%" height="100%" fill="#1d1915"/><text x="8" y="18" fill="#e9e3dc" font-family="Inter, DejaVu Sans, sans-serif" font-size="13">' + esc + '</text></svg>');
  const x = PAD + (i % cols) * (W + PAD), y = PAD + Math.floor(i / cols) * (H + LABEL + PAD);
  return [{ input: img, left: x, top: y }, { input: label, left: x, top: y + H }];
}));
const rows = Math.ceil(files.length / cols);
await sharp({ create: { width: PAD + cols * (W + PAD), height: PAD + rows * (H + LABEL + PAD), channels: 3, background: '#12100e' } })
  .composite(tiles.flat()).png().toFile(out);
console.log('sheet: ' + files.length + ' shots -> ' + out);
