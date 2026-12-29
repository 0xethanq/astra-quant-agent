/**
 * Public dashboard views and components must never reference lazy-loaded
 * `admin.*` or `docs.*` i18n keys, otherwise users who land on `/` without
 * visiting `/admin` or `/docs` first see raw translation keys like
 * `admin.shell.collapse`.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync, statSync } from 'node:fs';
import path from 'node:path';

const SRC = path.resolve(import.meta.dirname, '..', 'src');

function collectFiles(target, out = []) {
  const st = statSync(target);
  if (st.isFile()) {
    if (target.endsWith('.vue') || target.endsWith('.ts')) out.push(target);
    return out;
  }
  for (const name of readdirSync(target)) {
    collectFiles(path.join(target, name), out);
  }
  return out;
}

const PUBLIC_TARGETS = [
  path.join(SRC, 'layouts', 'DashboardLayout.vue'),
  path.join(SRC, 'components', 'dashboard'),
  path.join(SRC, 'views', 'dashboard'),
];

test('Public dashboard components do not reference lazy-loaded admin.* or docs.* locale keys', () => {
  const offenders = [];
  const keyPattern = /['"`]((?:admin|docs)\.[a-zA-Z0-9_.]+)['"`]/g;
  for (const root of PUBLIC_TARGETS) {
    for (const file of collectFiles(root)) {
      const content = readFileSync(file, 'utf8');
      for (const m of content.matchAll(keyPattern)) {
        offenders.push(`${path.relative(SRC, file)} -> ${m[1]}`);
      }
    }
  }
  assert.deepEqual(
    offenders,
    [],
    `Public dashboard files must use public locale namespaces (dash/nav/common), found: ${offenders.join(', ')}`,
  );
});
