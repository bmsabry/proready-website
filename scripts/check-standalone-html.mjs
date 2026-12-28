/**
 * Check that /download/pro3dworks delivers the standalone Pro3DWorks.html.
 *
 * Runs the real download function against the files in public/, with a stand-in
 * for Cloudflare: like Pages, it answers a missing file with the home page and
 * status 200. That is how the address once handed out the home page under the
 * name Pro3DWorks.html without anything reporting an error. The older address
 * /downloads/Pro3DWorks.html has to lead there too (public/_redirects).
 *
 *     node scripts/check-standalone-html.mjs
 */
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { existsSync, readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

const ROOT = fileURLToPath(new URL('..', import.meta.url));
const PAGES_FILE_LIMIT = 25 * 1024 * 1024;
const manifest = JSON.parse(readFileSync(`${ROOT}functions/download/standalone-html.json`, 'utf8'));
const published = JSON.parse(readFileSync(`${ROOT}public/pro3dworks-version.json`, 'utf8')).version;

// The files: complete, unchanged, small enough, and of the version the site offers.
const stored = manifest.parts.map((path) => readFileSync(`${ROOT}public${path}`));
stored.forEach((part, i) => assert.ok(part.length < PAGES_FILE_LIMIT, `${manifest.parts[i]} is over 25 MiB`));
const html = Buffer.concat(stored);
const sha256 = (data) => createHash('sha256').update(data).digest('hex');
assert.equal(html.length, manifest.bytes, 'size of the parts together');
assert.equal(sha256(html), manifest.sha256, 'SHA-256 of the parts together');
assert.equal(manifest.version, published, 'version of the HTML and of pro3dworks-version.json');
assert.ok(html.includes(published), 'the HTML names its version');

// The function, as Cloudflare runs it. It is loaded from its source, with the
// manifest filled in, because Node and the Pages bundler import JSON differently.
globalThis.FixedLengthStream = class extends TransformStream {
  constructor(length) {
    let left = length;
    super({
      transform(chunk, controller) { left -= chunk.byteLength; controller.enqueue(chunk); },
      flush(controller) { if (left !== 0) controller.error(new Error(`${left} bytes missing`)); },
    });
  }
};
const source = readFileSync(`${ROOT}functions/download/[[slug]].js`, 'utf8');
const importLine = "import STANDALONE_HTML from './standalone-html.json';";
assert.ok(source.includes(importLine), 'the function imports the manifest');
const { onRequestGet } = await import(`data:text/javascript;base64,${Buffer.from(
  source.replace(importLine, `const STANDALONE_HTML = ${JSON.stringify(manifest)};`),
).toString('base64')}`);

const HOME_PAGE = '<!DOCTYPE html><title>home page</title>';
async function download(slug, { registry, missing = [] }) {
  globalThis.caches = { default: { match: async () => undefined, put: async () => {} } };
  globalThis.fetch = async (url) => {
    if (!String(url).endsWith('/api/products/software')) return new Response('{}');
    if (!registry) throw new Error('registry unreachable');
    return Response.json(registry);
  };
  const ASSETS = {
    async fetch(request) {
      const { pathname } = new URL(request.url);
      const file = `${ROOT}public${pathname}`;
      if (missing.includes(pathname) || !existsSync(file)) {
        return new Response(HOME_PAGE, { headers: { 'Content-Type': 'text/html; charset=utf-8' } });
      }
      return new Response(readFileSync(file), { headers: { 'Content-Type': 'application/octet-stream' } });
    },
  };
  const response = await onRequestGet({
    request: new Request(`https://example.test/download/${slug}`),
    env: { ASSETS }, params: { slug: [slug] }, waitUntil: () => {},
  });
  return response;
}

const row = [{ slug: 'pro3dworks', asset_path: '/downloads/Pro3DWorks.html' }];
for (const [name, registry] of [['registry reachable', row], ['registry unreachable', null]]) {
  const response = await download('pro3dworks', { registry });
  assert.equal(response.status, 200, name);
  assert.equal(response.headers.get('Content-Disposition'), 'attachment; filename="Pro3DWorks.html"', name);
  assert.equal(response.headers.get('Content-Type'), 'application/octet-stream', name);
  assert.equal(response.headers.get('Cache-Control'), 'no-store', name);
  assert.equal(sha256(Buffer.from(await response.arrayBuffer())), manifest.sha256, `${name}: the file arrives unchanged`);
}

// A missing file is an error for the visitor, never the home page as a download.
const first = await download('pro3dworks', { registry: row, missing: [manifest.parts[0]] });
assert.equal(first.status, 503);
assert.equal(first.headers.get('Content-Disposition'), null);
const last = await download('pro3dworks', { registry: row, missing: [manifest.parts.at(-1)] });
await assert.rejects(last.arrayBuffer(), 'a download that cannot be completed breaks off');

// The other downloads are served as before.
const installer = await download('pro3dworks-installer', { registry: null });
assert.equal(installer.headers.get('Content-Disposition'), 'attachment; filename="Pro3DWorks-Setup-x64.exe"');
assert.equal(sha256(Buffer.from(await installer.arrayBuffer())), sha256(readFileSync(`${ROOT}public/downloads/Pro3DWorks-Setup-x64.exe`)));

// The older direct address leads to this download, and no rule takes over other pages.
const rules = readFileSync(`${ROOT}public/_redirects`, 'utf8').split('\n')
  .map((line) => line.trim()).filter((line) => line && !line.startsWith('#')).map((line) => line.split(/\s+/));
for (const from of ['/downloads/Pro3DWorks.html', '/downloads/Pro3DWorks']) {
  assert.deepEqual(rules.filter(([source]) => source === from), [[from, '/download/pro3dworks', '302']], `${from} leads to the download`);
}
assert.ok(rules.every(([source]) => !/[*:]/.test(source)), 'public/_redirects holds exact addresses only');
assert.ok(rules.every(([source]) => !source.startsWith('/download/') && !manifest.parts.includes(source)), 'no rule stands in the way of the download itself');

console.log(`/download/pro3dworks delivers Pro3DWorks.html v${manifest.version}, ${manifest.bytes} bytes, in ${manifest.parts.length} parts.`);
