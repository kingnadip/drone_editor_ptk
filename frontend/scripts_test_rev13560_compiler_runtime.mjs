import fs from 'node:fs';
import path from 'node:path';
import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';

const root = path.dirname(fileURLToPath(import.meta.url));
const read = (p) => fs.readFileSync(path.join(root, p), 'utf8');
const app = read('src/compiler/App.jsx');
const mediaBin = read('src/compiler/components/MediaBin.jsx');
const preview = read('src/compiler/components/Preview.jsx');
const dashboard = read('src/menu/HomeDashboard.jsx');
const sourcesDashboard = read('public/sources-static/sources-dashboard.js');
const workbenchCss = read('src/compiler/styles/compiler-workbench.css');
const dailyMonitoring = read('src/shared/DailyMonitoring.jsx');
const manifest = JSON.parse(read('../bootstrap/uaip_provision_manifest.json'));

assert.match(app, /import\s+React\s*,\s*\{\s*useCallback/);
assert.match(app, /<React\.Fragment\s+key=\{step\}>/);
assert.match(app, /\[2,\s*"Import media",\s*\(\)\s*=>\s*importRef\.current\?\.\(\)\]/);
assert.match(app, /<button[^>]*onClick=\{action\}/);
assert.ok(mediaBin.includes('importRef.current = () => inputRef.current?.click()'));
assert.ok(preview.indexOf('const isText = hit.tr.kind === "text"')
  < preview.indexOf('dragRef.current = { id: hit.c.id, start: pt, isText'),
  'Preview drag handler must initialize isText before storing it');
assert.match(app, /<ProjectGovernancePanel[\s\S]*?open=\{showGovernance\}/);
assert.match(dashboard, /setInterval\(\(\) => refreshVisible\(false\), 30000\)/);
assert.match(dashboard, /refreshInFlight/);
assert.match(sourcesDashboard, /setInterval\(\(\)=>restoreSourceViews\(false\),60000\)/);
assert.match(sourcesDashboard, /setInterval\(\(\)=>restoreSourceViews\(false\),60000\)/);
assert.match(dailyMonitoring, /periodSummary\.batch_rows/);
assert.match(workbenchCss, /@media \(min-width: 761px\) and \(max-width: 1100px\)/);
assert.match(workbenchCss, /grid-template-areas: \"preview preview\" \"bin inspector\" !important/);
assert.match(workbenchCss, /grid-template-areas: \"preview\" \"bin\" \"inspector\" !important/);
assert.match(workbenchCss, /grid-template-rows: auto auto 0 auto !important/);
for (const event of ['visibilitychange', 'focus', 'pageshow', 'online']) {
  assert.ok(dashboard.includes(event), `Dashboard recovery must listen for ${event}`);
}
const items = Object.fromEntries(manifest.items.map((item) => [item.item_id, item]));
assert.equal(items.paddle_ocr_runtime.min_ram_gb, 4.5);
assert.equal(items.ollama_moondream_vision.min_ram_gb, 5.5);
assert.equal(items.paddle_ocr_runtime.asset_stage, true);
assert.equal(items.ollama_moondream_vision.asset_stage, true);

console.log('Rev135.57 Patch15 compiler runtime, responsive grid, dashboard refresh and staged AI provisioning headroom: PASS');
