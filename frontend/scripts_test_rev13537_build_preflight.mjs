import { readFileSync, existsSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const frontendRoot = dirname(fileURLToPath(import.meta.url));
const repoRoot = resolve(frontendRoot, '..');
const read = (path) => readFileSync(path, 'utf8');
const pkg = JSON.parse(read(join(frontendRoot, 'package.json')));
const lock = JSON.parse(read(join(frontendRoot, 'package-lock.json')));
const version = pkg.version;
const errors = [];
const passed = [];
const check = (name, condition, detail = '') => {
  if (condition) passed.push(name);
  else errors.push(`FAIL ${name}${detail ? ` — ${detail}` : ''}`);
};

// Release documents have existed in both plain-text and Markdown-code formats.
// Accept either representation, but reject missing or duplicate declarations.
const APP_VERSION_LINE = /^\s*(?:[-*]\s*)?Application version:\s*`?([0-9]+\.[0-9]+\.[0-9]+)`?(?:\s*\([^)]*\))?\s*\.?\s*$/gim;
function parseSingleVersionDeclaration(source, label) {
  const matches = [...String(source || '').matchAll(APP_VERSION_LINE)];
  return {
    count: matches.length,
    value: matches.length === 1 ? matches[0][1] : null,
    detail: matches.length === 0 ? `${label}: deklarasi versi tidak ditemukan`
      : matches.length > 1 ? `${label}: ditemukan ${matches.length} deklarasi versi; harus tepat satu`
        : `${label}: ditemukan ${matches[0][1]}`,
  };
}
function countRootJsonProperty(source, property) {
  let depth = 0, inString = false, escaped = false, token = '', stringClosed = false, count = 0;
  for (let i = 0; i < source.length; i += 1) {
    const ch = source[i];
    if (inString) {
      if (escaped) { token += ch; escaped = false; continue; }
      if (ch === '\\') { escaped = true; continue; }
      if (ch === '"') {
        inString = false; stringClosed = true;
        let j = i + 1;
        while (/\s/.test(source[j] || '')) j += 1;
        if (depth === 1 && source[j] === ':' && token === property) count += 1;
        token = '';
        continue;
      }
      token += ch;
      continue;
    }
    if (ch === '"') { inString = true; token = ''; stringClosed = false; continue; }
    if (ch === '{') { depth += 1; continue; }
    if (ch === '}') { depth -= 1; continue; }
  }
  return count;
}
const versionFile = read(join(repoRoot, 'VERSION.txt'));
const backendConfig = read(join(repoRoot, 'backend/app/core/config.py'));
const appVersionMatches = [...backendConfig.matchAll(/^\s*APP_VERSION\s*=\s*[\"']([^\"']+)[\"']\s*$/gm)];
const releaseManifest = read(join(repoRoot, 'RELEASE_MANIFEST.md'));
const assetManifestText = read(join(frontendRoot, 'public/assets/asset-manifest.json'));
const assetManifest = JSON.parse(assetManifestText);
const versionFileDeclaration = parseSingleVersionDeclaration(versionFile, 'VERSION.txt');
const releaseDeclaration = parseSingleVersionDeclaration(releaseManifest, 'RELEASE_MANIFEST.md');
check('manifest parser accepts plain and Markdown-code version formats',
  parseSingleVersionDeclaration(`Application version: ${version}`, 'plain fixture').value === version &&
  parseSingleVersionDeclaration(`- Application version: \`${version}\` (API version: \`${version}\`).`, 'Markdown fixture').value === version);
check('manifest parser rejects missing and duplicate version declarations',
  parseSingleVersionDeclaration('No version declaration', 'missing fixture').count === 0 &&
  parseSingleVersionDeclaration(`Application version: ${version}\nApplication version: \`${version}\``, 'duplicate fixture').count === 2);

check('package.json has exactly one top-level version declaration', countRootJsonProperty(read(join(frontendRoot, 'package.json')), 'version') === 1,
  `found ${countRootJsonProperty(read(join(frontendRoot, 'package.json')), 'version')}`);
check('package-lock.json has exactly one top-level version declaration', countRootJsonProperty(read(join(frontendRoot, 'package-lock.json')), 'version') === 1,
  `found ${countRootJsonProperty(read(join(frontendRoot, 'package-lock.json')), 'version')}`);
check('frontend package and lockfile versions match', pkg.version === lock.version && pkg.version === lock.packages?.['']?.version,
  `package=${pkg.version}; lock=${lock.version}; lock.root=${lock.packages?.['']?.version ?? 'missing'}`);
check('backend APP_VERSION has exactly one declaration and matches frontend package', appVersionMatches.length === 1 && appVersionMatches[0][1] === version,
  `found=${appVersionMatches.length}; frontend=${version}; backend=${appVersionMatches[0]?.[1] ?? 'missing'}`);
check('VERSION.txt has exactly one supported version declaration', versionFileDeclaration.count === 1 && versionFileDeclaration.value === version,
  `${versionFileDeclaration.detail}; expected=${version}`);
check('release manifest has exactly one supported version declaration', releaseDeclaration.count === 1 && releaseDeclaration.value === version,
  `${releaseDeclaration.detail}; expected=${version}`);
check('asset manifest has exactly one app_version declaration', countRootJsonProperty(assetManifestText, 'app_version') === 1,
  `found ${countRootJsonProperty(assetManifestText, 'app_version')}`);
check('local asset manifest matches frontend package', assetManifest.app_version === version, `frontend=${version}; asset_manifest=${assetManifest.app_version ?? 'missing'}`);

const htmlEntries = ['index.html', 'sources/index.html', 'analysis/index.html', 'downloader/index.html', 'trimmer/index.html', 'compiler/index.html'];
for (const rel of htmlEntries) {
  const html = read(join(frontendRoot, rel));
  const tags = [...html.matchAll(/<script\b[^>]*>/gi)].map((match) => match[0]);
  const tag = tags.find((candidate) => /platform-motion\.js(?:[?"'])/i.test(candidate));
  const src = tag?.match(/\bsrc=["']([^"']+)["']/i)?.[1] || '';
  let parsed = null;
  try { parsed = new URL(src, 'http://localhost'); } catch {}
  const actual = parsed?.searchParams.get('v') || 'missing';
  check(`${rel} local motion runtime version`, Boolean(parsed && parsed.pathname === '/assets/motion/platform-motion.js' && actual === version),
    `expected /assets/motion/platform-motion.js?v=${version}; found ${src || 'no script tag'}`);
}

const sourcesHtml = read(join(frontendRoot, 'sources/index.html'));
for (const asset of ['platform-framework.css', 'sources-dashboard.css']) {
  const tags = [...sourcesHtml.matchAll(/<link\b[^>]*>/gi)].map((match) => match[0]);
  const tag = tags.find((candidate) => candidate.includes(`/sources-static/${asset}`));
  const href = tag?.match(/\bhref=["']([^"']+)["']/i)?.[1] || '';
  let parsed = null;
  try { parsed = new URL(href, 'http://localhost'); } catch {}
  const actual = parsed?.searchParams.get('v') || 'missing';
  check(`Sources ${asset} cache version`, Boolean(parsed && actual === version), `expected v=${version}; found ${href || 'no link tag'}`);
}

check('local motion runtime asset exists', existsSync(join(frontendRoot, 'public/assets/motion/platform-motion.js')),
  'frontend/public/assets/motion/platform-motion.js is missing');

if (errors.length) {
  console.error(`[REV135.37-PREFLIGHT] FAILED (${errors.length})`);
  for (const error of errors) console.error(error);
  process.exit(1);
}
console.log(`[REV135.37-PREFLIGHT] PASS — ${passed.length} release/runtime consistency checks; app version ${version}.`);
for (const item of passed) console.log(`  PASS ${item}`);
