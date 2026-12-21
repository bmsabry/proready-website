/**
 * Public wording check for the Pro3DWorks release notes shown on /products/pro3dworks.
 *
 * The release process writes src/data/pro3dworks-highlights.json and
 * public/pro3dworks-highlights.json. Both are public advertising: they must say
 * what the release does, never that an earlier version was wrong or weaker, and
 * never how the licence protection works. CI runs this script so a release that
 * breaks the rule is flagged at once.
 *
 *     node scripts/check-release-notes.mjs
 */
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

const ROOT = fileURLToPath(new URL('..', import.meta.url));
const FILES = ['src/data/pro3dworks-highlights.json', 'public/pro3dworks-highlights.json'];

// Words and phrases that tell a reader an earlier version was wrong or weaker,
// or that expose how the protection works.
const BANNED = [
  /\bfix(e[sd])?\b/i,
  /\bcorrect(ed|s|ion)\b/i,
  /\bwrong\b/i,
  /\bbroken\b/i,
  /\bbugs?\b/i,
  /\bno longer\b/i,
  /\bnow correctly\b/i,
  /\byou can rely on\b/i,
  /\binstead of an error\b/i,
  /\bharden(ed|s|ing)?\b/i,
  /\bimprov(e|ed|es|ement|ements)\b/i,
  /\bclearer\b/i,
  /\bknown (issue|problem)s?\b/i,
  /\bclock\b/i,
  /\bclock\.dat\b/i,
  /\bmonotonic\b/i,
  /\banti-?tamper\b/i,
];

const texts = FILES.map((f) => readFileSync(`${ROOT}${f}`, 'utf8'));
const problems = [];

if (texts[0] !== texts[1]) {
  problems.push(`${FILES[0]} and ${FILES[1]} differ; the release must write the same file to both.`);
}

const data = JSON.parse(texts[0]);
const strings = [
  ['name', data.name],
  ['summary', data.summary],
  ...(data.highlights ?? []).flatMap((h, i) => [
    [`highlights[${i}].title`, h.title],
    [`highlights[${i}].text`, h.text],
  ]),
  ...(data.notes ?? []).map((n, i) => [`notes[${i}]`, n]),
];

for (const [where, value] of strings) {
  for (const re of BANNED) {
    const m = typeof value === 'string' && value.match(re);
    if (m) problems.push(`${where}: "${m[0]}" is not allowed in public release notes.`);
  }
}

if (problems.length) {
  console.error('Pro3DWorks release notes break the public wording rule:');
  for (const p of problems) console.error(`  - ${p}`);
  console.error('Describe what this version does. Defects and fixes belong in the private release document.');
  process.exit(1);
}
console.log(`Pro3DWorks release notes: ${strings.length} texts checked, wording rule met.`);
