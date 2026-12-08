import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import ts from 'typescript';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const FRONTEND_ROOT = path.resolve(__dirname, '..');
const SRC_DIR = path.join(FRONTEND_ROOT, 'src');
const LOCALES_ZH = path.join(SRC_DIR, 'locales', 'zh');
const LOCALES_EN = path.join(SRC_DIR, 'locales', 'en');

function walkFiles(dir, exts) {
  const out = [];
  if (!fs.existsSync(dir)) return out;
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      out.push(...walkFiles(full, exts));
    } else if (exts.some(ext => entry.name.endsWith(ext))) {
      out.push(full);
    }
  }
  return out;
}

function relPath(p) {
  return path.relative(FRONTEND_ROOT, p).replace(/\\/g, '/');
}

function checkScriptAst(sourceText, fileLabel, lineOffset, issues) {
  const sf = ts.createSourceFile(
    fileLabel,
    sourceText,
    ts.ScriptTarget.Latest,
    true,
    fileLabel.endsWith('.tsx') ? ts.ScriptKind.TSX : ts.ScriptKind.TS,
  );

  function visit(node) {
    if (ts.isDebuggerStatement(node)) {
      const { line } = sf.getLineAndCharacterOfPosition(node.getStart(sf));
      issues.push(`${fileLabel}:${line + 1 + lineOffset}: disallowed debugger statement`);
    } else if (ts.isCallExpression(node) && ts.isPropertyAccessExpression(node.expression)) {
      const target = node.expression;
      if (
        ts.isIdentifier(target.expression)
        && target.expression.text === 'console'
        && target.name.text === 'log'
      ) {
        const { line } = sf.getLineAndCharacterOfPosition(node.getStart(sf));
        issues.push(`${fileLabel}:${line + 1 + lineOffset}: leftover console.log() call`);
      }
    }
    ts.forEachChild(node, visit);
  }

  visit(sf);
}

function checkTemplateVHtml(vueSource, fileLabel, issues) {
  const stripped = vueSource.replace(/<!--[\s\S]*?-->/g, m => {
    // Preserve allow comments and newline offsets
    return m.includes('lint-allow-v-html')
      ? m
      : m.replace(/[^\n]/g, ' ');
  });
  const lines = stripped.split(/\r?\n/);
  for (let i = 0; i < lines.length; i++) {
    if (/\bv-html\b/.test(lines[i])) {
      const windowLines = lines.slice(Math.max(0, i - 16), i + 1).join('\n');
      if (!windowLines.includes('lint-allow-v-html')) {
        issues.push(`${fileLabel}:${i + 1}: disallowed v-html without lint-allow-v-html justification`);
      }
    }
  }
}

function checkSourceHygiene(issues) {
  for (const file of walkFiles(SRC_DIR, ['.ts', '.vue'])) {
    const label = relPath(file);
    const content = fs.readFileSync(file, 'utf8');
    if (file.endsWith('.ts')) {
      checkScriptAst(content, label, 0, issues);
      continue;
    }
    // Extract <script ...> blocks from Vue SFC
    const scriptRe = /<script\b[^>]*>([\s\S]*?)<\/script>/gi;
    let match;
    while ((match = scriptRe.exec(content)) !== null) {
      const prefix = content.slice(0, match.index + match[0].indexOf('>') + 1);
      const lineOffset = prefix.split(/\r?\n/).length - 1;
      checkScriptAst(match[1], label, lineOffset, issues);
    }
    checkTemplateVHtml(content, label, issues);
  }
}

function unwrapInit(node) {
  let cur = node;
  while (cur && (ts.isAsExpression(cur) || ts.isSatisfiesExpression(cur) || ts.isParenthesizedExpression(cur))) {
    cur = cur.expression;
  }
  return cur;
}

function propKeyName(nameNode) {
  if (!nameNode) return null;
  if (ts.isIdentifier(nameNode) || ts.isStringLiteral(nameNode) || ts.isNumericLiteral(nameNode)) {
    return String(nameNode.text);
  }
  return null;
}

function collectObjectKeys(objNode, prefix, out) {
  for (const prop of objNode.properties) {
    if (ts.isPropertyAssignment(prop)) {
      const key = propKeyName(prop.name);
      if (!key) continue;
      const fullKey = prefix ? `${prefix}.${key}` : key;
      const init = unwrapInit(prop.initializer);
      if (init && ts.isObjectLiteralExpression(init)) {
        collectObjectKeys(init, fullKey, out);
      } else {
        out.add(fullKey);
      }
    } else if (ts.isShorthandPropertyAssignment(prop)) {
      const key = prop.name.text;
      out.add(prefix ? `${prefix}.${key}` : key);
    }
  }
}

function extractLocaleFileKeys(filePath) {
  const text = fs.readFileSync(filePath, 'utf8');
  const sf = ts.createSourceFile(filePath, text, ts.ScriptTarget.Latest, true, ts.ScriptKind.TS);
  const keys = new Set();
  for (const stmt of sf.statements) {
    if (!ts.isVariableStatement(stmt)) continue;
    const isExported = stmt.modifiers?.some(m => m.kind === ts.SyntaxKind.ExportKeyword);
    if (!isExported) continue;
    for (const decl of stmt.declarationList.declarations) {
      if (!decl.initializer) continue;
      const init = unwrapInit(decl.initializer);
      if (init && ts.isObjectLiteralExpression(init)) {
        collectObjectKeys(init, '', keys);
      }
    }
  }
  return keys;
}

function checkLocaleParity(issues) {
  const zhFiles = walkFiles(LOCALES_ZH, ['.ts'])
    .map(p => path.relative(LOCALES_ZH, p).replace(/\\/g, '/'))
    .sort();
  const enFiles = walkFiles(LOCALES_EN, ['.ts'])
    .map(p => path.relative(LOCALES_EN, p).replace(/\\/g, '/'))
    .sort();

  const zhSet = new Set(zhFiles);
  const enSet = new Set(enFiles);
  for (const rel of zhFiles) {
    if (!enSet.has(rel)) issues.push(`locale missing in en/: ${rel}`);
  }
  for (const rel of enFiles) {
    if (!zhSet.has(rel)) issues.push(`locale missing in zh/: ${rel}`);
  }

  for (const rel of zhFiles) {
    if (!enSet.has(rel)) continue;
    if (path.basename(rel) === 'index.ts') continue;
    const zhKeys = extractLocaleFileKeys(path.join(LOCALES_ZH, rel));
    const enKeys = extractLocaleFileKeys(path.join(LOCALES_EN, rel));
    for (const k of zhKeys) {
      if (!enKeys.has(k)) issues.push(`locale key mismatch (${rel}): "${k}" exists in zh/ but missing in en/`);
    }
    for (const k of enKeys) {
      if (!zhKeys.has(k)) issues.push(`locale key mismatch (${rel}): "${k}" exists in en/ but missing in zh/`);
    }
  }
}

const issues = [];
checkSourceHygiene(issues);
checkLocaleParity(issues);

if (issues.length > 0) {
  console.error(`Frontend lint failed with ${issues.length} issue(s):`);
  for (const item of issues) console.error(`  - ${item}`);
  process.exit(1);
}

console.log('Frontend lint passed (0 issues across src/*.{ts,vue} and zh/en locale parity).');
