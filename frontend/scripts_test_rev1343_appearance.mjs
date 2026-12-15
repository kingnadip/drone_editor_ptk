import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
const css=readFileSync(new URL('./src/shared/platform-framework.css',import.meta.url),'utf8');
const mirror=readFileSync(new URL('./public/sources-static/platform-framework.css',import.meta.url),'utf8');
assert.equal(css,mirror);
const memory=new Map();globalThis.localStorage={getItem:k=>memory.get(k)||null,setItem:(k,v)=>memory.set(k,v)};
globalThis.document={documentElement:{dataset:{}}};globalThis.window={dispatchEvent:()=>{}};
const theme=await import('./src/shared/theme.js');
assert.equal(theme.palettes.length,12);const brandColors=new Set();
for (const [id] of theme.palettes){
  theme.setPalette(id);assert.equal(document.documentElement.dataset.dvpPalette,id);assert.equal(theme.currentPalette(),id);
  const marker=`html[data-dvp-palette="${id}"]{--dvp-brand:`;
  assert.ok(css.includes(marker),id);brandColors.add(css.split(marker)[1].split(';')[0]);
  assert.ok(css.includes(`html[data-theme="dark"][data-dvp-palette="${id}"]`),id+' dark');
}
assert.equal(brandColors.size,12);assert.ok(css.includes('background:var(--dvp-primary-gradient) !important'));
theme.setAppearance('density','compact');theme.setAppearance('motion','off');assert.equal(theme.currentAppearance('density'),'compact');assert.equal(theme.currentAppearance('motion'),'off');assert.equal(document.documentElement.dataset.dvpMotionPreference,'off');
theme.setAppearance('motion','invalid');assert.equal(theme.currentAppearance('motion'),'off');
const source=readFileSync(new URL('./public/sources-static/sources-dashboard.js',import.meta.url),'utf8');const shell=readFileSync(new URL('./src/shared/PlatformShell.jsx',import.meta.url),'utf8');
for(const key of ['coral','forest','plum'])assert.ok(source.includes(`"${key}"`));
assert.ok(shell.includes('setAppearance(key,e.target.value)'));assert.ok(source.includes('dvpMotionPreference'));
const motion=readFileSync(new URL('./public/assets/motion/platform-motion.js',import.meta.url),'utf8');assert.ok(motion.includes('dataset.dvpMotionPreference === "off"'));assert.ok(motion.includes('"dvp-appearance"'));
console.log('PASS active palette definitions (12), distinct brand colors, persistence, shared mirror, motion preference and both control implementations (source-level)');
