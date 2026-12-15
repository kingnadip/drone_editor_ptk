import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const startPath = path.join(root, 'start.bat');
const bytes = fs.readFileSync(startPath);
assert.equal(bytes.subarray(0, 3).toString('hex'), '406563', 'start.bat must start with @ec; UTF-8 BOM is forbidden');
const start = bytes.toString('utf8');
assert.match(start.split(/\r?\n/, 1)[0], /^@echo off$/i, 'first command must be @echo off');
assert.doesNotMatch(start, /goto\s*(?:\r?\n|$)/i, 'bare goto without a destination is invalid');
const labels = [...start.matchAll(/^\s*:([A-Za-z0-9_]+)\s*$/gm)].map((m) => m[1].toLowerCase());
assert.equal(new Set(labels).size, labels.length, 'batch labels must be unique');
const labelSet = new Set(labels);
for (const match of start.matchAll(/\bgoto\s+:?([A-Za-z0-9_]+)/gi)) {
  assert.ok(labelSet.has(match[1].toLowerCase()), `goto target does not exist: ${match[1]}`);
}
assert.match(start, /if not exist "%~dp0scripts\\ops\\launch_application\.ps1" goto :bad_scripts/i);
assert.match(start, /if not exist "%~dp0scripts\\ops\\install_24_7\.ps1" goto :bad_scripts/i);
assert.match(start, /START lokal tidak menunggu CIM, Task Scheduler/i);
assert.doesNotMatch(start, /test_24_7\.ps1/i, 'local START must not block on the optional scheduler probe');
assert.match(start, /if "%START_RC%"=="42" goto :handover_blocked/i);
assert.equal((start.match(/^:bad_scripts\s*$/gim) || []).length, 1, 'bad_scripts handler must be unique');
assert.equal((start.match(/^:handover_blocked\s*$/gim) || []).length, 1, 'handover handler must be unique');
assert.ok(start.search(/^:handover_blocked\s*$/im) > start.search(/^:success\s*$/im), 'handover handler must not interrupt normal startup flow');
assert.ok(start.search(/^:bad_scripts\s*$/im) > start.search(/^:maintenance\s*$/im), 'error handlers must be after normal command handlers');
for (const rel of [
  'scripts/ops/launch_application.ps1', 'scripts/ops/install_24_7.ps1',
  'scripts/ops/managed_startup_host.ps1', 'scripts/ops/run_managed.ps1',
  'scripts/ops/run_backend_managed.ps1', 'scripts/ops/dashboard_login.ps1',
  'scripts/ops/frontend_repair_launcher.ps1', 'scripts/ops/start_managed_hidden.ps1', 'scripts/ops/status_24_7.ps1',
  'scripts/ops/stop_24_7.ps1', 'scripts/ops/process_control_cli.ps1',
]) assert.ok(fs.existsSync(path.join(root, rel)), `required launcher file missing: ${rel}`);
const install = fs.readFileSync(path.join(root, 'scripts/ops/install_24_7.ps1'), 'utf8');
assert.doesNotMatch(install, /<BootTrigger>/i);
assert.match(install, /<LogonType>InteractiveToken<\/LogonType>/i);
assert.match(install, /<LogonTrigger>/i);
assert.match(install, /<LogonType>InteractiveToken<\/LogonType>/i);
assert.match(install, /Register-ScheduledTask -TaskName \$backendTaskName -Xml \$backendXml -Force/);
assert.match(install, /if \(\$StartNow -and -not \$RepairTasksOnly\)[\s\S]*?Start-ScheduledTask/);
console.log('[REV135.65-PATCH23] PASS — BOM-free BAT, unique labels, valid goto graph, no unconditional handover fall-through, required startup files, and boot + logon task enable path.');
