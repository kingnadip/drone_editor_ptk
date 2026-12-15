import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
const readText=(path)=>readFileSync(path,'utf8').replace(/^\uFEFF/,'').replace(/\r\n?/g,'\n');
const css=readText('src/shared/platform-framework.css');
const mirror=readText('public/sources-static/platform-framework.css');
const pkg=JSON.parse(readText('package.json'));
const backendConfig=readText('../backend/app/core/config.py');
const backendVersion=backendConfig.match(/APP_VERSION\s*=\s*['"]([^'"]+)['"]/ )?.[1];
const build=readText('scripts_build_frontend.mjs');
const marker=css.lastIndexOf('REV131.0 — WHITE / MINT / DEEP TEAL LAYOUT CONTRACT');
assert.ok(marker>=0,'Rev131 palette layer exists');
const finalCss=css.slice(marker);
function luminance(hex){const v=hex.slice(1).match(/../g).map(x=>parseInt(x,16)/255).map(c=>c<=.04045?c/12.92:((c+.055)/1.055)**2.4);return .2126*v[0]+.7152*v[1]+.0722*v[2];}
function ratio(a,b){const [x,y]=[luminance(a),luminance(b)].sort((m,n)=>n-m);return (x+.05)/(y+.05);}
function blockFor(selector){const start=finalCss.indexOf(selector);assert.ok(start>=0,`missing ${selector}`);const open=finalCss.indexOf('{',start);const close=finalCss.indexOf('}',open);return finalCss.slice(open+1,close);}
function token(block,name){const m=block.match(new RegExp(`${name}:\\s*(#[0-9a-fA-F]{6})`));assert.ok(m,`missing token ${name}`);return m[1];}
const light=blockFor(':root {');
const dark=blockFor('html[data-theme="dark"], :root[data-theme="dark"]');
const lightPairs=[
  ['storm text on white',token(light,'--dvp-ui-ink'), '#FFFFFF',4.5],
  ['muted text on mint',token(light,'--dvp-ui-muted'),'#F0FDFA',4.5],
  ['subtle text on mint-alt',token(light,'--dvp-ui-subtle'),'#E6F8F9',4.5],
  ['white label on accessible teal CTA','#FFFFFF','#08766E',4.5],
  ['gold text on gold-tint',token(light,'--dvp-ui-gold'),'#FCF5E5',4.5],
  ['sage text on sage-tint',token(light,'--dvp-ui-sage'),'#EDF4EE',4.5],
  ['storm text on bright cyan',token(light,'--dvp-ui-ink'),'#06B6D4',4.5],
];
const darkPairs=[
  ['dark theme main text',token(dark,'--dvp-ui-ink'),token(dark,'--dvp-ui-surface-hi'),4.5],
  ['dark theme muted text',token(dark,'--dvp-ui-muted'),token(dark,'--dvp-ui-surface-hi'),4.5],
];
for(const [name,fg,bg,min] of [...lightPairs,...darkPairs]){const r=ratio(fg,bg);assert.ok(r>=min,`${name}: ${r.toFixed(2)}:1 < ${min}:1`);console.log(`[PASS] ${name}: ${r.toFixed(2)}:1`);}
assert.equal(css,mirror);
for(const exact of ['--dvp-ui-canvas: #FFFFFF;','--dvp-ui-surface: #F0FDFA;','--dvp-ui-surface-low: #E6F8F9;','--dvp-ui-primary: #0D9488;','--dvp-ui-cyan: #06B6D4;','--dvp-ui-ink: #0F282F;','--dvp-ui-gold: #8D6A20;','--dvp-ui-sage: #476653;'])assert.ok(light.includes(exact),exact);
for(const s of ['.admin-nav-item.active','.home-metric','.analysis-stat','.dvp-trimmer-route > .page','.src-shell .src-tabs','prefers-reduced-motion: reduce'])assert.ok(css.includes(s),s);
assert.ok(finalCss.includes('Exactly one page gutter'));
assert.ok(build.includes('scripts_test_rev1272_color_contrast.mjs'));
assert.ok(backendVersion && pkg.version===backendVersion,'frontend/backend app versions are synchronized');
console.log('[CONTRAST-TEST] PASS — palette, WCAG AA text contrast, CTA, gold, sage, and shared module safeguards.');
