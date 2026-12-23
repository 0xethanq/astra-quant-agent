import { test } from 'node:test';
import assert from 'node:assert/strict';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const { DEFAULT_ADMIN_HOME, sanitizeAdminRedirect } = await import(
  pathToFileURL(path.resolve(import.meta.dirname, '..', 'src', 'router', 'authRedirect.ts')).href
);

test('sanitizeAdminRedirect allows valid same-origin /admin/ paths', () => {
  assert.equal(sanitizeAdminRedirect('/admin/strategy/risk'), '/admin/strategy/risk');
  assert.equal(sanitizeAdminRedirect('/admin/logs/decisions?cycle_id=abc'), '/admin/logs/decisions?cycle_id=abc');
  assert.equal(sanitizeAdminRedirect('/admin/system/version'), '/admin/system/version');
  assert.equal(sanitizeAdminRedirect(['/admin/notify']), '/admin/notify');
});

test('sanitizeAdminRedirect blocks open redirects, login loops, and non-admin paths', () => {
  for (const bad of [
    undefined,
    null,
    '',
    '/',
    '/docs',
    '/admin',
    '/admin/login',
    '/admin/login?redirect=/admin/agent',
    '/admin/login/foo',
    '//evil.com/admin/agent',
    'https://evil.com/admin/agent',
    '/admin\\evil',
    'javascript:alert(1)',
    '/admin/agent\nSet-Cookie:x=1',
  ]) {
    assert.equal(sanitizeAdminRedirect(bad), DEFAULT_ADMIN_HOME, `should reject ${String(bad)}`);
  }
});
