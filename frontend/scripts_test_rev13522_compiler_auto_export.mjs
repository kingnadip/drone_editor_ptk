import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), 'src');
const read = p => fs.readFileSync(path.join(root, p), 'utf8');
const app = read('compiler/App.jsx');
const brief = read('shared/BriefingStudio.jsx');
const exportDialog = read('compiler/components/ExportDialog.jsx');
const css = read('compiler/styles/compiler-workbench.css');
const render = fs.readFileSync(path.resolve(root, '../../backend/app/compiler/render.py'), 'utf8');
const checks = [
  ['Save triggers automatic export when enabled', /queueAutomaticExport\(saved \|\| ed\.getProject\(\)\)/.test(app)],
  ['Auto export is user-controllable and persisted', /dvc-auto-export-on-save/.test(app)],
  ['Template apply queues export', /queueAutomaticExport\(saved\|\|next\)/.test(app)],
  ['Save-to-file queues export', /queueAutomaticExport\(saved \|\| p\)/.test(app)],
  ['Empty timelines are not exported', /timeline masih kosong/.test(app)],
  ['Briefing opens editor even if export enqueue fails', /if\(data\.render_error\)localStorage\.setItem/.test(brief) && /window\.location\.hash='#\/p\/'\+data\.id/.test(brief)],
  ['Export dialog exposes wait reason', /job\.wait_reason/.test(exportDialog)],
  ['Dark editor skin is scoped and portal-safe', /dvc-compiler-editor-open/.test(css) && /--bg:#0b1118/.test(css)],
  ['Render dispatch has three guarded workers', /ThreadPoolExecutor\(max_workers=3/.test(render) && /with slot\(priority=job\.get/.test(render)],
  ['Render wait diagnostics expose resource capacity', /resource_slot_capacity/.test(render) && /resource_limit/.test(render)],
  ['Existing operation helpers are wired to editor', /doRollingEdit/.test(app) && /doRippleAll/.test(app) && /doLinkAudio/.test(app) && /doCopyAttributes/.test(app) && /doPasteAttributes/.test(app)],
];
for (const [name, ok] of checks) console.log(`${ok ? 'PASS' : 'FAIL'} ${name}`);
if (checks.some(([, ok]) => !ok)) process.exit(1);
console.log(`[REV135.22] ${checks.length}/${checks.length} source contracts passed`);
