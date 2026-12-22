/**
 * Guard against Temporal Dead Zone (TDZ) crashes in Vue <script setup> blocks.
 *
 * Vue's `watch(computedRef, ...)` synchronously evaluates the watched computed
 * getter during setup() to collect reactive dependencies. If that computed
 * (directly or transitively) reads a `const`/`let` binding declared later in
 * `<script setup>`, setup() throws `ReferenceError: Cannot access '...' before initialization`.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readdirSync, readFileSync, statSync } from 'node:fs';
import path from 'node:path';

const SRC = path.resolve(import.meta.dirname, '..', 'src');

function collectVueFiles(dir) {
  const results = [];
  for (const entry of readdirSync(dir)) {
    const full = path.join(dir, entry);
    const st = statSync(full);
    if (st.isDirectory()) {
      results.push(...collectVueFiles(full));
    } else if (entry.endsWith('.vue')) {
      results.push(full);
    }
  }
  return results.sort();
}

test('no Vue <script setup> watch() synchronously evaluates a computed referencing a later declaration (TDZ)', () => {
  const violations = [];

  for (const file of collectVueFiles(SRC)) {
    const content = readFileSync(file, 'utf8');
    const match = content.match(/<script\s+setup[^>]*>([\s\S]*?)<\/script>/);
    if (!match) continue;

    const script = match[1];
    const lines = script.split(/\r?\n/);

    const declLine = new Map();
    lines.forEach((line, idx) => {
      const dm = line.match(/^(?:const|let)\s+(\w+)\s*=/);
      if (dm) declLine.set(dm[1], idx + 1);
    });

    const computedBodies = new Map();
    for (const cm of script.matchAll(/^const\s+(\w+)\s*=\s*computed(?:<[^>]*>)?\(([\s\S]*?)\n\);/gm)) {
      computedBodies.set(cm[1], cm[2]);
    }
    for (const cm of script.matchAll(/^const\s+(\w+)\s*=\s*computed(?:<[^>]*>)?\(([^\n]+)\);/gm)) {
      computedBodies.set(cm[1], cm[2]);
    }

    lines.forEach((line, idx) => {
      const watchLine = idx + 1;
      const wm = line.match(/^watch\(\s*(\w+)\s*,/);
      if (!wm) return;

      const rootTarget = wm[1];
      const visited = new Set();
      const stack = [rootTarget];
      while (stack.length > 0) {
        const cur = stack.pop();
        if (visited.has(cur)) continue;
        visited.add(cur);

        const curDecl = declLine.get(cur);
        if (curDecl !== undefined && curDecl > watchLine) {
          violations.push(
            `${path.relative(SRC, file)}:${watchLine}: watch(${rootTarget}) reads '${cur}' declared later at script line ${curDecl}`,
          );
        }

        const body = computedBodies.get(cur);
        if (!body) continue;
        for (const [name, nameDecl] of declLine.entries()) {
          if (name === cur) continue;
          const identRe = new RegExp(`\\b${name}\\b`);
          if (!identRe.test(body)) continue;
          if (nameDecl > watchLine) {
            violations.push(
              `${path.relative(SRC, file)}:${watchLine}: watch(${rootTarget}) -> ${cur} reads '${name}' declared later at script line ${nameDecl}`,
            );
          }
          if (computedBodies.has(name)) {
            stack.push(name);
          }
        }
      }
    });
  }

  assert.deepEqual(violations, []);
});
