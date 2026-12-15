import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
const read=(p)=>readFileSync(p,'utf8');
const pkg=JSON.parse(read('package.json'));
const css=read('src/shared/platform-framework.css');
const mirror=read('public/sources-static/platform-framework.css');
const js=read('public/assets/motion/platform-motion.js');
const checks=[];const check=(n,c)=>{assert.ok(c,n);checks.push(n);};
check('React and Sources share one stylesheet containing the complete motion contract',css===mirror && css.includes('dvp-ui-dialog-in') && css.includes('dvp-ui-toast-in'));
check('Web Animations API is used by the local runtime',js.includes('element.animate('));
check('Dynamic class and aria changes replay active-state feedback',js.includes('new MutationObserver')&&js.includes('attributes: true')&&js.includes('function animateNavigationState'));
check('Reveal uses IntersectionObserver',js.includes('new IntersectionObserver'));
check('Reduced-motion preference is handled in CSS and JS',css.includes('prefers-reduced-motion:reduce')&&js.includes('prefers-reduced-motion: reduce'));
check('Press feedback is delegated and uses a real pressed class',js.includes('pointerdown')&&js.includes('dvp-motion-pressed'));
check('Actual Analysis, Compiler and Trimmer component classes are targeted', ['.analysis-queue-row','.bin-item','.tl-block','.clip','.ai-status-item','.ai-anchor-nav'].every(x=>js.includes(x)||css.includes(x)));
check('Navigation motion never scales or translates the SVG glyph',js.includes('fixed-size glyph slot')&&js.includes('selected tabs without an icon receive opacity-only feedback')&&!/animateElement\(element,[\s\S]{0,300}scale\(1\.012\)/.test(js));
check('Active icon halo and selected tab motion exist in canonical CSS',css.includes('dvp-ui-icon-halo')&&css.includes('.src-tabs button.active::after'));
check('WAAPI animations are cancelled when reduced motion activates',js.includes('activeAnimations.forEach((animation) => animation.cancel())'));
check('Runtime has no remote runtime dependencies',!/(?:https?:)?\/\//i.test(js+css));
for(const f of ['index.html','sources/index.html','analysis/index.html','downloader/index.html','trimmer/index.html','compiler/index.html']) {
  const html=read(f);
  const script=[...html.matchAll(/<script\b[^>]*>/gi)].map(m=>m[0]).find(tag=>/platform-motion\.js(?:[?"'])/i.test(tag));
  const src=script?.match(/\bsrc=["\']([^"\']+)["\']/i)?.[1]||'';
  let parsed=null;try{parsed=new URL(src,'http://localhost');}catch{}
  const actual=parsed?.searchParams.get('v')||'missing';
  check(`${f} loads local motion runtime (expected ${pkg.version}, found ${actual})`, Boolean(parsed && parsed.pathname==='/assets/motion/platform-motion.js' && actual===pkg.version));
}
check('Rev130 reveal runtime includes export cards, empty states and module lists', ['.export-stat','.export-empty','.export-mobile-card','.exports-panel','.home-workflow-list > li','.src-job-row','.src-alert-row'].every(x=>js.includes(x)) && js.includes('duration: 540') && js.includes('version: "130.1"'));
console.log(`[MOTION-TEST] ${checks.length} checks passed; 0 failed.`);for(const x of checks)console.log(`  PASS ${x}`);
