import assert from 'node:assert/strict';
import { readFileSync, statSync, readdirSync } from 'node:fs';
import { resolve } from 'node:path';
import { createHash } from 'node:crypto';
import postcss from 'postcss';
const read=(p)=>readFileSync(resolve(process.cwd(),p),'utf8');
const pkg=JSON.parse(read('package.json'));
const css=read('src/shared/platform-framework.css');
const mirror=read('public/sources-static/platform-framework.css');
const tests=[];
function test(name,fn){fn();tests.push(name);}
test('Canonical source CSS and standalone Sources mirror are byte-identical',()=>assert.equal(css,mirror));
test('Shared framework is substantive, local-first and contains no remote imports/assets',()=>{
  assert.ok(statSync(resolve(process.cwd(),'src/shared/platform-framework.css')).size>110000);
  assert.doesNotMatch(css,/@import\s+url\s*\(|url\(\s*["']?https?:|(?:https?:)?\/\//i);
});
test('Claymorphism uses coherent raised and inset shadows in light/dark themes',()=>{
  for(const t of ['--dvp-ui-canvas:','--dvp-ui-surface:','--dvp-ui-ink:','--dvp-ui-shadow-raised:','--dvp-ui-shadow-panel:','--dvp-ui-shadow-inset:','--dvp-ui-shadow-pressed:']) assert.ok(css.includes(t),t);
  assert.match(css,/html\[data-theme="dark"\]/);
  assert.match(css,/inset -6px -7px[^;]*inset 6px 6px/);
  assert.match(css,/inset 3px 3px 9px/);
});
test('All module roots and their real component families are explicitly themed',()=>{
  for(const selector of ['.home-dashboard','.home-hero','.home-metric','.home-module-card','.analysis-page','.analysis-intro','.analysis-stat','.analysis-queue-row','.dvp-trimmer-route > .page','.export-empty','.home-new','.pcard','.ed','.src-shell .src-tabs','.min-h-full > main']) assert.ok(css.includes(selector),selector);
});
test('Navigation shell uses persistent clay surfaces and stable active glyph geometry',()=>{
  assert.ok(css.includes('.dvp-platform-shell > .sidebar.admin-sidebar'));
  assert.ok(css.includes('.admin-nav-item.active'));
  assert.ok(css.includes('.admin-nav-item[aria-current="page"]'));
  assert.match(css,/\.admin-nav-icon \.dvp-navigation-glyph[\s\S]*?transform: none !important/);
  assert.match(css,/\.admin-nav-item\.active \.admin-nav-icon::after[\s\S]*?animation:/);
});
test('All React entrypoints import precisely one last canonical global stylesheet',()=>{
  for(const f of ['src/menu/main.jsx','src/analysis/main.jsx','src/downloader/main.tsx','src/trimmer/main.jsx','src/compiler/main.jsx']){
    const s=read(f);assert.equal((s.match(/\.\.\/shared\/platform-framework\.css/g)||[]).length,1,f);
    assert.ok(s.lastIndexOf('../shared/platform-framework.css')>s.lastIndexOf('style.css') && s.lastIndexOf('../shared/platform-framework.css')>s.lastIndexOf('app.css') && s.lastIndexOf('../shared/platform-framework.css')>s.lastIndexOf('compiler.css'),`${f}: framework last`);
    for(const stale of ['platform-motion.css','claymorphism.css','enterprise-clay-contract.css','claymorphism-unified.css','platform-experience.css']) assert.ok(!s.includes(stale),`${f}: stale import ${stale}`);
  }
});
test('Lazy Trimmer route styles are preloaded before the canonical framework',()=>{
  const entry=read('src/trimmer/main.jsx');
  const app=read('src/trimmer/pages/Intelligence.jsx');
  assert.ok(entry.indexOf('./pages/intelligence.css')>entry.indexOf('App from "./App.jsx"'), 'route CSS follows the App dependency graph');
  assert.ok(entry.lastIndexOf('../shared/platform-framework.css')>entry.indexOf('./pages/intelligence.css'), 'canonical framework loads after route CSS');
  assert.doesNotMatch(app,/import\s+[\"'][^\"']+\.css[\"']/,'lazy component must not load a late CSS chunk');
});
test('PlatformShell does not duplicate global visual imports',()=>{
  const shell=read('src/shared/PlatformShell.jsx');
  for(const name of ['platform-shell.css','platform-experience.css','platform-framework.css','claymorphism.css']) assert.ok(!shell.includes(name),name);
});
test('Sources static page loads its framework after module CSS and no old global stack',()=>{
  const html=read('sources/index.html');
  assert.ok(html.indexOf('platform-framework.css')>html.indexOf('sources-dashboard.css'));
  assert.ok(html.includes(`/sources-static/platform-framework.css?v=${pkg.version}`));
  for(const name of ['claymorphism.css','enterprise-clay-contract.css','platform-motion.css','claymorphism-unified.css','platform-experience.css']) assert.ok(!html.includes(`/sources-static/${name}`),name);
});
test('Shared framework has responsive and reduced-motion contracts',()=>{
  assert.match(css,/@media\s*\(max-width:\s*1180px\)/);
  assert.match(css,/@media\s*\(max-width:\s*640px\)/);
  assert.match(css,/@media\s*\(prefers-reduced-motion:\s*reduce\)/);
  assert.ok(css.includes('dvp-module-enter'));
});
test('All six entrypoints load local font and animation runtime',()=>{
  for(const f of ['index.html','sources/index.html','analysis/index.html','downloader/index.html','trimmer/index.html','compiler/index.html']){
    const html=read(f);assert.ok(html.includes('/assets/motion/platform-motion.js?v='+pkg.version),f);
    assert.ok(html.includes('/assets/fonts/local-fonts.css'),f);
  }
});
test('Local background, font, icon sprite and animation runtime exist',()=>{
  for(const f of ['public/assets/backgrounds/workspace-atmosphere.svg','public/assets/fonts/Inter-Regular.woff2','public/assets/icons/platform-navigation.svg','public/assets/motion/platform-motion.js']) assert.ok(statSync(resolve(process.cwd(),f)).size>0,f);
});
test('Asset manifest checksum and size match the integrated framework',()=>{
  const m=JSON.parse(read('public/assets/asset-manifest.json'));
  const row=m.assets.find(x=>x.asset_name==='DVP Unified Enterprise Clay Framework');assert.ok(row);
  assert.equal(row.sha256,createHash('sha256').update(css).digest('hex'));
  assert.equal(row.size_bytes,Buffer.byteLength(css));
});
test('Rev130 inherited component scale remains available beneath the Rev131 palette/layout authority',()=>{
  assert.ok(css.includes('REV130 — visual system reset'));
  assert.match(css,/font-size:14px !important; line-height:1\.68 !important/);
  assert.match(css,/\.home-hero-copy h2[\s\S]*?font-size:clamp\(36px,4vw,58px\)/);
  assert.match(css,/\.home-metric \{ min-height:150px !important/);
  assert.match(css,/\.export-stat-copy strong \{[^}]*font-size:34px !important/);
  assert.match(css,/\.export-empty \{[^}]*min-height:330px !important/);
  assert.match(css,/\.export-empty-copy h3 \{[^}]*font-size:25px !important/);
  assert.match(css,/\.src-shell \.src-tabs button \{ min-height:46px !important/);
  assert.match(css,/\.pcard \{ min-height:150px !important/);
  assert.match(css,/\.analysis-stat \{ min-height:132px !important/);
  assert.match(css,/\.export-stats \{ display:grid !important; grid-template-columns:repeat\(4,minmax\(0,1fr\)\)/);
  assert.match(css,/@media \(max-width:640px\)[\s\S]*?\.export-stats \{ grid-template-columns:repeat\(2,minmax\(0,1fr\)\)/);
});
test('Research manifest distinguishes free-source review from actual local integration',()=>{
  const m=JSON.parse(read('public/assets/asset-manifest.json'));
  assert.equal(m.revision,'Rev132.1');assert.equal(m.app_version,pkg.version);
  const flowbite=m.research_sources.find(x=>x.name==='Flowbite Illustrations');
  const vivify=m.research_sources.find(x=>x.name==='Vivify CSS Animations');
  assert.equal(flowbite.download_status,'not-downloaded-in-Rev130-network-DNS-blocked');
  assert.equal(vivify.license,'MIT');
  assert.ok(m.assets.some(x=>x.name==='Inter-Regular' && x.status==='validated-local'));
});
test('Release version is synchronized with lockfile and backend',()=>{
  const lock=JSON.parse(read('package-lock.json'));
  assert.equal(pkg.version,lock.version);assert.equal(pkg.version,lock.packages[''].version);
  assert.ok(read('../backend/app/core/config.py').includes(`APP_VERSION = "${pkg.version}"`));
});
test('Every authored and static CSS file parses without a syntax error',()=>{
  const roots=['src','public/sources-static'];const files=[];
  const walk=(dir)=>{for(const entry of readdirSync(dir,{withFileTypes:true})){if(entry.name==='node_modules'||entry.name==='dist')continue;const path=`${dir}/${entry.name}`;if(entry.isDirectory())walk(path);else if(path.endsWith('.css'))files.push(path);}};
  for(const root of roots)walk(root);
  assert.ok(files.length>=25,`expected full stylesheet coverage, found ${files.length}`);
  for(const file of files)postcss.parse(read(file),{from:file});
});
test('Rev131 palette is exactly white/mint/deep teal with gold and sage accents',()=>{
  const block=css.slice(css.lastIndexOf('REV131.0 — WHITE / MINT / DEEP TEAL LAYOUT CONTRACT'));
  for(const token of ['--dvp-ui-canvas: #FFFFFF;','--dvp-ui-surface: #F0FDFA;','--dvp-ui-surface-low: #E6F8F9;','--dvp-ui-primary: #0D9488;','--dvp-ui-cyan: #06B6D4;','--dvp-ui-ink: #0F282F;','--dvp-ui-gold: #8D6A20;','--dvp-ui-sage: #476653;'])assert.ok(block.includes(token),token);
});
test('Rev131 layout contract removes nested module page gutters and keeps editor surface special',()=>{
  for(const selector of ['.dvp-platform-page-frame > .home { height: auto !important;','.dvp-platform-page-frame > .analysis-page','.dvp-platform-page-frame > .src-shell','.dvp-platform-page-frame > .min-h-full > main','.dvp-platform-page-frame .dvp-trimmer-route > .page','.dvp-platform-page-frame > .ed'])assert.ok(css.includes(selector),selector);
  assert.ok(css.includes('Exactly one page gutter'));
});
test('Rev132 restores local Inter typography and content scale without shrinking major panels',()=>{
  const block=css.slice(css.lastIndexOf('REV132.1B — CONTENT DENSITY'));
  assert.ok(block.includes('font-family: \"Inter\"'));
  assert.ok(block.includes('font-size: 14px !important; line-height: 1.62 !important'));
  assert.ok(css.includes('font-size:14px !important; line-height:1.55 !important;'));
  assert.ok(block.includes('grid-template-columns:minmax(0,1.45fr) minmax(330px,.95fr)'));
  assert.ok(css.includes('.downloader-workspace'));
  assert.ok(css.includes('.downloader-history'));
  assert.ok(css.includes('grid-template-columns:minmax(0,1.52fr) minmax(350px,.88fr)'));
  assert.ok(block.includes('min-height:480px'));
  assert.ok(css.includes('downloader-main'));
  assert.ok(css.includes('.downloader-history'));
});
test('Dashboard light palette assigns dark readable text to every major content family',()=>{
  const block=css.slice(css.lastIndexOf('REV132.1B — CONTENT DENSITY'));
  for(const selector of ['.home-hero-copy h2','.home-hero-status-number','.home-metric-value','.home-service-copy b','.home-module-card :is(h3,b)','.home-section-heading h2','.home-workflow-copy b'])assert.ok(block.includes(selector),selector);
  assert.ok(block.includes('color:#0F282F !important'));
  assert.ok(block.includes('html[data-theme=\"dark\"]'));
});
test('WhatsApp parser layout uses a full-width input workspace and right settings rail',()=>{
  const report=read('src/downloader/components/ReportInput.tsx');
  assert.ok(report.includes('wa-parser-input-column') && report.includes('wa-parser-settings-column'));
  assert.ok(report.includes('id=\"wa-report-input\"'));
  assert.ok(report.includes('htmlFor=\"wa-report-input\"'));
  assert.ok(report.includes('onClick={onParse}') && report.includes('onClick={handlePaste}') && report.includes('onClick={onReset}'));
  assert.ok(report.includes('wa-parser-discovery-note') && report.includes('100 posisi per siklus') && report.includes('minimal setiap 10 menit'));
  const parserFramework=css.slice(css.lastIndexOf('REV132.1D — balanced WhatsApp intake card'));
  assert.match(parserFramework,/\.wa-parser-textarea \{[\s\S]*?min-height:520px !important/);
  assert.match(parserFramework,/grid-template-columns:minmax\(0,1\.52fr\) minmax\(370px,\.88fr\)/);
  assert.ok(parserFramework.includes('.wa-parser-discovery-note'));
});
console.log(`[FRAMEWORK-TEST] ${tests.length} checks passed; 0 failed.`);for(const x of tests)console.log(`  PASS ${x}`);
