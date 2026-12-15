import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

const root = process.cwd();
const review = readFileSync(resolve(root, 'src/trimmer/pages/Review.jsx'), 'utf8');
const audit = readFileSync(resolve(root, 'scripts_audit_local_assets.mjs'), 'utf8');
const shell = readFileSync(resolve(root, 'src/shared/PlatformShell.jsx'), 'utf8');
const app = readFileSync(resolve(root, 'src/downloader/App.tsx'), 'utf8');
const contract = readFileSync(resolve(root, 'src/shared/enterprise-clay-contract.css'), 'utf8');
const pkg = JSON.parse(readFileSync(resolve(root, 'package.json'), 'utf8'));
const backendFingerprint = readFileSync(resolve(root, '../backend/app/core/frontend_release.py'), 'utf8');
const backendConfig = readFileSync(resolve(root, '../backend/app/core/config.py'), 'utf8');
const backendVersion = backendConfig.match(/APP_VERSION\s*=\s*['"]([^'"]+)['"]/ )?.[1];
const startup = readFileSync(resolve(root, '../scripts/ops/startup.py'), 'utf8');
const build = readFileSync(resolve(root, 'scripts_build_frontend.mjs'), 'utf8');

function assert(ok, message) {
  if (!ok) throw new Error(message);
  console.log(`[PASS] ${message}`);
}
for (const key of ['OBSTRUCTION', 'CAMERA_RETREATING']) {
  const matches = [...review.matchAll(new RegExp(`^\\s*${key}:`, 'gm'))];
  assert(matches.length === 1, `${key} is declared exactly once in REJECTION_LABELS`);
}
assert(shell.includes('dvp-platform-module-${activePlatform}'), 'PlatformShell retains runtime module scope');
assert(app.includes('className="min-h-full downloader-workspace"'), 'Downloader retains its full-height workspace wrapper and shared layout scope');
assert(audit.includes("'.home-hero'"), 'built CSS audit checks the actual dashboard hero selector');
assert(audit.includes("builtJs.includes('dvp-platform-module-')"), 'built JS audit checks the runtime module scope separately');
assert(!audit.includes("'.dvp-platform-module-downloader .dvp-platform-content>.min-h-full'"), 'audit does not require an invalid combined CSS selector');
assert(backendVersion && pkg.version === backendVersion, 'frontend package and backend application versions are synchronized');
assert(backendFingerprint.includes('scripts_test_rev1263_build_contract.mjs'), 'Python backend fingerprint inventory includes the build-contract script');
assert(backendFingerprint.includes('scripts_test_rev13510_compiler.mjs'), 'Python backend fingerprint inventory includes the Rev135.10 compiler regression script');
assert(backendFingerprint.includes('scripts_test_rev13526_startup_contract.mjs'), 'Python backend fingerprint inventory includes the Rev135.26 startup release-contract test');
assert(backendFingerprint.includes('scripts_test_rev13527_evaluation_lab.mjs'), 'Python backend fingerprint inventory includes the Rev135.27 evaluation lab contract script');
assert(readFileSync(resolve(root, 'scripts_write_build_manifest.mjs'), 'utf8').includes("'scripts_test_rev13527_evaluation_lab.mjs'"), 'JavaScript manifest inventory includes the Rev135.27 evaluation lab contract script');
assert(readFileSync(resolve(root, 'scripts_write_build_manifest.mjs'), 'utf8').includes("'scripts_test_rev13526_startup_contract.mjs'"), 'JavaScript manifest inventory includes the Rev135.26 startup release-contract test');
assert(readFileSync(resolve(root, 'scripts_write_build_manifest.mjs'), 'utf8').includes("'scripts_test_rev13510_compiler.mjs'"), 'JavaScript manifest inventory includes the Rev135.10 compiler regression script');
assert(readFileSync(resolve(root, 'scripts_write_build_manifest.mjs'), 'utf8').includes("'scripts_test_rev13516_hourly_shape.mjs'"), 'JavaScript manifest inventory includes the Rev135.16 hourly/shape/coordinator regression script');
assert(build.includes("runPreflightAudit('scripts_test_rev13516_hourly_shape.mjs', 'rev13516_hourly_shape_coordinator', 28)"), 'Build runs Rev135.16 hourly/shape/coordinator regression before Vite');
assert(build.includes("runPreflightAudit('scripts_test_rev13510_compiler.mjs', 'rev13510_compiler_export_ai_contract', 25)"), 'Build runs the Rev135.10 compiler/export/AI regression audit before Vite');
assert(readFileSync(resolve(root, 'scripts_write_build_manifest.mjs'), 'utf8').includes("'scripts_test_rev1263_build_contract.mjs'"), 'JavaScript manifest inventory includes the same build-contract script');
assert(backendFingerprint.includes('scripts_test_rev1274_layout.mjs'), 'Python backend fingerprint inventory includes the Rev127.5 layout regression script');
assert(readFileSync(resolve(root, 'scripts_write_build_manifest.mjs'), 'utf8').includes("'scripts_test_rev1274_layout.mjs'"), 'JavaScript manifest inventory includes the Rev127.5 layout regression script');
assert(backendFingerprint.includes('scripts_test_platform_framework.mjs'), 'Python backend fingerprint inventory includes the unified framework regression script');
assert(readFileSync(resolve(root, 'scripts_write_build_manifest.mjs'), 'utf8').includes("'scripts_test_platform_framework.mjs'"), 'JavaScript manifest inventory includes the unified framework regression script');
for (const name of ['scripts_test_rev13533_startup_browser.mjs','scripts_test_rev13544_efficiency.mjs','scripts_test_rev13545_ai_setup_contract.mjs','scripts_test_rev13548_contracts.mjs']) {
  assert(backendFingerprint.includes(name), `Python source fingerprint includes ${name}`);
  assert(readFileSync(resolve(root, 'scripts_write_build_manifest.mjs'), 'utf8').includes(name), `JavaScript build fingerprint includes ${name}`);
}
assert(readFileSync(resolve(root, 'src/shared/platform-framework.css'), 'utf8').includes('--dvp-ui-primary:'), 'canonical UI primary token exists');
assert(readFileSync(resolve(root, 'src/shared/platform-framework.css'), 'utf8').includes('--dvp-ui-green:'), 'success semantic token remains green');
assert(readFileSync(resolve(root, 'src/shared/platform-framework.css'), 'utf8').includes('--dvp-ui-amber:'), 'warning semantic token remains gold');
assert(build.includes("runPreflightAudit('scripts_test_rev13559_refresh_parallel_dispatch.mjs', 'rev13559_refresh_parallel_dispatch_resource_fallback', 37)"), 'Build runs the refresh/parallel dispatch/resource fallback contract before Vite');
assert(backendFingerprint.includes('scripts_test_rev13559_refresh_parallel_dispatch.mjs'), 'Python frontend source fingerprint includes the Rev135.59 refresh/parallel dispatch contract');
assert(readFileSync(resolve(root, 'scripts_write_build_manifest.mjs'), 'utf8').includes("'scripts_test_rev13559_refresh_parallel_dispatch.mjs'"), 'JavaScript build fingerprint includes the Rev135.59 refresh/parallel dispatch contract');
assert(build.includes('[DVP-BUILD-ERROR] stage=preflight'), 'preflight failures emit a machine-readable build-stage marker');
assert(build.includes("runPreflightAudit('scripts_test_rev13537_build_preflight.mjs', 'release_version_consistency', 8)"), 'release version consistency is checked before all frontend audits');
assert(backendFingerprint.includes('scripts_test_rev13537_build_preflight.mjs'), 'Python backend fingerprint inventory includes the release consistency guard');
assert(readFileSync(resolve(root, 'scripts_write_build_manifest.mjs'), 'utf8').includes("'scripts_test_rev13537_build_preflight.mjs'"), 'JavaScript frontend manifest fingerprints the release consistency guard');
assert(build.includes("runPreflightAudit('scripts_test_platform_motion.mjs', 'motion_navigation', 10)"), 'motion audit has a distinct preflight exit code');
assert(startup.includes('frontend_motion_audit_failed'), 'launcher classifies motion audit failures separately from Vite compilation');
assert(startup.includes('frontend_ui_audit_failed') && startup.includes('frontend_layout_audit_failed'), 'launcher classifies UI and layout audits separately');
assert(startup.includes('unified_clay_framework') && startup.includes('frontend_framework_audit_failed'), 'launcher classifies unified framework audit failures separately');
assert(startup.includes('audit_from_legacy_log'), 'launcher can classify legacy motion-audit logs without the new marker');
assert(startup.includes('typescript/package.json'), 'startup explicitly verifies the TypeScript runtime required by the UI contract audit');
console.log('Rev130.1 inherited build-contract regression: PASS');
