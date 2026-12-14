import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SRC = path.resolve(__dirname, '..', 'src');

test('logStreamParser module extracts parsing and severity helpers cleanly', () => {
  const src = readFileSync(path.join(SRC, 'utils', 'logStreamParser.ts'), 'utf8');
  assert.match(src, /export function parseLogEntries\(/);
  assert.match(src, /export function logLevelTone\(/);
  assert.match(src, /export function extractCriticalIssues\(/);
  const page = readFileSync(path.join(SRC, 'views', 'admin', 'DecisionsPage.vue'), 'utf8');
  assert.match(page, /from ['"]\.\.\/\.\.\/utils\/logStreamParser['"]/);
});

test('markdown sanitizeHref rejects protocol-relative // links', () => {
  const md = readFileSync(path.join(SRC, 'utils', 'markdown.ts'), 'utf8');
  assert.match(md, /\/\^\\\/\(\?!\\\/\)/, 'sanitizeHref must reject protocol-relative // URLs');
});

test('dashboard store removes _t cache buster to preserve CDN s-maxage micro-cache', () => {
  const store = readFileSync(path.join(SRC, 'stores', 'dashboard.ts'), 'utf8');
  assert.doesNotMatch(store, /\/api\/all\?_t=/);
  assert.match(store, /cache:\s*['"]no-cache['"]/);
});
