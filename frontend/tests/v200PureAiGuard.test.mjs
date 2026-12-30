import test from 'node:test';
import assert from 'node:assert/strict';
import { readdirSync, readFileSync, statSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const LOCALES_DIR = path.join(ROOT, 'src/locales');

function walkFiles(dir) {
  const out = [];
  for (const name of readdirSync(dir)) {
    const full = path.join(dir, name);
    if (statSync(full).isDirectory()) out.push(...walkFiles(full));
    else if (full.endsWith('.ts')) out.push(full);
  }
  return out;
}

test('AstraQuant 2.0: user-facing locale values contain zero V2/V3/Playbook/Placebo/S4/S5 gimmicks', () => {
  const forbidden = /\b(V2|V3|quant_pure|Playbook|Placebo|S4\/S5|council_veto|Legacy vs V2)\b|V3\s*量化|V2\s*策略|V3\s*策略|V3\s*风险|安慰剂|战法\s*Playbook/;
  const allowedContexts = /(DeepSeek-V3|deepseek-v3|\/bot\/v2\/|api\/v2|OKX V5)/;
  const violations = [];

  for (const file of walkFiles(LOCALES_DIR)) {
    const lines = readFileSync(file, 'utf8').split('\n');
    for (let i = 0; i < lines.length; i += 1) {
      const line = lines[i];
      // Extract string literal values only (ignore internal JS object keys)
      const colon = line.indexOf(':');
      if (colon < 0) continue;
      const valuePart = line.slice(colon + 1);
      if (allowedContexts.test(valuePart)) continue;
      if (forbidden.test(valuePart)) {
        violations.push(`${path.relative(ROOT, file)}:${i + 1}: ${valuePart.trim()}`);
      }
    }
  }
  assert.deepEqual(violations, []);
});
