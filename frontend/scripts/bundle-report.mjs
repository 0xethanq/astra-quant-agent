import fs from 'node:fs';
import path from 'node:path';
import zlib from 'node:zlib';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const DIST_DIR = path.resolve(__dirname, '../dist');
const ASSETS_DIR = path.join(DIST_DIR, 'assets');
const INDEX_HTML = path.join(DIST_DIR, 'index.html');

if (!fs.existsSync(INDEX_HTML) || !fs.existsSync(ASSETS_DIR)) {
  console.error('dist/ not found. Run `npm run build` first.');
  process.exit(1);
}

const enforceBudget = process.argv.includes('--budget');

function kb(bytes) {
  return `${(bytes / 1024).toFixed(1)} KB`;
}

function measureFile(absPath) {
  const buf = fs.readFileSync(absPath);
  return {
    name: path.basename(absPath),
    raw: buf.length,
    gz: zlib.gzipSync(buf, { level: 9 }).length,
    br: zlib.brotliCompressSync(buf).length,
  };
}

const html = fs.readFileSync(INDEX_HTML, 'utf8');
const initialRefs = new Set();
for (const match of html.matchAll(/(?:src|href)="\/assets\/([^"]+)"/g)) {
  initialRefs.add(match[1]);
}

const assetFiles = fs
  .readdirSync(ASSETS_DIR)
  .filter(f => fs.statSync(path.join(ASSETS_DIR, f)).isFile())
  .map(f => measureFile(path.join(ASSETS_DIR, f)));

const initialAssets = assetFiles
  .filter(a => initialRefs.has(a.name))
  .sort((a, b) => b.gz - a.gz);

const jsCssAssets = assetFiles
  .filter(a => a.name.endsWith('.js') || a.name.endsWith('.css'))
  .sort((a, b) => b.gz - a.gz);

const imageAssets = assetFiles
  .filter(a => /\.(png|jpe?g|webp|svg|gif)$/i.test(a.name))
  .sort((a, b) => b.raw - a.raw);

const sum = (list, key) => list.reduce((acc, item) => acc + item[key], 0);

console.log('\n=== AstraQuant Frontend Bundle & Critical Path Report ===\n');
console.log('1. Initial Critical Path (index.html entry + modulepreload + entry CSS):');
for (const item of initialAssets) {
  console.log(
    `   - ${item.name.padEnd(42)} raw=${kb(item.raw).padStart(9)}  gz=${kb(item.gz).padStart(8)}  br=${kb(item.br).padStart(8)}`,
  );
}
const initRaw = sum(initialAssets, 'raw');
const initGz = sum(initialAssets, 'gz');
const initBr = sum(initialAssets, 'br');
console.log(
  `   TOTAL INITIAL CRITICAL PATH:${' '.repeat(17)} raw=${kb(initRaw).padStart(9)}  gz=${kb(initGz).padStart(8)}  br=${kb(initBr).padStart(8)}\n`,
);

console.log('2. Largest JS/CSS Chunks (Top 18 by gzip):');
for (const item of jsCssAssets.slice(0, 18)) {
  const tag = initialRefs.has(item.name) ? '[init]' : '[lazy]';
  console.log(
    `   ${tag} ${item.name.padEnd(38)} raw=${kb(item.raw).padStart(9)}  gz=${kb(item.gz).padStart(8)}`,
  );
}

console.log('\n3. Bundled Images in dist/assets (Top 10):');
if (imageAssets.length === 0) {
  console.log('   (none)');
} else {
  for (const item of imageAssets.slice(0, 10)) {
    console.log(`   - ${item.name.padEnd(42)} raw=${kb(item.raw).padStart(9)}`);
  }
}

const totalJsCssRaw = sum(jsCssAssets, 'raw');
const totalJsCssGz = sum(jsCssAssets, 'gz');
console.log(
  `\nSummary: ${jsCssAssets.length} JS/CSS chunks (${kb(totalJsCssRaw)} raw / ${kb(totalJsCssGz)} gz total), ${imageAssets.length} hashed images.\n`,
);

if (enforceBudget) {
  const entryJs = initialAssets.find(a => /^index-.*\.js$/.test(a.name));
  const failures = [];
  if (entryJs && entryJs.gz > 50 * 1024) {
    failures.push(`Entry JS (${entryJs.name}) gzip ${kb(entryJs.gz)} exceeded 50.0 KB budget`);
  }
  if (initGz > 140 * 1024) {
    failures.push(`Total initial critical path gzip ${kb(initGz)} exceeded 140.0 KB budget`);
  }
  if (failures.length > 0) {
    console.error('Bundle budget check FAILED:');
    for (const f of failures) console.error(`  - ${f}`);
    process.exit(1);
  }
  console.log('Bundle budget check PASSED.');
}
