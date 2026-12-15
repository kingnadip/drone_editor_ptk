import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const read = (relative) => fs.readFileSync(path.join(root, relative), 'utf8');
const version = read('VERSION.txt');
const build = version.match(/^Build identity: (.+)$/m)?.[1];
const recovery = version.match(/^Recovery revision: (.+)$/m)?.[1];
const manifest = read('RELEASE_MANIFEST.md');
const start = read('start.bat');
const launcher = read('scripts/ops/launch_application.ps1');
const frontendRepair = read('scripts/ops/frontend_repair_launcher.ps1');
const aiMenu = read('scripts/ops/ai_setup_menu.ps1');
const aiRuntime = read('scripts/ops/ai_runtime_menu.ps1');
const aiCli = read('scripts/ops/ai_provision_cli.py');
const uaipStore = read('backend/app/core/uaip/store.py');
const provisioning = read('backend/app/core/uaip/provisioning.py');
const storageExport = read('scripts/ops/resolve_storage_export.ps1');
const processControl = read('scripts/ops/process_control_cli.ps1');
const managed = read('scripts/ops/run_managed.ps1');
const backendManaged = read('scripts/ops/run_backend_managed.ps1');
const browser = read('scripts/ops/browser_launch.ps1');
const cleanupBatch = read('scripts/ops/CLEANUP_PERMANENT.bat');
const identity = read('backend/app/core/release_identity.py');

assert.ok(build && recovery, 'VERSION.txt must contain release identity');
assert.ok(manifest.includes(build) && manifest.includes(`| Recovery revision | ${recovery} |`));
assert.ok(start.includes(`BUILD: ${build}`));
assert.ok(launcher.includes(`$build = '${build}'`));
assert.ok(identity.includes(`RECOVERY_REVISION = "${recovery}"`));

// A previous release's startup-state is historical; only the live owner lock/API
// identity may decide whether the current START is blocked.
assert.match(launcher, /\[HISTORY\]\[STALE_STATE\]/);
assert.doesNotMatch(launcher, /Write-Launch \('\[BLOCKED\] ' \+ \$description\)/);

// Frontend repair/build has one owner in backend startup; the old sidecar is inert.
assert.match(frontendRepair, /DEPRECATED/);
assert.match(frontendRepair, /tidak membuat proses npm\/Vite kedua/);
assert.doesNotMatch(managed, /Start-DvpFrontendRepairIfNeeded/);
assert.doesNotMatch(launcher, /Start-DvpFrontendRepairIfNeeded/);
assert.match(aiMenu, /DVP_PORTABLE_MODE/);

// Menu 2 must not bootstrap Python or mutate persistent workspace/UAIP state.
assert.match(aiMenu, /if \(-not \$systemPython -and \$script:ReadOnlyStatus\) \{\s*throw 'Python control-plane/);
assert.match(aiMenu, /if \(\$script:ReadOnlyStatus\) \{ return \$true \}/);
assert.match(aiMenu, /DVP-AI-diagnostics/);
assert.match(aiCli, /provisioning_status\(read_only=True\)/);
assert.match(uaipStore, /mode=ro/);
assert.match(uaipStore, /PRAGMA query_only=ON/);
assert.match(provisioning, /list_items\(sync=False, readonly=True\) if read_only else list_items\(\)/);
assert.match(provisioning, /_admission_status\(include_capacity=not read_only\)/);

// Folder browsing/status/maintenance must not silently repair or repin storage.
assert.match(storageExport, /Set-DvpStorageEnvironment -ReadOnly/);
assert.match(cleanupBatch, /set "PY="/);
assert.match(cleanupBatch, /where py\.exe/);
assert.match(cleanupBatch, /where python\.exe/);
assert.match(cleanupBatch, /:python_ready/);
assert.match(aiRuntime, /Set-DvpStorageEnvironment -ReadOnly/);

// Control actions and supervisors verify full release identity before trusting API.
for (const token of ['installation_id', 'frontend_source_fingerprint', 'recovery_revision', 'api/live']) {
  assert.ok(processControl.includes(token), `process control missing ${token}`);
  assert.ok(managed.includes(token), `managed runner missing ${token}`);
  assert.ok(backendManaged.includes(token), `backend runner missing ${token}`);
}
assert.match(aiRuntime, /\$stateRoot -ine \$expectedRoot/);
assert.match(aiRuntime, /\$h\.frontend_source_fingerprint -ne \$s\.frontend_source_fingerprint/);

// The dedicated DVP Chrome profile keeps dashboard refresh timers active while
// minimized; the user's normal Chrome profile is not modified.
assert.match(browser, /--user-data-dir/);
assert.match(browser, /--disable-background-timer-throttling/);
assert.match(browser, /--disable-renderer-backgrounding/);
assert.match(browser, /--disable-backgrounding-occluded-windows/);
assert.match(browser, /Page\.navigate/);

console.log('[HF9] PASS — cross-release startup state, frontend repair isolation, true read-only AI status, storage safety, process identity, and resource-aware browser behavior.');
