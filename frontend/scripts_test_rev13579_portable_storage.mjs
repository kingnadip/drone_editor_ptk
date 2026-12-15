import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const read = (relative) => fs.readFileSync(path.resolve(here, relative), 'utf8');
const root = path.resolve(here, '..');
const marker = JSON.parse(read('../DVP_PORTABLE_MODE.json'));
const start = read('../start.bat');
const scheduler = read('../scripts/ops/install_24_7.ps1');
const resolver = read('../scripts/ops/resolve_storage.ps1');
const exportResolver = read('../scripts/ops/resolve_storage_export.ps1');
const portable = read('../scripts/ops/portable_workspace.py');
const startup = read('../scripts/ops/startup.py');
const repair = read('../scripts/ops/frontend_repair_launcher.ps1');
const managed = read('../scripts/ops/run_managed.ps1');
const launcher = read('../scripts/ops/launch_application.ps1');
const browser = read('../scripts/ops/browser_launch.ps1');
const provisionConfig = JSON.parse(read('../config/uaip/provisioning.json'));
const provision = read('../backend/app/core/uaip/provisioning.py');
const status = read('../scripts/ops/status_24_7.ps1');

assert.equal(marker.mode, 'portable');
assert.equal(marker.storage_root, '.dvp');
assert.match(resolver, /DVP_PORTABLE_MODE/);
assert.match(resolver, /DVP_PORTABLE_ROOT/);
assert.match(exportResolver, /DVP_PORTABLE_MODE/);
assert.match(exportResolver, /DVP_PORTABLE_ROOT/);
assert.match(start, /DVP_PORTABLE_MODE\.json/);
assert.doesNotMatch(start, /ensure_admin|RunAs|fltmc >nul/);
assert.match(start, /DroneVideoPlatform_Rev135\.76\.8_Patch39_HF19\.bat/);

const launchers = fs.readdirSync(root).filter((name) => /^DroneVideoPlatform_Rev.*\.bat$/i.test(name));
assert.deepEqual(launchers, ['DroneVideoPlatform_Rev135.76.8_Patch49_HF29.bat']);

assert.match(scheduler, /<LogonType>InteractiveToken<\/LogonType>/);
assert.match(scheduler, /<WakeToRun>false<\/WakeToRun>/);
assert.match(scheduler, /<LogonTrigger>/);
assert.match(scheduler, /SessionStateChangeTrigger/);
assert.match(scheduler, /Power-Troubleshooter/);
assert.match(scheduler, /Assert-DvpNoForeignBackend/);
assert.match(scheduler, /managed-owner\.lock/);
assert.match(scheduler, /Remove-KnownStaleTask \$wakeTaskName/);
assert.doesNotMatch(scheduler, /<LogonType>Password<\/LogonType>|<TimeTrigger>|<Interval>PT5M<\/Interval>/);
assert.doesNotMatch(scheduler, /Read-Host[^\n]*password/i);

assert.match(portable, /legacy-home/);
assert.match(portable, /legacy-control/);
assert.match(portable, /ledger-archived-reset/);
assert.match(portable, /uaip_ledger_reset/);
assert.match(portable, /quick_check/);
assert.match(portable, /existing_package_data_adopted/);
assert.match(portable, /operational_database_preserved/);
assert.match(portable, /shutil\.rmtree\(source\)/);
assert.match(startup, /portable_workspace\.py/);
assert.match(startup, /legacy tidak diimpor ulang/);

assert.match(repair, /DEPRECATED/);
assert.match(repair, /tidak membuat proses npm\/Vite kedua/);
assert.doesNotMatch(managed, /Start-DvpFrontendRepairIfNeeded/);
assert.doesNotMatch(launcher, /Start-DvpFrontendRepairIfNeeded/);
assert.match(startup, /start_frontend_repair_in_background/);
assert.match(managed, /DVP_AUTO_FRONTEND_REPAIR = '0'/);
assert.match(browser, /browser-profile/);

assert.equal(provisionConfig.automatic_provisioning, true);
assert.equal(provisionConfig.execution_mode, 'standalone_worker');
assert.equal(provisionConfig.auto_start_profile, 'all_safe');
assert.match(provision, /launch_standalone_worker/);
assert.match(provision, /execution_mode/);
assert.match(status, /TimeoutSec 20/);
assert.match(status, /Inventaris database persisten belum terbaca: /);

console.log('PASS HF18 portable data adoption/fail-closed upgrade, fresh-install archive, passwordless logon scheduler, persistent frontend cache, and standalone AI provisioning contracts.');
