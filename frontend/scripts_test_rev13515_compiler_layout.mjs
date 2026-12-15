import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
const root = fileURLToPath(new URL('.', import.meta.url));
const read = (p) => readFileSync(resolve(root, p), 'utf8');
const app = read('src/compiler/App.jsx');
const css = read('src/compiler/styles/compiler-workbench.css');
const main = read('src/compiler/main.jsx');
const timeline = read('src/compiler/components/Timeline.jsx');
const checks = [
  ['workbench stylesheet loaded after shared framework', main.indexOf('../shared/platform-framework.css') < main.indexOf('./styles/compiler-workbench.css')],
  ['editor uses persisted panel widths', app.includes('mediaBinWidth') && app.includes('inspectorWidth') && app.includes('persistCompilerLayout')],
  ['media bin has keyboard-accessible resize separator', app.includes('Ubah lebar Media Bin') && app.includes('onPanelSplitterKey(e,"media")')],
  ['inspector has keyboard-accessible resize separator', app.includes('Ubah lebar Inspector') && app.includes('onPanelSplitterKey(e,"inspector")')],
  ['timeline has draggable resize separator', app.includes('Ubah tinggi timeline') && app.includes('onPointerDown={onSplitterDown}')],
  ['command bar is grouped', app.includes('dvc-command-cluster') && app.includes('aria-label="Perintah editing"')],
  ['editor has explicit viewport-bounded grid rows', css.includes('grid-template-rows: auto minmax(0, 1fr) 9px')],
  ['media/preview/inspector use explicit grid areas', css.includes('"bin split-bin preview split-inspector inspector"')],
  ['timeline scroll supports both axes', css.includes('.dvc-workspace .tl-scroll') && css.includes('overflow: auto !important') && css.includes('scrollbar-gutter: stable both-edges')],
  ['tablet and mobile layouts are defined', css.includes('@media (max-width: 1100px)') && css.includes('@media (max-width: 650px)')],
  ['timeline clip drag has edge auto-scroll', timeline.includes('Edge auto-scroll keeps long edits operable') && timeline.includes('scrollDelta')],
  ['panel widths are bounded', app.includes('clamp(initial + dx, 210, 440)') && app.includes('clamp(initial - dx, 220, 440)')],
];
let failed = 0;
for (const [name, ok] of checks) { console.log(`${ok ? 'PASS' : 'FAIL'} ${name}`); if (!ok) failed++; }
console.log(`${checks.length - failed}/${checks.length} Rev135.15 compiler layout contracts passed`);
if (failed) process.exit(1);
