/** Build to a staging folder, then swap it into dist only after validation.
 * A failed Vite build must never erase the last known-good frontend.
 */
import { spawnSync } from 'node:child_process';
import { existsSync, mkdirSync, renameSync, rmSync, statSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = dirname(fileURLToPath(import.meta.url));
const vite = resolve(root, 'node_modules', 'vite', 'bin', 'vite.js');
const staging = resolve(root, '.dist-staging');
const dist = resolve(root, 'dist');
const backup = resolve(root, '.dist-previous');

// The node master is owned by config/monitoring_nodes.json. Generate the
// frontend fallback from that source before audits/build so all 92 registered
// nodes are visible even while the API is cold or temporarily unavailable.
const nodeMasterPath = resolve(root, '../config/monitoring_nodes.json');
const nodeMaster = JSON.parse(readFileSync(nodeMasterPath, 'utf8'));
const nodeNames = Array.isArray(nodeMaster.nodes) ? nodeMaster.nodes : [];
if (nodeNames.length !== 92 || new Set(nodeNames).size !== nodeNames.length) {
  console.error(`[BUILD] Master simpul tidak valid: expected=92 unique=${new Set(nodeNames).size} actual=${nodeNames.length}`);
  process.exit(12);
}
const generatedNodeModule = `// Generated from config/monitoring_nodes.json; keep the shipped 92-node master visible before API hydration.\nexport const MONITORING_NODES = ${JSON.stringify(nodeNames, null, 2)};\n`;
writeFileSync(join(root, 'src/shared/monitoringNodes.generated.js'), generatedNodeModule, 'utf8');

// Run preflight guards before Vite. A failed source audit is not a Vite compiler error.
// Capture each check output so the startup log can preserve the first failing assertion.
function runPreflightAudit(script, label, exitCode) {
  const result = spawnSync(process.execPath, [join(root, script)], {
    cwd: root, encoding: 'utf8', windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'],
  });
  const stdout = String(result.stdout || '');
  const stderr = String(result.stderr || '');
  if (stdout) process.stdout.write(stdout);
  if (stderr) process.stderr.write(stderr);
  if (result.error || result.status !== 0) {
    const combined = `${stdout}\n${stderr}`;
    const outputLines = combined.split(/\r?\n/);
    const firstFailure = outputLines.find((line) => /^\s*FAIL\s+/i.test(line))?.trim()
      || outputLines.find((line) => /^\s*(?:AssertionError|Error(?:\s+\[[A-Z0-9_]+\])?:|TypeError:|ReferenceError:|SyntaxError:|ERR_[A-Z0-9_]+|npm ERR!)/i.test(line))?.trim()
      || outputLines.find((line) => /^\s*at\s+.*\.(?:mjs|js):\d+/i.test(line))?.trim()
      || outputLines.find((line) => /^\s*node:internal\//i.test(line))?.trim()
      || (result.error ? `${result.error.name}: ${result.error.message}` : `child_exit=${result.status}`);
    const missingModule = combined.match(/ERR_MODULE_NOT_FOUND[\s\S]{0,500}?Cannot find package ['\"]([^'\"]+)['\"]/i)?.[1]
      || combined.match(/Cannot find package ['\"]([^'\"]+)['\"]/i)?.[1];
    if (missingModule) {
      console.error(`[DVP-BUILD-ERROR] stage=preflight_dependency_missing audit=${label} missing_package=${missingModule} node=${process.version} cwd=${root}`);
      console.error(`[BUILD] Audit ${label} membutuhkan dependency frontend '${missingModule}' yang tidak tersedia pada node_modules aktif. Dependency tidak dipasang ulang otomatis; cache dan bundle lama dipertahankan.`);
    } else {
      console.error(`[DVP-BUILD-ERROR] stage=preflight audit=${label} exit=${result.status ?? 'spawn-error'} first_failure=${firstFailure} node=${process.version} cwd=${root}`);
      console.error(`[BUILD] Audit ${label} gagal. Vite belum dijalankan; bundle lama tidak diubah.`);
    }
    process.exit(exitCode);
  }
}

runPreflightAudit('scripts_test_rev13537_build_preflight.mjs', 'release_version_consistency', 8);
runPreflightAudit('scripts_test_rev13564_launcher_hotfix.mjs', 'rev13564_windows_launcher_integrity', 42);
runPreflightAudit('scripts_test_rev13565_reconciliation_boot_recovery.mjs', 'rev13565_reconciliation_boot_recovery', 43);
runPreflightAudit('scripts_test_rev13559_network_resilient_build.mjs', 'rev13559_network_resilient_build', 40);
runPreflightAudit('scripts_test_rev13582_cmd_download_progress.mjs', 'rev13582_cmd_download_progress', 48);
runPreflightAudit('scripts_test_rev1272_color_contrast.mjs', 'color_contrast', 9);
runPreflightAudit('scripts_test_platform_motion.mjs', 'motion_navigation', 10);
runPreflightAudit('scripts_test_rev1270_ui_contract.mjs', 'ui_interaction', 11);
runPreflightAudit('scripts_test_rev1274_layout.mjs', 'page_layout', 12);
runPreflightAudit('scripts_test_platform_consistency.mjs', 'platform_consistency', 13);
runPreflightAudit('scripts_test_platform_framework.mjs', 'unified_clay_framework', 14);
runPreflightAudit('scripts_test_rev133_uaip_contract.mjs', 'uaip_rev133_integration', 15);
runPreflightAudit('scripts_test_rev13343_integrations.mjs', 'rev13343_source_operations_pipeline', 17);
runPreflightAudit('scripts_test_rev1342_strategy_draft.mjs', 'strategy_form_draft', 18);
runPreflightAudit('scripts_test_rev1343_appearance.mjs', 'appearance_contract', 19);
runPreflightAudit('scripts_test_rev1346_strategy_feedback.mjs', 'strategy_operation_feedback', 20);
runPreflightAudit('scripts_test_rev1348_editor.mjs', 'professional_editor_contract', 21);
runPreflightAudit('scripts_test_rev1349_scene.mjs', 'canonical_scene_graph_contract', 22);
runPreflightAudit('scripts_test_rev135_comparison_ops.mjs', 'comparison_maintenance_contract', 23);
runPreflightAudit('scripts_test_rev1351_progressive.mjs', 'progressive_continuity_contract', 24);
runPreflightAudit('scripts_test_rev13510_compiler.mjs', 'rev13510_compiler_export_ai_contract', 25);
runPreflightAudit('scripts_test_rev13514_motion_failover.mjs', 'rev13514_motion_and_failover_contract', 26);
runPreflightAudit('scripts_test_rev13515_compiler_layout.mjs', 'rev13515_compiler_workbench_layout', 27);
runPreflightAudit('scripts_test_rev13516_hourly_shape.mjs', 'rev13516_hourly_shape_coordinator', 28);
runPreflightAudit('scripts_test_rev13523_recovery_reporting.mjs', 'rev13523_background_recovery_reporting', 29);
runPreflightAudit('scripts_test_rev13527_evaluation_lab.mjs', 'rev13527_ai_quality_and_evaluation_lab', 30);
runPreflightAudit('scripts_test_rev13528_trimmer_export.mjs', 'rev13528_direct_trimmer_export', 30);
runPreflightAudit('scripts_test_rev13533_startup_browser.mjs', 'rev13533_hidden_supervisor_chrome_dashboard', 31);
runPreflightAudit('scripts_test_rev13536_runtime_diagnostics.mjs', 'rev13536_runtime_diagnostics', 32);
runPreflightAudit('scripts_test_rev13541_node_registry.mjs', 'rev13541_node_registry_and_hourly_policy', 33);
runPreflightAudit('scripts_test_rev13542_reliability.mjs', 'rev13542_storage_scheduler_and_multipc_reliability', 34);
runPreflightAudit('scripts_test_rev13557_background_refresh_and_dates.mjs', 'rev13557_background_refresh_historical_dates_and_compiler_recovery', 35);
runPreflightAudit('scripts_test_rev13560_patch18_launcher_and_archive.mjs', 'rev13560_patch18_launcher_and_documentation_contract', 41);
runPreflightAudit('scripts_test_rev13558_ai_manager_standalone.mjs', 'rev13558_standalone_ai_manager_control_plane', 36);
runPreflightAudit('scripts_test_rev13559_refresh_parallel_dispatch.mjs', 'rev13559_refresh_parallel_dispatch_resource_fallback', 37);
runPreflightAudit('scripts_test_rev13560_compiler_runtime.mjs', 'rev13560_compiler_runtime_and_ai_provisioning_headroom', 38);
runPreflightAudit('scripts_test_rev13557_rtdetrv4_training.mjs', 'rev13557_rtdetrv4_training_lane', 39);
runPreflightAudit('scripts_test_rev13568_stability_patch.mjs', 'rev13568_recovery_queue_snapshot_performance', 44);
runPreflightAudit('scripts_test_rev135746_hf8_release_ai_repair.mjs', 'hf8_release_ai_repair_regression', 45);
runPreflightAudit('scripts_test_rev13575_background_lifecycle.mjs', 'rev13575_background_lifecycle_and_snapshot_guard', 46);
runPreflightAudit('scripts_test_rev13580_monitoring_live.mjs', 'rev13580_event_driven_monitoring_92_node_and_24_7_refresh', 47);
const sourceAudit = spawnSync(process.execPath, [join(root, 'scripts_audit_local_assets.mjs'), '--source'], {cwd: root, stdio: 'inherit', windowsHide: true});
if (sourceAudit.error || sourceAudit.status !== 0) {
  console.error('[DVP-BUILD-ERROR] stage=preflight audit=source_assets');
  process.exit(16);
}
console.log('[BUILD] All frontend preflight audits passed. Starting Vite production compilation.');

if (!existsSync(vite)) {
  console.error('[BUILD] Vite tidak ditemukan. Jalankan npm ci terlebih dahulu.');
  process.exit(2);
}

try { rmSync(staging, { recursive: true, force: true }); } catch {}
mkdirSync(staging, { recursive: true });
const result = spawnSync(process.execPath, [vite, 'build', '--outDir', '.dist-staging', '--emptyOutDir'], {
  cwd: root,
  stdio: 'inherit',
  windowsHide: true,
});
if (result.error) {
  console.error('[BUILD] Tidak dapat menjalankan Vite:', result.error.message);
  rmSync(staging, { recursive: true, force: true });
  process.exit(3);
}
if (result.status !== 0) {
  console.error(`[BUILD] Vite keluar dengan kode ${result.status}. dist lama tidak diubah.`);
  rmSync(staging, { recursive: true, force: true });
  process.exit(result.status ?? 4);
}

const index = join(staging, 'index.html');
const assets = join(staging, 'assets');
const requiredPages = ['downloader/index.html', 'analysis/index.html', 'trimmer/index.html', 'compiler/index.html'];
if (!existsSync(index) || statSync(index).size < 100 || !existsSync(assets) ||
    requiredPages.some((page) => !existsSync(join(staging, page)))) {
  console.error('[BUILD] Hasil build tidak lengkap (index.html, assets, atau halaman modul tidak ditemukan). dist lama tidak diubah.');
  rmSync(staging, { recursive: true, force: true });
  process.exit(5);
}

// The source fingerprint is content-based. ZIP extraction timestamps and an
// older dist folder can no longer make a stale bundle appear fresh.
const manifestResult = spawnSync(process.execPath, [join(root, 'scripts_write_build_manifest.mjs'), `--dist=${staging}`], {
  cwd: root, stdio: 'inherit', windowsHide: true,
});
if (manifestResult.error || manifestResult.status !== 0 || !existsSync(join(staging, 'frontend-build-manifest.json'))) {
  console.error('[BUILD] Manifest fingerprint frontend gagal dibuat; dist lama tidak diubah.');
  rmSync(staging, { recursive: true, force: true });
  process.exit(8);
}

const assetAudit = spawnSync(process.execPath, [join(root, 'scripts_audit_local_assets.mjs'), `--dist=${staging}`], {
  cwd: root, stdio: 'inherit', windowsHide: true,
});
if (assetAudit.error || assetAudit.status !== 0) {
  console.error(`[DVP-BUILD-ERROR] stage=postbuild audit=local_assets exit=${assetAudit.status ?? "spawn-error"}`);
  console.error('[BUILD] Audit aset frontend lokal gagal. dist lama tidak diubah.');
  rmSync(staging, { recursive: true, force: true });
  process.exit(7);
}

// Recover an interrupted previous swap before removing the backup.
if (!existsSync(dist) && existsSync(backup)) renameSync(backup, dist);
rmSync(backup, { recursive: true, force: true });
let movedOld = false;
try {
  if (existsSync(dist)) {
    renameSync(dist, backup);
    movedOld = true;
  }
  renameSync(staging, dist);
  rmSync(backup, { recursive: true, force: true });
  console.log('[BUILD] Frontend berhasil dipasang secara atomik ke dist/.');
} catch (error) {
  if (existsSync(dist) && movedOld) rmSync(dist, { recursive: true, force: true });
  if (movedOld && existsSync(backup) && !existsSync(dist)) renameSync(backup, dist);
  console.error('[BUILD] Penggantian dist gagal; pemulihan bundel lama dicoba:', error.message);
  process.exit(6);
}
