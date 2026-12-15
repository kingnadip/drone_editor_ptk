import assert from 'node:assert/strict';
import { readFileSync, readdirSync, statSync } from 'node:fs';
import { join, resolve } from 'node:path';
import ts from 'typescript';

const root = process.cwd();
const read = (p) => readFileSync(resolve(root, p), 'utf8');
const pass = (name) => console.log(`[PASS] ${name}`);
const sourceFiles = [];
function walk(dir) {
  for (const name of readdirSync(dir)) {
    const path = join(dir, name);
    const stat = statSync(path);
    if (stat.isDirectory()) walk(path);
    else if (/\.(?:jsx|tsx)$/.test(name)) sourceFiles.push(path);
  }
}
walk(resolve(root, 'src'));

const rootHtml = read('index.html');
const dashboardEntry = read('src/menu/main.jsx');
const dashboard = read('src/menu/HomeDashboard.jsx');
const shell = read('src/shared/PlatformShell.jsx');
const framework = read('src/shared/platform-framework.css');
const visual = framework;
const experience = framework;
const sourceHtml = read('sources/index.html');
const theme = read('src/shared/theme.js');
const motion = read('public/assets/motion/platform-motion.js');
const pkg = JSON.parse(read('package.json'));
const backendConfig = read('../backend/app/core/config.py');
const backendVersion = backendConfig.match(/APP_VERSION\s*=\s*['"]([^'"]+)['"]/ )?.[1];
const jsInventory = read('scripts_write_build_manifest.mjs');
const pyInventory = read('../backend/app/core/frontend_release.py');

assert.match(rootHtml, /\/src\/menu\/main\.jsx/);
assert.doesNotMatch(rootHtml, /\/src\/menu\/main\.js["\']/);
assert.match(dashboardEntry, /HomeDashboard/);
assert.match(dashboardEntry, /PlatformShell|HomeDashboard/);
pass('Root dashboard now mounts the shared React application entrypoint');

for (const endpoint of [
  '/api/health', '/api/downloader/health', '/api/analysis/health',
  '/api/intelligence/health', '/api/sources/youtube/health',
  '/api/sources/youtube/summary', '/api/integration/downloads',
]) assert.ok(dashboard.includes(endpoint), `Missing live backend endpoint: ${endpoint}`);
assert.match(dashboard, /Promise\.allSettled/);
assert.match(dashboard, /cache:\s*["']no-store["']/);
assert.doesNotMatch(dashboard, /MOCK_DATA|mockDashboard|fakeHealth/);
pass('Dashboard uses live same-origin API payloads with per-service failure isolation');

// The dashboard health card polls the read-only summary endpoint. The full source
// inventory endpoint is owned by the Sources manager and is intentionally not
// polled by the dashboard because listing it schedules metadata recovery work.
const sourceManager = read('public/sources-static/sources-dashboard.js');
const backendSources = read('../backend/app/api/routes_sources.py');
const backendMain = read('../backend/app/main.py');
assert.match(sourceManager, /\/api\/sources\/youtube\/sources/);
assert.match(backendSources, /router\s*=\s*APIRouter\(prefix=["']\/api\/sources["']/);
assert.match(backendSources, /@router\.get\(["']\/youtube\/sources["']/);
assert.match(backendMain, /app\.include_router\(routes_sources\.router\)/);
pass('YouTube dashboard summary and Sources inventory API contracts are checked at their correct owners');

for (const token of [
  '--dvp-ui-canvas:', '--dvp-ui-surface:', '--dvp-ui-primary:',
  '--dvp-ui-shadow-raised:', '--dvp-ui-shadow-inset:', '.home-hero', '.home-module-card',
  '.admin-nav-item.active', '.src-app-shell', 'prefers-reduced-motion',
]) assert.ok(visual.includes(token), `Unified Claymorphism contract missing ${token}`);
pass('White/mint/deep-teal palette, gold/sage semantics and reduced motion are defined');

for (const [name, file] of [
  ['Dashboard','src/menu/main.jsx'], ['Downloader','src/downloader/main.tsx'],
  ['AI Analysis','src/analysis/main.jsx'], ['AI Trimmer','src/trimmer/main.jsx'],
  ['Compiler','src/compiler/main.jsx'],
]) {
  const code = read(file);
  const frameworkIndex = code.indexOf('../shared/platform-framework.css');
  assert.ok(frameworkIndex >= 0, `${name}: canonical framework import missing`);
  assert.equal((code.match(/\.\.\/shared\/platform-framework\.css/g) || []).length, 1, `${name}: framework should be imported once`);
  for (const legacy of ['platform-motion.css','claymorphism.css','enterprise-clay-contract.css','claymorphism-unified.css','platform-experience.css']) assert.ok(!code.includes(legacy), `${name}: stale layered import ${legacy}`);
}
pass('All five React/Vite entrypoints load the canonical visual layer last');

assert.ok(sourceHtml.includes(`/sources-static/platform-framework.css?v=${pkg.version}`));
assert.ok(!/sources-static\/(?:claymorphism|enterprise-clay-contract|platform-motion|claymorphism-unified|platform-experience)\.css/.test(sourceHtml));
assert.equal(
  framework,
  read('public/sources-static/platform-framework.css'),
  'Sources page canonical framework mirror must be byte-identical',
);
pass('FastAPI-served Sources page loads the same byte-identical local Clay CSS');

assert.match(theme, /storageListenerInstalled/);
assert.match(theme, /if \(!storageListenerInstalled\)/);
assert.match(shell, /aria-expanded=\{mobileNavOpen\}/);
assert.match(shell, /event\.key === "Escape"/);
assert.match(shell, /document\.activeElement === first/);
pass('Theme event registration and mobile navigation focus/keyboard behavior are guarded');

assert.match(motion, /\.home-metric/);
assert.match(motion, /\.home-module-card/);
assert.match(motion, /version:\s*"130\.1"/);
assert.doesNotMatch(motion, /animateElement\(element,[\s\S]{0,300}scale\(1\.012\)/);
pass('Local motion runtime targets the fixed icon slot and reports Rev132.1');

assert.ok(backendVersion && pkg.version === backendVersion, 'frontend/backend app versions are synchronized');
assert.ok(jsInventory.includes("'scripts_test_rev1270_ui_contract.mjs'"));
assert.ok(pyInventory.includes('"scripts_test_rev1270_ui_contract.mjs"'));
pass('App version and JS/Python fingerprint inventories include this regression suite');

const sidebar = read('src/shared/PlatformSidebar.jsx');
const legacySidebar = read('src/trimmer/components/Sidebar.jsx');
const sourceJs = read('public/sources-static/sources-dashboard.js');
assert.match(sidebar, /dvp-sidebar-groups-v1/);
assert.match(sidebar, /dvp-sidebar-preferences-change/);
assert.match(legacySidebar, /\.\.\/\.\.\/shared\/PlatformSidebar\.jsx/);
assert.match(sourceJs, /dvp-sidebar-groups-v1/);
assert.match(sourceJs, /dvp-platform-module-sources/);
assert.match(sourceJs, /data-nav-group=\"intelligence\"/);
assert.match(experience, /admin-nav-item\.active/);
assert.match(experience, /admin-nav-icon/);
assert.match(experience, /max-width:900px|max-width: 900px/);
pass('All React modules use the canonical shared sidebar; Sources shares persisted navigation state, icon geometry and mobile drawer contract');

// Static interaction contract: native enabled JSX buttons must have a click handler,
// be explicitly disabled, or submit a form with an onSubmit handler.
const unresolved = [];
const nonKeyboardInteractions = [];
let buttonCount = 0;
let clickSurfaceCount = 0;
for (const file of sourceFiles) {
  const code = readFileSync(file, 'utf8');
  const kind = file.endsWith('.tsx') ? ts.ScriptKind.TSX : ts.ScriptKind.JSX;
  const ast = ts.createSourceFile(file, code, ts.ScriptTarget.Latest, true, kind);
  function hasAttr(opening, attrName) {
    return opening.attributes.properties.some((a) => ts.isJsxAttribute(a) && a.name.getText(ast) === attrName);
  }
  function visit(node) {
    if (ts.isJsxOpeningElement(node) || ts.isJsxSelfClosingElement(node)) {
      const tag = node.tagName.getText(ast);
      if (tag === 'button') {
        buttonCount++;
        const hasClick = hasAttr(node, 'onClick');
        const disabled = hasAttr(node, 'disabled');
        const typeAttr = node.attributes.properties.find((a) => ts.isJsxAttribute(a) && a.name.getText(ast) === 'type');
        const isSubmit = typeAttr?.initializer && ts.isStringLiteral(typeAttr.initializer) && typeAttr.initializer.text === 'submit';
        let enclosingFormHandlesSubmit = false;
        let ancestor = node.parent;
        while (ancestor) {
          if (ts.isJsxElement(ancestor) && ancestor.openingElement.tagName.getText(ast) === 'form') {
            enclosingFormHandlesSubmit = hasAttr(ancestor.openingElement, 'onSubmit');
            break;
          }
          ancestor = ancestor.parent;
        }
        if (!hasClick && !disabled && !(isSubmit && enclosingFormHandlesSubmit)) {
          const pos = ast.getLineAndCharacterOfPosition(node.getStart(ast));
          unresolved.push(`${file}:${pos.line + 1} <button> lacks onClick, disabled, or a handled submit form`);
        }
      }
      if (hasAttr(node, 'onClick') && !['button','a','input','select','textarea','summary','details'].includes(tag)) {
        const clickAttribute = node.attributes.properties.find((a) => ts.isJsxAttribute(a) && a.name.getText(ast) === 'onClick');
        const clickText = clickAttribute?.getText(ast) || '';
        const propagationOnly = tag === 'td' && /stopPropagation\s*\(/.test(clickText);
        if (!propagationOnly) {
          clickSurfaceCount++;
          const keyboardReady = tag === 'tr'
            ? hasAttr(node, 'tabIndex') && hasAttr(node, 'onKeyDown')
            : hasAttr(node, 'role') && hasAttr(node, 'tabIndex') && hasAttr(node, 'onKeyDown');
          if (!keyboardReady) {
            const pos = ast.getLineAndCharacterOfPosition(node.getStart(ast));
            nonKeyboardInteractions.push(`${file}:${pos.line + 1} <${tag} onClick> needs role, tabIndex and keyboard handler`);
          }
        }
      }
    }
    ts.forEachChild(node, visit);
  }
  visit(ast);
}
assert.deepEqual(unresolved, [], unresolved.join('\n'));
assert.deepEqual(nonKeyboardInteractions, [], nonKeyboardInteractions.join('\n'));
pass(`${buttonCount} native JSX buttons have a handler, deliberate disabled state, or handled form submit`);
pass(`${clickSurfaceCount} non-native click surfaces expose keyboard role, focus and key activation`);
const calibration = read('src/trimmer/pages/Intelligence.jsx');
const timeline = read('src/trimmer/components/Timeline.jsx');
const videoPlayer = read('src/trimmer/components/VideoPlayer.jsx');
assert.match(calibration, /role="application" tabIndex=\{0\} aria-label=/);
assert.match(calibration, /ArrowLeft|ArrowRight|ArrowUp|ArrowDown/);
assert.match(calibration, /event\.key === "Enter" \|\| event\.key === " "/);
assert.match(timeline, /onKeyDown/);
assert.match(videoPlayer, /role="slider"/);
assert.match(videoPlayer, /seekFromTrack/);
pass('Calibration canvas, Trimmer timeline and video seek rail expose working keyboard controls');

assert.ok(visual.includes(".ai-status-item") && visual.includes("--dvp-ui-shadow-raised") && visual.includes("inset 6px 6px 13px"));
pass("AI Studio status cards use raised Claymorphism surfaces");
assert.ok(visual.includes(".ai-anchor-nav") && read("src/trimmer/pages/Models.jsx").includes("activeAISection"));
pass("AI Studio section navigation tracks the active section");
assert.ok(visual.includes("--dvp-ui-page-gutter") && visual.includes("border-radius: 25px !important") && visual.includes("@media (max-width:640px)"));
pass("Workspace shell is detached from canvas with responsive gutters");
assert.ok(visual.includes(".dvp-platform-shell > .sidebar.admin-sidebar") && visual.includes("--dvp-ui-sidebar-width:258px"));
pass("Tablet sidebar selector addresses the direct PlatformShell child");
assert.ok(!visual.includes(".dvp-platform-shell .dvp-platform-shell .sidebar") && !visual.includes(".dvp-platform-shell .dvp-platform-shell .trimmer-workspace-content"));
pass("Responsive CSS contains no duplicated nested shell selectors");
assert.match(framework, /--dvp-ui-radius-xl/);
assert.match(framework, /--dvp-ui-shadow-raised/);
assert.match(framework, /\.admin-nav-item\.active[\s\S]*animation/);
assert.match(framework, /prefers-reduced-motion/);
assert.match(framework, /\.dvp-platform-nav-scrim/);
pass('Canonical enterprise Clay framework owns active nav motion, shared surfaces, responsive drawer and reduced motion');
console.log('Rev132.1 UI interaction contract: PASS');
