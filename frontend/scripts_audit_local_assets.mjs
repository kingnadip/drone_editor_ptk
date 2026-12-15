import { existsSync, readFileSync, readdirSync, statSync } from 'node:fs';
import { dirname, extname, join, relative, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
const frontendRoot=dirname(fileURLToPath(import.meta.url));
const pkg=JSON.parse(readFileSync(resolve(frontendRoot,'package.json'),'utf8'));
const version=pkg.version;
const distArg=process.argv.find(x=>x.startsWith('--dist='));
const distRoot=distArg?resolve(distArg.slice(7)):resolve(frontendRoot,'dist');
const sourceMode=process.argv.includes("--source")||!existsSync(distRoot);
const scanRoot=sourceMode?frontendRoot:distRoot;
const publicRoot=sourceMode?resolve(frontendRoot,'public'):distRoot;
const errors=[];
const metrics={html:0,css:0,js:0,resources:0,entries:0};
function walk(dir){if(!existsSync(dir))return[];return readdirSync(dir).filter(n=>!new Set(["node_modules","dist",".dist-staging",".dist-previous",".git",".vite","__pycache__"]).has(n)).flatMap(n=>{const p=join(dir,n);return statSync(p).isDirectory()?walk(p):[p];});}
function clean(v){return v.trim().replace(/^['"]|['"]$/g,'').replace(/[?#].*$/,'');}
function remote(v){return /^(?:https?:)?\/\//i.test(v);}
function resource(v,owner,kind){const value=clean(v);if(!value||/^(data:|blob:|#)/i.test(value))return;if(kind==='CSS import'&&!value.startsWith('.')&&!value.startsWith('/'))return;metrics.resources++;if(remote(value)){errors.push(`${relative(scanRoot,owner)}: remote ${kind}: ${value}`);return;}let target;if(value.startsWith('/'))target=sourceMode&&value.startsWith('/src/')?resolve(frontendRoot,'.'+decodeURIComponent(value)):resolve(publicRoot,'.'+decodeURIComponent(value));else target=resolve(dirname(owner),decodeURIComponent(value));if(!existsSync(target))errors.push(`${relative(scanRoot,owner)}: missing local ${kind}: ${value}`);}
const files=walk(scanRoot).filter(f=>!sourceMode || !/^scripts(?:_|\/|\\)/.test(relative(scanRoot,f)));
for(const file of files){const ext=extname(file).toLowerCase();if(ext==='.html'){metrics.html++;const s=readFileSync(file,'utf8');for(const m of s.matchAll(/<(script|link|img|source|video|audio)\b[^>]*>/gi)){const tag=m[0],name=m[1].toLowerCase();if(name==='link'){const rel=(tag.match(/\brel=["']([^"']+)["']/i)?.[1]||'').toLowerCase();if(!/(stylesheet|icon|preload|modulepreload|manifest)/.test(rel))continue;const h=tag.match(/\bhref=["']([^"']+)["']/i)?.[1];if(h)resource(h,file,`link[${rel}]`);}else{const src=tag.match(/\bsrc=["']([^"']+)["']/i)?.[1];if(src)resource(src,file,name);const poster=tag.match(/\bposter=["']([^"']+)["']/i)?.[1];if(poster)resource(poster,file,`${name} poster`);}}}
 if(ext==='.css'){metrics.css++;const s=readFileSync(file,'utf8');for(const m of s.matchAll(/@import\s+(?:url\()?\s*["']?([^"')\s;]+)["']?\s*\)?/gi))resource(m[1],file,'CSS import');for(const m of s.matchAll(/url\(\s*["']?([^"')]+)["']?\s*\)/gi))resource(m[1],file,'CSS url()');}
 if(['.js','.jsx','.ts','.tsx','.mjs'].includes(ext)){metrics.js++;const s=readFileSync(file,'utf8');for(const m of s.matchAll(/\bimport\s*(?:\(\s*)?["']((?:https?:)?\/\/[^"']+)["']/gi))errors.push(`${relative(scanRoot,file)}: remote JS import ${m[1]}`);for(const m of s.matchAll(/\b(?:src|poster|fontUrl|iconUrl|imageUrl|illustrationUrl|lottieUrl|animationUrl)\s*[:=]\s*["'`]((?:https?:)?\/\/[^"'`]+)["'`]/gi))errors.push(`${relative(scanRoot,file)}: remote visual dependency ${m[1]}`);for(const m of s.matchAll(/\bimport\s+["']([^"']+\.css)["']/gi))resource(m[1],file,'JS CSS import');}}
if(sourceMode){
 const entries=['src/menu/main.jsx','src/analysis/main.jsx','src/downloader/main.tsx','src/trimmer/main.jsx','src/compiler/main.jsx'];
 for(const rel of entries){const p=resolve(frontendRoot,rel);const s=existsSync(p)?readFileSync(p,'utf8'):'';if((s.match(/\.\.\/shared\/platform-framework\.css/g)||[]).length!==1)errors.push(`${rel}: exactly one canonical platform-framework.css import is required`);for(const old of ['platform-motion.css','claymorphism.css','enterprise-clay-contract.css','claymorphism-unified.css','platform-experience.css'])if(s.includes(old))errors.push(`${rel}: stale stylesheet import ${old}`);metrics.entries++;}
 const cssPath=resolve(frontendRoot,'src/shared/platform-framework.css'),mirrorPath=resolve(frontendRoot,'public/sources-static/platform-framework.css');
 if(!existsSync(cssPath)||!existsSync(mirrorPath)||readFileSync(cssPath,'utf8')!==readFileSync(mirrorPath,'utf8'))errors.push('React/Sources canonical framework CSS is missing or differs');else metrics.entries++;
 const sourcesHtml=readFileSync(resolve(frontendRoot,'sources/index.html'),'utf8');if(!sourcesHtml.includes(`/sources-static/platform-framework.css?v=${version}`)||!sourcesHtml.includes(`/sources-static/sources-dashboard.css?v=${version}`))errors.push('Sources HTML does not load versioned canonical stylesheet after its module stylesheet');
 for(const old of ['claymorphism.css','enterprise-clay-contract.css','platform-motion.css','claymorphism-unified.css','platform-experience.css'])if(sourcesHtml.includes(`/sources-static/${old}`))errors.push(`Sources HTML still loads old visual layer ${old}`);
 const htmlEntries=['index.html','sources/index.html','analysis/index.html','downloader/index.html','trimmer/index.html','compiler/index.html'];
 for(const rel of htmlEntries){const s=readFileSync(resolve(frontendRoot,rel),'utf8');if(!s.includes('/assets/fonts/local-fonts.css'))errors.push(`${rel}: local Inter loader missing`);if(!s.includes(`/assets/motion/platform-motion.js?v=${version}`))errors.push(`${rel}: local motion runtime version mismatch`);}
 metrics.entries++;
 const shell=readFileSync(resolve(frontendRoot,'src/shared/PlatformShell.jsx'),'utf8');if(!shell.includes('dvp-platform-page-frame')||shell.includes('platform-framework.css'))errors.push('Shared PlatformShell must provide one frame and must not duplicate framework imports');else metrics.entries++;
 const sprite=resolve(frontendRoot,'public/assets/icons/platform-navigation.svg');const bg=resolve(frontendRoot,'public/assets/backgrounds/workspace-atmosphere.svg');const font=resolve(frontendRoot,'public/assets/fonts/Inter-Regular.woff2');const motion=resolve(frontendRoot,'public/assets/motion/platform-motion.js');
 for(const p of [sprite,bg,font,motion])if(!existsSync(p)||statSync(p).size===0)errors.push(`Required local visual asset is missing or empty: ${relative(frontendRoot,p)}`);else metrics.entries++;
 const api=readFileSync(resolve(frontendRoot,'src/menu/HomeDashboard.jsx'),'utf8');for(const ep of ['/api/health','/api/downloader/health','/api/analysis/health','/api/intelligence/health','/api/sources/youtube/health','/api/integration/downloads'])if(!api.includes(ep))errors.push(`Existing business API integration missing: ${ep}`);
 const framework=readFileSync(cssPath,'utf8');for(const selector of ['.home-hero','.home-metric','.analysis-stat','.analysis-queue-row','.dvp-trimmer-route > .page','.pcard','.src-shell .src-tabs','.min-h-full > main'])if(!framework.includes(selector))errors.push(`Canonical framework missing real module selector ${selector}`);else metrics.entries++;
 const manifest=JSON.parse(readFileSync(resolve(frontendRoot,'public/assets/asset-manifest.json'),'utf8'));if(manifest.app_version!==version||manifest.revision!=='Rev132.1')errors.push('Local asset manifest release metadata is inconsistent');
}else{
 const builtCss=files.filter(f=>extname(f).toLowerCase()==='.css').map(f=>readFileSync(f,'utf8')).join('\n');const builtJs=files.filter(f=>['.js','.mjs'].includes(extname(f).toLowerCase())).map(f=>readFileSync(f,'utf8')).join('\n');
 for(const selector of ['.home-hero','.analysis-stat','.dvp-trimmer-route','.pcard','.src-shell .src-tabs','.dvp-platform-topbar'])if(!builtCss.includes(selector))errors.push(`Built CSS missing ${selector}`);else metrics.entries++;
 if(!builtJs.includes('dvp-platform-module-'))errors.push('Built JS missing platform module scopes');
 const staticCss=resolve(distRoot,'sources-static/platform-framework.css');if(!existsSync(staticCss)||!readFileSync(staticCss,'utf8').includes('.home-hero'))errors.push('Built Sources canonical framework is missing');
 for(const p of ['assets/fonts/Inter-Regular.woff2','assets/fonts/Inter-Medium.woff2','assets/fonts/Inter-SemiBold.woff2','assets/fonts/Inter-Bold.woff2','assets/icons/platform-navigation.svg','assets/motion/platform-motion.js','assets/backgrounds/workspace-atmosphere.svg'])if(!existsSync(resolve(distRoot,p)))errors.push(`Built dist missing ${p}`);
}
console.log(`[ASSET-AUDIT] Mode: ${sourceMode?'source tree':'built dist'}; version ${version}`);
console.log(`[ASSET-AUDIT] HTML=${metrics.html} CSS=${metrics.css} JS/TS=${metrics.js} resource references=${metrics.resources}; shared component/entry checks=${metrics.entries}`);
if(errors.length){console.error(`[ASSET-AUDIT] FAILED (${errors.length})`);for(const e of errors)console.error(' - '+e);process.exit(1);}
console.log('[ASSET-AUDIT] PASS — checked local resource resolution, one visual framework, shared static Sources mirror and all rendered module component families.');
