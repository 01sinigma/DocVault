import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import ts from 'typescript';

const TESTS_DIR = path.dirname(fileURLToPath(import.meta.url));
const FRONTEND_DIR = path.resolve(TESTS_DIR, '..');
const SRC_DIR = path.join(FRONTEND_DIR, 'src');
const DIST_DIR = path.join(FRONTEND_DIR, 'dist');

const EXPECTED_LOCALE_CODES = ['de', 'es', 'fr', 'it', 'ja', 'ko', 'pt', 'ru', 'zh'];
const LAZY_TAB_CHUNKS = ['DocumentsView', 'GraphView', 'SystemMcpView'];
const VENDOR_CHUNK_PATTERNS = [
  /^vendor-react-.*\.js$/,
  /^vendor-cytoscape-.*\.js$/,
  /^vendor-markdown-.*\.js$/,
];
const MAX_ENTRY_BYTES = 650 * 1024;

function walkTsFiles(dir) {
  const results = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const fullPath = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      results.push(...walkTsFiles(fullPath));
    } else if (entry.name.endsWith('.ts') || entry.name.endsWith('.tsx')) {
      results.push(fullPath);
    }
  }
  return results.sort();
}

async function loadTsModule(filePath) {
  const source = fs.readFileSync(filePath, 'utf8');
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: {
      module: ts.ModuleKind.ESNext,
      target: ts.ScriptTarget.ES2022,
    },
  });
  const encoded = Buffer.from(outputText, 'utf8').toString('base64');
  return import(`data:text/javascript;base64,${encoded}`);
}

async function loadTsExport(filePath, exportName) {
  const mod = await loadTsModule(filePath);
  const exported = mod[exportName];
  assert.ok(exported && typeof exported === 'object', `Expected export "${exportName}" in ${filePath}`);
  return exported;
}

function extractPlaceholders(text) {
  return [...text.matchAll(/\{(\w+)\}/g)].map((m) => m[1]).sort();
}

describe('DocVault frontend smoke checks', () => {
  it('verifies 10-locale i18n parity, placeholders, and used t() keys', async () => {
    const en = await loadTsExport(path.join(SRC_DIR, 'i18n', 'en.ts'), 'en');
    const enKeys = Object.keys(en);
    assert.ok(enKeys.length >= 490, `Expected >= 490 keys in en.ts, got ${enKeys.length}`);

    for (const key of enKeys) {
      assert.equal(typeof en[key], 'string', `en.${key} must be a string`);
      assert.ok(en[key].length > 0, `en.${key} must not be empty`);
    }

    const localesDir = path.join(SRC_DIR, 'i18n', 'locales');
    const localeFiles = fs.readdirSync(localesDir).filter((f) => f.endsWith('.ts')).sort();
    assert.deepEqual(
      localeFiles.map((f) => f.replace(/\.ts$/, '')),
      EXPECTED_LOCALE_CODES,
      'Locale files must match the 9 non-English supported locales',
    );

    for (const code of EXPECTED_LOCALE_CODES) {
      const dict = await loadTsExport(path.join(localesDir, `${code}.ts`), code);
      const dictKeys = Object.keys(dict);
      const missing = enKeys.filter((k) => !Object.hasOwn(dict, k));
      const extra = dictKeys.filter((k) => !Object.hasOwn(en, k));

      assert.deepEqual(missing, [], `Locale "${code}" is missing keys: ${missing.join(', ')}`);
      assert.deepEqual(extra, [], `Locale "${code}" has extra keys: ${extra.join(', ')}`);

      for (const key of enKeys) {
        assert.equal(typeof dict[key], 'string', `${code}.${key} must be a string`);
        assert.ok(dict[key].length > 0, `${code}.${key} must not be empty`);
        assert.deepEqual(
          extractPlaceholders(dict[key]),
          extractPlaceholders(en[key]),
          `Placeholder mismatch for ${code}.${key}`,
        );
      }
    }

    const srcFiles = walkTsFiles(SRC_DIR);
    const usedKeys = new Set();
    const unknownKeys = [];
    for (const file of srcFiles) {
      const rel = path.relative(FRONTEND_DIR, file).replace(/\\/g, '/');
      const content = fs.readFileSync(file, 'utf8');
      for (const match of content.matchAll(/(?<![.\w$])t\(\s*['"]([^'"]+)['"]/g)) {
        const key = match[1];
        usedKeys.add(key);
        if (!Object.hasOwn(en, key)) {
          unknownKeys.push(`${rel}: ${key}`);
        }
      }
    }

    assert.ok(usedKeys.size > 0, 'Expected t() translation calls in src/');
    assert.deepEqual(unknownKeys, [], `Unknown t() keys referenced: ${unknownKeys.join(', ')}`);
  });

  it('enforces frontend security patterns and no hardcoded Cyrillic strings', () => {
    const forbidden = [
      { name: 'dangerouslySetInnerHTML', re: /\bdangerouslySetInnerHTML\b/ },
      { name: 'innerHTML assignment', re: /\binnerHTML\s*=/ },
      { name: 'window.confirm(', re: /\bwindow\.confirm\s*\(/ },
      { name: 'window.alert(', re: /\bwindow\.alert\s*\(/ },
      { name: 'window.prompt(', re: /\bwindow\.prompt\s*\(/ },
    ];

    const forbiddenHits = [];
    const missingNoopener = [];
    const cyrillicViolations = [];

    for (const file of walkTsFiles(SRC_DIR)) {
      const rel = path.relative(SRC_DIR, file).replace(/\\/g, '/');
      const lines = fs.readFileSync(file, 'utf8').split(/\r?\n/);

      for (let i = 0; i < lines.length; i += 1) {
        const line = lines[i];

        for (const rule of forbidden) {
          if (rule.re.test(line)) {
            forbiddenHits.push(`${rel}:${i + 1} (${rule.name})`);
          }
        }

        if (/\btarget\s*=\s*(?:\{\s*)?['"]_blank['"]/.test(line)) {
          const nearby = lines.slice(Math.max(0, i - 5), Math.min(lines.length, i + 6)).join('\n');
          if (!/\bnoopener\b/.test(nearby)) {
            missingNoopener.push(`${rel}:${i + 1}`);
          }
        }

        if (rel === 'i18n/locales/ru.ts' || !/[А-Яа-яЁё]/.test(line)) {
          continue;
        }
        if (rel === 'i18n/types.ts' && /nativeName:\s*['"][^'"]+['"]/.test(line)) {
          continue;
        }
        if (rel === 'i18n/index.tsx' && /^\s*[А-Яа-яЁё_]+:\s*'topic_\w+',?\s*$/.test(line)) {
          continue;
        }
        const withoutUncategorizedId = line.replace(/['"]Без_темы['"]/g, '');
        if (/[А-Яа-яЁё]/.test(withoutUncategorizedId)) {
          cyrillicViolations.push(`${rel}:${i + 1}: ${line.trim()}`);
        }
      }
    }

    assert.deepEqual(forbiddenHits, [], `Forbidden DOM/dialog APIs found: ${forbiddenHits.join(', ')}`);
    assert.deepEqual(missingNoopener, [], `target="_blank" missing rel="noopener": ${missingNoopener.join(', ')}`);
    assert.deepEqual(
      cyrillicViolations,
      [],
      `Hardcoded Cyrillic strings found outside allowlist:\n${cyrillicViolations.join('\n')}`,
    );
  });

  it('verifies production dist manifest, split vendor/locale/tab chunks, and entry size budget', () => {
    const indexHtmlPath = path.join(DIST_DIR, 'index.html');
    const manifestPath = path.join(DIST_DIR, 'manifest.json');
    const assetsDir = path.join(DIST_DIR, 'assets');

    assert.ok(fs.existsSync(indexHtmlPath), 'dist/index.html must exist');
    assert.ok(fs.existsSync(manifestPath), 'dist/manifest.json must exist');
    assert.ok(fs.existsSync(assetsDir), 'dist/assets/ must exist');

    const manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf8'));
    assert.ok(manifest.name, 'dist/manifest.json must define a non-empty name');

    const indexHtml = fs.readFileSync(indexHtmlPath, 'utf8');
    assert.match(indexHtml, /href=["']\/manifest\.json["']/, 'index.html must link /manifest.json');

    const entryScriptMatch = indexHtml.match(/src=["']\/assets\/(index-[^"']+\.js)["']/);
    assert.ok(entryScriptMatch, 'index.html must reference a hashed /assets/index-*.js entry bundle');

    const assetFiles = fs.readdirSync(assetsDir);
    assert.ok(
      assetFiles.includes(entryScriptMatch[1]),
      `Entry script ${entryScriptMatch[1]} referenced by index.html must exist in dist/assets/`,
    );

    for (const pattern of VENDOR_CHUNK_PATTERNS) {
      assert.ok(
        assetFiles.some((f) => pattern.test(f)),
        `Missing split vendor chunk matching ${pattern}`,
      );
    }

    for (const code of EXPECTED_LOCALE_CODES) {
      const pattern = new RegExp(`^${code}-.*\\.js$`);
      assert.ok(
        assetFiles.some((f) => pattern.test(f)),
        `Missing lazy locale chunk for "${code}"`,
      );
    }

    for (const tab of LAZY_TAB_CHUNKS) {
      const pattern = new RegExp(`^${tab}-.*\\.js$`);
      assert.ok(
        assetFiles.some((f) => pattern.test(f)),
        `Missing lazy tab chunk for "${tab}"`,
      );
    }

    const entryChunks = assetFiles.filter((f) => /^index-.*\.js$/.test(f));
    assert.ok(entryChunks.length >= 1, 'Expected at least one index-*.js entry chunk');
    for (const chunk of entryChunks) {
      const sizeBytes = fs.statSync(path.join(assetsDir, chunk)).size;
      assert.ok(
        sizeBytes < MAX_ENTRY_BYTES,
        `Entry bundle ${chunk} is ${sizeBytes} bytes, exceeding ${MAX_ENTRY_BYTES} byte regression limit`,
      );
    }
  });

  it('verifies graphLabels formatting, anti-collision priority, and clampPaneValue helpers', async () => {
    const graphLabels = await loadTsModule(path.join(SRC_DIR, 'utils', 'graphLabels.ts'));
    assert.equal(graphLabels.extractFileExtBadge('Contract_2025_Rent.pdf'), 'PDF');
    assert.equal(graphLabels.extractFileExtBadge('invoice.docx'), 'DOCX');
    assert.equal(graphLabels.extractFileExtBadge('README'), '');

    assert.equal(
      graphLabels.formatGraphNodeLabel('2025_Rent__Contract_Signed.pdf', 'document', 30),
      '2025 Rent Contract Signed',
    );
    assert.equal(
      graphLabels.formatGraphNodeLabel('Very_Long_Document_Name_Exceeding_Limit.pdf', 'document', 18),
      'Very Long Documen…',
    );
    assert.equal(graphLabels.formatGraphNodeLabel('ACME GmbH', 'entity', 30), 'ACME GmbH');

    const visible = graphLabels.computeVisibleLabelIds(
      [
        { id: 'low', x: 100, y: 100, width: 80, height: 20, priority: 10 },
        { id: 'high', x: 104, y: 102, width: 80, height: 20, priority: 90 },
        { id: 'forced', x: 102, y: 101, width: 80, height: 20, priority: 1, alwaysShow: true },
        { id: 'far', x: 400, y: 300, width: 80, height: 20, priority: 5 },
      ],
      6,
    );
    assert.equal(visible.has('forced'), true, 'alwaysShow label must remain visible');
    assert.equal(visible.has('high'), false, 'overlapping lower-priority label after forced box must be hidden');
    assert.equal(visible.has('low'), false, 'overlapping low-priority label must be hidden');
    assert.equal(visible.has('far'), true, 'non-overlapping label must remain visible');

    const visibleNoForced = graphLabels.computeVisibleLabelIds(
      [
        { id: 'a', x: 100, y: 100, width: 80, height: 20, priority: 10 },
        { id: 'b', x: 110, y: 104, width: 80, height: 20, priority: 50 },
      ],
      6,
    );
    assert.deepEqual([...visibleNoForced], ['b']);

    const paneSource = fs.readFileSync(path.join(SRC_DIR, 'hooks', 'usePaneSizes.ts'), 'utf8');
    const stripped = paneSource.replace(/^import\s+.*?;$/m, '');
    const { outputText } = ts.transpileModule(stripped, {
      compilerOptions: {
        module: ts.ModuleKind.ESNext,
        target: ts.ScriptTarget.ES2022,
      },
    });
    const paneHooks = await import(`data:text/javascript;base64,${Buffer.from(outputText, 'utf8').toString('base64')}`);
    assert.equal(paneHooks.clampPaneValue(100, 200, 500), 200);
    assert.equal(paneHooks.clampPaneValue(999, 200, 500), 500);
    assert.equal(paneHooks.clampPaneValue(350, 200, 500), 350);
    assert.equal(paneHooks.clampPaneValue(Number.NaN, 200, 500), 200);

    const chunkRecovery = await loadTsModule(path.join(SRC_DIR, 'utils', 'chunkRecovery.ts'));
    assert.equal(
      chunkRecovery.isChunkLoadError(new TypeError('Failed to fetch dynamically imported module: http://127.0.0.1/a.js')),
      true,
    );
    assert.equal(chunkRecovery.isChunkLoadError(new Error('Loading chunk 123 failed')), true);
    assert.equal(chunkRecovery.isChunkLoadError({ name: 'ChunkLoadError', message: 'boom' }), true);
    assert.equal(chunkRecovery.isChunkLoadError(new Error('Regular runtime bug')), false);
  });
});
