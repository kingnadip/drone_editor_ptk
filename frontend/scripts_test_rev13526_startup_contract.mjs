import assert from 'node:assert/strict';
import fs from 'node:fs';
import { readFileSync } from 'node:fs';

const read = (path) => readFileSync(path, 'utf8');
const pkg = JSON.parse(read('package.json'));
const lock = JSON.parse(read('package-lock.json'));
const config = read('../backend/app/core/config.py');
const backendVersion = config.match(/APP_VERSION\s*=\s*['"]([^'"]+)['"]/ )?.[1];
const assetManifest = JSON.parse(read('public/assets/asset-manifest.json'));
assert.ok(backendVersion, 'backend APP_VERSION is declared');
assert.equal(pkg.version, backendVersion, 'frontend/backend application versions match');
assert.equal(lock.version, pkg.version, 'package-lock root version matches package.json');
assert.equal(lock.packages[''].version, pkg.version, 'package-lock package root version matches package.json');
assert.equal(assetManifest.app_version, pkg.version, 'public asset manifest uses the current application version');
for (const page of ['index.html', 'downloader/index.html', 'analysis/index.html', 'trimmer/index.html', 'compiler/index.html', 'sources/index.html']) {
  assert.ok(read(page).includes(`?v=${pkg.version}`), `${page} uses current versioned local assets`);
}
const startup = read('../scripts/ops/startup.py');
assert.ok(startup.includes('expected_app_version()'), 'launcher compares the backend health response with the frontend package version');
assert.ok(startup.includes('health_contract_error'), 'launcher keeps strict health identity validation');
const direct = read('../scripts/ops/launch_application.ps1');
assert.ok(direct.includes('Get-DvpHealthyBackend'), 'interactive launcher verifies backend identity');
assert.ok(direct.includes('$live.frontend_source_fingerprint -ne $state.frontend_source_fingerprint'), 'interactive launcher rejects stale frontend source');
assert.ok(direct.includes('$live.version -ne $script:expectedVersion'), 'interactive launcher rejects stale backend versions');
assert.ok(direct.includes('start_managed_hidden.ps1'), 'interactive launcher starts the hidden supervisor directly');
const managed = read('../scripts/ops/run_managed.ps1');
assert.ok(managed.includes('$h.version -eq $s.app_version') && managed.includes('$h.frontend_source_fingerprint -eq $s.frontend_source_fingerprint') && managed.includes('$h.admission_runtime.helper_available -eq $true'), 'managed launcher rejects stale backend, frontend and scheduler identities');
assert.ok(!fs.existsSync(new URL('../scripts/ops/request_start.ps1', import.meta.url)), 'obsolete multi-stage request launcher is removed');
console.log(`[REV135.26] PASS — frontend/backend/lockfile/asset version contract ${pkg.version}; direct startup health checks remain strict.`);
