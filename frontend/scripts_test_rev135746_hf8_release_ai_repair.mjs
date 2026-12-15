import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const read = (name) => fs.readFileSync(path.join(root, name), 'utf8');
const version = read('VERSION.txt');
const build = version.match(/^Build identity: (.+)$/m)?.[1];
const recovery = version.match(/^Recovery revision: (.+)$/m)?.[1];
const manifest = read('RELEASE_MANIFEST.md');
const start = read('start.bat');
const launcher = read('scripts/ops/launch_application.ps1');
const manager = read('scripts/ops/ai_setup_menu.ps1');
const repair = read('scripts/ops/frontend_repair_launcher.ps1');

assert.ok(build && recovery, 'release identity fields must be present');
assert.ok(manifest.includes(build) && manifest.includes(`| Recovery revision | ${recovery} |`));
assert.ok(start.includes(`BUILD: ${build}`));
assert.ok(launcher.includes(`$build = '${build}'`));
assert.match(manager, /\$resolvedHome\s*=\s*\[string\]\$env:DVP_HOME/);
assert.doesNotMatch(manager, /\$home\s*=/i, 'PowerShell automatic $HOME must never be assigned');
assert.match(manager, /\$process\.WaitForExit\(\)/);
assert.match(manager, /\$process\.Refresh\(\)/);
assert.match(manager, /\$process\.ExitCode/);
assert.match(manager, /DVP_AI_CONTROL_PYTHON_OK/);
assert.match(repair, /DEPRECATED/);
assert.match(repair, /tidak membuat proses npm\/Vite kedua/);
console.log('[HF8] PASS — release manifest, synchronized build identity, shared AI workspace resolution, verified probe exit code, and single-owner frontend build.');
