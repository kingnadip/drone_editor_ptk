import fs from 'node:fs';
import path from 'node:path';
import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';

const root = path.dirname(fileURLToPath(import.meta.url));
const read = (p) => fs.readFileSync(path.join(root, p), 'utf8');

const dateFiles = [];
for (const base of ['src', 'public']) {
  const walk = (dir) => {
    for (const entry of fs.readdirSync(path.join(root, dir), { withFileTypes: true })) {
      const rel = path.join(dir, entry.name);
      if (entry.isDirectory()) walk(rel);
      else if (/\.(?:js|jsx|ts|tsx)$/.test(entry.name)) {
        const content = read(rel);
        const matches = [...content.matchAll(/type="date"/g)];
        for (const match of matches) {
          const tail = content.slice(match.index, match.index + 240);
          assert.match(tail, /min=(?:"2000-01-01"|\{from \|\| "2000-01-01"\})/, `${rel}: date input must have lower bound 2000`);
          assert.match(tail, /max=(?:"2050-12-31"|\{to \|\| "2050-12-31"\})/, `${rel}: date input must have upper bound 2050`);
          dateFiles.push(rel);
        }
      }
    }
  };
  walk(base);
}
assert.ok(dateFiles.length >= 9, `expected multiple date controls, found ${dateFiles.length}`);

const install = read('../scripts/ops/install_24_7.ps1');
assert.match(install, /<WorkingDirectory>\$rootXml<\/WorkingDirectory>/);
assert.doesNotMatch(install, /System32<\/WorkingDirectory>/);
assert.match(install, /function Get-TaskActionInfo/);
assert.match(install, /Remove-KnownStaleTask \$wakeTaskName/);
assert.match(install, /Assert-DvpNoForeignBackend/);

const wake = read('../scripts/ops/wake_recovery.ps1');
assert.match(wake, /2147942667/);
assert.match(wake, /ERROR_DIRECTORY \(0x8007010B\)/);
assert.match(wake, /workingDirectory/);

const backendSupervisor = read('../scripts/ops/run_backend_managed.ps1');
const manualSupervisor = read('../scripts/ops/run_managed.ps1');
for (const supervisor of [backendSupervisor, manualSupervisor]) {
  assert.match(supervisor, /backendHealthySeen/);
  assert.match(supervisor, /backendHealthFailures -ge 12/);
  assert.match(supervisor, /api\/live/);
  assert.match(supervisor, /Owned process tree|owned process tree|owned child tree/i);
}

const launch = read('../scripts/ops/launch_application.ps1');
assert.match(launch, /\$dashboardStop = Join-Path \$logDir 'dashboard\.stop\.request'/);
assert.match(launch, /Remove-Item -LiteralPath \$dashboardStop/);

const browser = read('../scripts/ops/browser_launch.ps1');
for (const flag of ['--disable-background-timer-throttling', '--disable-renderer-backgrounding', '--disable-backgrounding-occluded-windows']) {
  assert.ok(browser.includes(flag), `Chrome launch missing ${flag}`);
}

const readiness = read('../scripts/ops/test_24_7.ps1');
assert.match(readiness, /InteractiveToken/);
assert.match(readiness, /WakeToRun/);
assert.match(wake, /2147942667/);

const start = read('../start.bat');
assert.doesNotMatch(start, /ensure_admin/);
assert.doesNotMatch(start, /RunAs/);
assert.doesNotMatch(start, /fltmc >nul 2>&1/);
assert.doesNotMatch(start, /test_24_7_bounded\.ps1/);
assert.doesNotMatch(start, /test_24_7\.ps1/);
assert.match(start, /Read-Host 'Pilih menu/);
assert.doesNotMatch(start, /call :ensure_admin \/start/);
assert.doesNotMatch(start.slice(start.indexOf(':menu\n'), start.indexOf(':menu_run')), /resolve_storage\.bat/);
assert.doesNotMatch(start, /call :ensure_admin \/status/);

const backgroundFiles = [
  'src/menu/main.js', 'src/menu/HomeDashboard.jsx', 'src/downloader/components/DownloadHistory.tsx',
  'src/trimmer/pages/MultiPcOperations.jsx', 'src/trimmer/pages/UAIPOperations.jsx',
  'src/trimmer/pages/UAIPControlPlane.jsx', 'src/trimmer/pages/Intelligence.jsx',
  'src/trimmer/pages/Models.jsx', 'src/trimmer/pages/Review.jsx',
  'src/compiler/lib/useEditor.js', 'public/sources-static/sources-dashboard.js',
];
for (const file of backgroundFiles) {
  const content = read(file);
  assert.doesNotMatch(content, /setInterval\([^\n]*if\s*\(\s*!?document\.hidden\s*\)/,
    `${file}: periodic refresh must not be suppressed by document.hidden`);
}

console.log(`Rev135.74.6 HF8 source contract PASS: ${dateFiles.length} bounded date controls; stable task cwd; scheduler diagnostics; START re-arm; background polling and Chrome flags.`);
