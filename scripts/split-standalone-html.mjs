/**
 * Put a release of the standalone Pro3DWorks.html on the site.
 *
 * The file is larger than the 25 MiB that Cloudflare Pages accepts per file, so
 * it is stored in parts. functions/download/[[slug]].js sends the parts one
 * after the other: the visitor receives the original file, byte for byte.
 *
 *     node scripts/split-standalone-html.mjs <Pro3DWorks.html> <version>
 *
 * Writes public/downloads/Pro3DWorks.html.part1, .part2, ... and
 * functions/download/standalone-html.json. Check with
 * node scripts/check-standalone-html.mjs, which CI runs as well.
 */
import { createHash } from 'node:crypto';
import { readdirSync, readFileSync, unlinkSync, writeFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

const ROOT = fileURLToPath(new URL('..', import.meta.url));
const PART_BYTES = 16 * 1024 * 1024;

const [source, version] = process.argv.slice(2);
if (!source || !/^\d+\.\d+\.\d+$/.test(version || '')) {
  console.error('usage: node scripts/split-standalone-html.mjs <Pro3DWorks.html> <version>');
  process.exit(2);
}

const html = readFileSync(source);
for (const name of readdirSync(`${ROOT}public/downloads`)) {
  if (/^Pro3DWorks\.html\.part\d+$/.test(name)) unlinkSync(`${ROOT}public/downloads/${name}`);
}

const parts = [];
for (let at = 0; at < html.length; at += PART_BYTES) {
  const path = `/downloads/Pro3DWorks.html.part${parts.length + 1}`;
  writeFileSync(`${ROOT}public${path}`, html.subarray(at, at + PART_BYTES));
  parts.push(path);
}

const manifest = {
  version,
  bytes: html.length,
  sha256: createHash('sha256').update(html).digest('hex'),
  parts,
};
writeFileSync(`${ROOT}functions/download/standalone-html.json`, `${JSON.stringify(manifest, null, 2)}\n`);
console.log(manifest);
