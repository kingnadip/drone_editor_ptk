import assert from 'node:assert/strict';
import { existsSync, readFileSync, statSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const frontendRoot = dirname(fileURLToPath(import.meta.url));
const root = resolve(frontendRoot, '..');
const read = (path) => readFileSync(join(root, path), 'utf8');
const pkg = JSON.parse(read('frontend/package.json'));
const version = read('VERSION.txt');
const identity = read('backend/app/core/release_identity.py');
const start = read('start.bat');
const launcher = read('scripts/ops/launch_application.ps1');
const manifest = read('RELEASE_MANIFEST.md');
const architecture = read('SYSTEM_ARCHITECTURE.md');
const readme = read('README.md');
const daily = read('backend/app/services/daily_monitoring.py');
const strategy = read('backend/app/services/strategy_postgres.py');
const wrapper = read('DroneVideoPlatform_Rev135.76.8_Patch49_HF29.bat');
const browser = read('scripts/ops/browser_launch.ps1');
const runner = read('scripts/ops/run_managed.ps1');
const versionInfo = read('VERSION.txt');
const archivePath = join(root, 'docs/REFERENCE_NOTES_ARCHIVE.zip');
const build = versionInfo.match(/^Build identity: (.+)$/m)?.[1] || versionInfo.match(/^Launcher patch: (.+)$/m)?.[1];
const recovery = versionInfo.match(/^Recovery revision: (.+)$/m)?.[1];
assert.ok(build, 'VERSION.txt must declare the active build identity');
assert.ok(recovery, 'VERSION.txt must declare the active recovery revision');

assert.equal(pkg.version, '2.93.38');
assert.ok(identity.includes(`RECOVERY_REVISION = "${recovery}"`));
assert.match(version, /Application version: 2\.93\.38/);
assert.ok(version.includes(`Recovery revision: ${recovery}`));
assert.ok(version.includes(`Launcher patch: ${build}`));
assert.ok(start.includes(`BUILD: ${build}`));
assert.ok(launcher.includes(`$build = '${build}'`));
assert.ok(manifest.includes(build));
assert.ok(manifest.includes(`| Recovery revision | ${recovery} |`));
assert.ok(readme.includes(build));
assert.ok(architecture.includes(build));

// Daily Monitoring must return cached local dates immediately and never call
// the blocking Strategy reader on the request path.
assert.match(daily, /from \.strategy_postgres import cached_event_dates/);
assert.match(daily, /for raw in cached_event_dates\(/);
assert.doesNotMatch(daily, /from \.strategy_postgres import available_event_dates/);
assert.match(strategy, /def available_event_dates\(limit=5000\):/);
const cachedStart = strategy.indexOf('def cached_event_dates(');
const cachedEnd = strategy.indexOf('\ndef is_reader(', cachedStart);
assert.ok(cachedStart >= 0 && cachedEnd > cachedStart, 'cached date projection function is present');
const cachedFunction = strategy.slice(cachedStart, cachedEnd);
assert.match(cachedFunction, /return available_event_dates\(bounded_limit\)/);
assert.doesNotMatch(cachedFunction, /_connect|_LOCK\.acquire|threading\.Thread/);

// The menu wrapper must preserve the underlying error and keep the console
// visible when a double-clicked launcher returns a failure.
assert.match(wrapper, /if not exist "%~dp0start\.bat"/i);
assert.match(wrapper, /call "%~dp0start\.bat" \/menu/i);
assert.match(wrapper, /set "DVP_MENU_RC=%ERRORLEVEL%"/i);
assert.match(wrapper, /if not "%DVP_MENU_RC%"=="0"/i);
assert.match(wrapper, /pause/i);
assert.match(wrapper, /endlocal & exit \/b %DVP_MENU_RC%/i);

// Historical notes stay consolidated in one compact ZIP; do not expand dozens
// of loose markdown/revision files into the release root.
assert.ok(existsSync(archivePath), 'consolidated historical notes archive is required');
assert.ok(statSync(archivePath).size > 1024, 'historical notes archive must not be empty');
for (const name of ['REV13560_PATCH18_AUDIT.md', 'REV13563_PATCH21_AUDIT.md', 'REV13574_PATCH32_AUDIT.md']) {
  assert.ok(!existsSync(join(root, name)), `${name} must not be scattered in the release root`);
}
assert.match(browser, /Register-ObjectEvent -InputObject \$Process -EventName Exited/);
assert.match(browser, /dotnet_process_exited_event/);
assert.match(runner, /\.NET Process\.Exited watcher/);
assert.match(read('start.bat'), /START lokal tidak menunggu CIM, Task Scheduler/);
assert.match(read('start.bat'), /Patch baru tidak akan dijalankan bersamaan/);

console.log('[REV135.76.8-HF13] PASS — async date projection, visible menu errors, synchronized release identity and consolidated history.');
